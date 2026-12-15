import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Dict, Set

from .config import ConfigManager, detect_docker_vhdx_path
from .docker_mgr import DockerManager, _force_rmtree
from .models import StorageStats

logger = logging.getLogger("labgpu.storage")


def _dir_size_bytes(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for root, _, files in os.walk(path):
        for fname in files:
            try:
                total += (Path(root) / fname).stat().st_size
            except OSError:
                pass
    return total


def _bytes_to_gb(val: float) -> float:
    return round(val / (1024 ** 3), 2)


class StorageManager:
    def __init__(self, config_mgr: ConfigManager, docker_mgr: DockerManager, mock_mode: bool = False):
        self._config_mgr = config_mgr
        self._docker_mgr = docker_mgr
        self._mock_mode = mock_mode
        self._mock_cleaned = False
        self._mock_compacted = False

    def get_stats(self) -> StorageStats:
        cfg = self._config_mgr.get()
        active_leases = self._docker_mgr.get_active_leases()
        active_count = len(active_leases)

        if self._mock_mode:
            images_gb = 28.4
            cache_gb = 0.0 if self._mock_cleaned else 10.6
            temp_gb = 3.2 if self._mock_cleaned else 3.8
            if self._mock_compacted:
                void_gb = 0.5
                vhdx_gb = round(images_gb + cache_gb + void_gb, 1)
                free_gb = 426.2 if self._mock_cleaned else 416.1
            else:
                void_gb = 14.2 if self._mock_cleaned else 3.6
                vhdx_gb = 42.6
                free_gb = 412.5
            return StorageStats(
                vhdx_path=cfg.docker_vhdx_path or r"D:\DockerWSL\disk\docker_data.vhdx",
                vhdx_exists=True,
                vhdx_size_gb=vhdx_gb,
                images_gb=images_gb,
                reclaimable_cache_gb=cache_gb,
                temp_dir_path=cfg.temp_workspace_dir,
                temp_dir_gb=temp_gb,
                vhdx_void_gb=void_gb,
                disk_drive="D:\\",
                disk_free_gb=free_gb,
                can_compact_vhdx=(active_count == 0),
                active_containers_count=active_count,
            )

        vhdx_path_str = cfg.docker_vhdx_path or detect_docker_vhdx_path()
        vhdx_path = Path(vhdx_path_str)
        vhdx_exists = vhdx_path.exists()
        vhdx_size_gb = _bytes_to_gb(vhdx_path.stat().st_size) if vhdx_exists else 0.0

        temp_dir = Path(cfg.temp_workspace_dir)
        temp_dir_gb = _bytes_to_gb(_dir_size_bytes(temp_dir))

        drive_probe = temp_dir if temp_dir.exists() else (vhdx_path.parent if vhdx_path.parent.exists() else Path.home())
        try:
            usage = shutil.disk_usage(drive_probe)
            disk_free_gb = _bytes_to_gb(usage.free)
            disk_drive = drive_probe.drive + "\\" if drive_probe.drive else str(drive_probe)
        except OSError:
            disk_free_gb = 0.0
            disk_drive = "C:\\"

        images_gb = 0.0
        reclaimable_gb = 0.0
        if self._docker_mgr.is_available() and self._docker_mgr._client is not None:
            try:
                df = self._docker_mgr._client.df()
                layers_size = df.get("LayersSize")
                img_bytes = layers_size if isinstance(layers_size, (int, float)) and layers_size > 0 else sum(
                    (i.get("Size") or 0) for i in (df.get("Images") or [])
                )
                cache_bytes = sum(
                    (b.get("Size") or 0)
                    for b in (df.get("BuildCache") or [])
                    if not b.get("InUse", False)
                )
                dangling_img_bytes = sum(
                    (i.get("Size") or 0)
                    for i in (df.get("Images") or [])
                    if not i.get("RepoTags") or i.get("RepoTags") == ["<none>:<none>"]
                )
                stopped_c_bytes = sum(
                    (c.get("SizeRw") or 0)
                    for c in (df.get("Containers") or [])
                    if c.get("State") != "running"
                )
                unused_vol_bytes = sum(
                    (v.get("UsageData", {}).get("Size") or 0)
                    for v in (df.get("Volumes") or [])
                    if (v.get("UsageData", {}).get("RefCount") or 0) == 0
                )
                images_gb = _bytes_to_gb(max(0, img_bytes - dangling_img_bytes))
                reclaimable_gb = _bytes_to_gb(cache_bytes + dangling_img_bytes + stopped_c_bytes + unused_vol_bytes)
            except Exception as exc:
                logger.debug("Docker df failed: %s", exc)

        vhdx_void_gb = round(max(0.0, vhdx_size_gb - images_gb - reclaimable_gb), 2) if vhdx_exists else 0.0

        return StorageStats(
            vhdx_path=vhdx_path_str,
            vhdx_exists=vhdx_exists,
            vhdx_size_gb=vhdx_size_gb,
            images_gb=images_gb,
            reclaimable_cache_gb=reclaimable_gb,
            temp_dir_path=cfg.temp_workspace_dir,
            temp_dir_gb=temp_dir_gb,
            vhdx_void_gb=vhdx_void_gb,
            disk_drive=disk_drive,
            disk_free_gb=disk_free_gb,
            can_compact_vhdx=(active_count == 0 and vhdx_exists),
            active_containers_count=active_count,
        )

    def run_normal_cleanup(self) -> Dict[str, object]:
        """Level-1 cleanup: prune stopped containers, dangling layers, build cache, unused volumes & orphan temp dirs."""
        if self._mock_mode:
            reclaimed = 0.0 if self._mock_cleaned else 11.2
            self._mock_cleaned = True
            return {"ok": True, "reclaimed_gb": reclaimed, "message": f"常规清理完成，已释放 {reclaimed:.1f} GB"}

        reclaimed_bytes = 0
        if self._docker_mgr.is_available() and self._docker_mgr._client is not None:
            client = self._docker_mgr._client
            try:
                res = client.containers.prune()
                reclaimed_bytes += res.get("SpaceReclaimed", 0) or 0
            except Exception as exc:
                logger.warning("containers.prune failed: %s", exc)
            try:
                res = client.images.prune(filters={"dangling": True})
                reclaimed_bytes += res.get("SpaceReclaimed", 0) or 0
            except Exception as exc:
                logger.warning("images.prune failed: %s", exc)
            try:
                res = client.api.prune_builds()
                reclaimed_bytes += res.get("SpaceReclaimed", 0) or 0
            except Exception as exc:
                logger.warning("prune_builds failed: %s", exc)
            try:
                res = client.volumes.prune()
                reclaimed_bytes += res.get("SpaceReclaimed", 0) or 0
            except Exception as exc:
                logger.warning("volumes.prune failed: %s", exc)

        # Remove orphan temp directories not belonging to active leases
        cfg = self._config_mgr.get()
        active_task_ids: Set[str] = {l.task_id for l in self._docker_mgr.get_active_leases().values()}
        temp_root = Path(cfg.temp_workspace_dir)
        if temp_root.exists() and temp_root.is_dir():
            for child in temp_root.iterdir():
                if child.is_dir() and child.name.startswith("task_") and child.name not in active_task_ids:
                    reclaimed_bytes += _dir_size_bytes(child)
                    _force_rmtree(child)

        gb = _bytes_to_gb(reclaimed_bytes)
        return {"ok": True, "reclaimed_gb": gb, "message": f"常规清理完成，已释放 {gb:.2f} GB"}

    def run_vhdx_compact(self) -> Dict[str, object]:
        """Level-2 cleanup: elevated PowerShell script to shut down Docker/WSL2 and compact docker_data.vhdx."""
        active_count = len(self._docker_mgr.get_active_leases())
        if active_count > 0:
            raise RuntimeError("当前本机仍有运行中的借用容器，请先停止后再压缩虚拟盘")

        if self._mock_mode:
            self._mock_compacted = True
            stats = self.get_stats()
            return {"ok": True, "message": f"虚拟盘已压缩至 {stats.vhdx_size_gb:.1f} GB"}

        cfg = self._config_mgr.get()
        vhdx_path = Path(cfg.docker_vhdx_path or detect_docker_vhdx_path())
        if not vhdx_path.exists():
            raise RuntimeError(f"未找到虚拟盘文件：{vhdx_path}")

        diskpart_txt = Path(tempfile.gettempdir()) / "labgpu_compact.txt"
        diskpart_encoding = "mbcs" if os.name == "nt" else "utf-8"
        diskpart_txt.write_text(
            f'select vdisk file="{vhdx_path}"\nattach vdisk readonly\ncompact vdisk\ndetach vdisk\nexit\n',
            encoding=diskpart_encoding,
            errors="replace",
        )

        ps_script = Path(tempfile.gettempdir()) / "labgpu_compact.ps1"
        ps_script.write_text(
            f"""
$ErrorActionPreference = 'Continue'
Write-Host '[LabGPU] Stopping Docker Desktop...'
Stop-Process -Name 'Docker Desktop','com.docker.backend','com.docker.build' -Force -ErrorAction SilentlyContinue
Start-Sleep -Seconds 2
Write-Host '[LabGPU] Shutting down WSL2...'
wsl --shutdown
Start-Sleep -Seconds 3
Write-Host '[LabGPU] Compacting {vhdx_path}...'
if (Get-Command Optimize-VHD -ErrorAction SilentlyContinue) {{
    Optimize-VHD -Path "{vhdx_path}" -Mode Full
}} else {{
    diskpart /s "{diskpart_txt}"
}}
Write-Host '[LabGPU] Done. Restarting Docker Desktop if installed...'
$dockerExe = "$env:ProgramFiles\\Docker\\Docker\\Docker Desktop.exe"
if (Test-Path $dockerExe) {{ Start-Process $dockerExe }}
""",
            encoding="utf-8-sig",
        )

        subprocess.Popen(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                f"Start-Process -FilePath 'powershell.exe' -Verb RunAs -ArgumentList @('-NoProfile','-ExecutionPolicy','Bypass','-File','\"{str(ps_script).replace(chr(39), chr(39)*2)}\"')",
            ]
        )
        return {
            "ok": True,
            "message": "已拉起管理员 PowerShell 执行虚拟盘压缩，完成后 Docker Desktop 将自动重启",
        }


def check_windows_firewall_ready() -> bool:
    """Fast read-only check whether LabGPU's 3 inbound Allow rules are enabled and no python Block rule exists."""
    if os.name != "nt":
        return True
    try:
        res = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "$allow = @(Get-NetFirewallRule -ErrorAction SilentlyContinue | Where-Object { $_.DisplayName -in @('LabGPU HTTP','LabGPU UDP Discovery','LabGPU SSH Pool') -and $_.Enabled -eq 'True' -and $_.Action -eq 'Allow' }).Count; "
                "$block = @(Get-NetFirewallRule -ErrorAction SilentlyContinue | Where-Object { $_.Direction -eq 'Inbound' -and $_.Action -eq 'Block' -and $_.Enabled -eq 'True' -and $_.DisplayName -match 'pythonw?(\\.exe)?$' }).Count; "
                "Write-Output \"$allow,$block\"",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
        )
        out = (res.stdout or "").strip()
        if "," in out:
            a, b = out.split(",", 1)
            return a.isdigit() and int(a) >= 3 and b.isdigit() and int(b) == 0
    except Exception:
        pass
    return False


def configure_windows_firewall(http_port: int, udp_port: int, ssh_start: int, ssh_end: int) -> Dict[str, object]:
    """Invoke elevated PowerShell via a temp .ps1 script to cleanly set LabGPU firewall rules and verify."""
    ps_script = Path(tempfile.gettempdir()) / "labgpu_firewall.ps1"
    ps_script.write_text(
        f"""
$ErrorActionPreference = 'SilentlyContinue'
Remove-NetFirewallRule -DisplayName 'LabGPU HTTP'
Remove-NetFirewallRule -DisplayName 'LabGPU UDP Discovery'
Remove-NetFirewallRule -DisplayName 'LabGPU SSH Pool'
Get-NetFirewallRule | Where-Object {{ $_.Direction -eq 'Inbound' -and $_.Action -eq 'Block' -and $_.DisplayName -match 'pythonw?(\\.exe)?$' }} | Remove-NetFirewallRule
$ErrorActionPreference = 'Stop'
New-NetFirewallRule -DisplayName 'LabGPU HTTP' -Direction Inbound -Protocol TCP -LocalPort {http_port} -Profile Any -Action Allow | Out-Null
New-NetFirewallRule -DisplayName 'LabGPU UDP Discovery' -Direction Inbound -Protocol UDP -LocalPort {udp_port} -Profile Any -Action Allow | Out-Null
New-NetFirewallRule -DisplayName 'LabGPU SSH Pool' -Direction Inbound -Protocol TCP -LocalPort {ssh_start}-{ssh_end} -Profile Any -Action Allow | Out-Null
""",
        encoding="utf-8-sig",
    )
    escaped_path = str(ps_script).replace("'", "''")
    launch_cmd = (
        "Start-Process -FilePath 'powershell.exe' -Verb RunAs -Wait "
        f"-ArgumentList @('-NoProfile','-ExecutionPolicy','Bypass','-File','\"{escaped_path}\"')"
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", launch_cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip()
            return {"ok": False, "message": f"防火墙配置未完成（可能取消了管理员授权）：{err[:160]}"}

        verify = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "(Get-NetFirewallRule | Where-Object { $_.DisplayName -in @('LabGPU HTTP','LabGPU UDP Discovery','LabGPU SSH Pool') -and $_.Enabled -eq 'True' }).Count",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
        )
        count_str = (verify.stdout or "").strip()
        if count_str.isdigit() and int(count_str) >= 3:
            return {"ok": True, "message": f"已成功放行端口 {http_port} / {udp_port} / {ssh_start}-{ssh_end}"}
        return {"ok": False, "message": "已执行脚本但未检测到全部 3 条防火墙规则，请用管理员权限手动检查"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "message": "等待管理员 UAC 授权超时，请留意任务栏弹窗"}
    except Exception as exc:
        return {"ok": False, "message": f"无法拉起防火墙配置：{exc}"}


def ensure_windows_firewall_on_startup(http_port: int, udp_port: int, ssh_start: int, ssh_end: int) -> None:
    """Automatically configure Windows firewall on startup if rules are missing (no UAC prompt when already set)."""
    if os.name != "nt":
        return
    if check_windows_firewall_ready():
        logger.info("Windows firewall rules for LabGPU are already active.")
        return
    logger.info("LabGPU Windows firewall rules missing; requesting automatic configuration.")
    res = configure_windows_firewall(http_port, udp_port, ssh_start, ssh_end)
    logger.info("Startup firewall setup result: %s", res.get("message", res))

import getpass
import ipaddress
import json
import os
import platform
import socket
import threading
import uuid
from pathlib import Path
from typing import List, Optional, Tuple

import psutil
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from .models import AppConfig, NetworkInterfaceInfo

APP_DATA_DIR = Path.home() / ".labgpu"
CONFIG_PATH = APP_DATA_DIR / "config.json"
SSH_PRIVATE_KEY_PATH = APP_DATA_DIR / "id_ed25519"
SSH_PUBLIC_KEY_PATH = APP_DATA_DIR / "id_ed25519.pub"

VIRTUAL_NIC_KEYWORDS = (
    "wsl",
    "vethernet",
    "vmware",
    "virtualbox",
    "vbox",
    "hyper-v",
    "docker",
    "loopback",
    "tailscale",
    "zerotier",
    "clash",
    "flclash",
    "wintun",
    "utun",
    "tun",
    "tap",
    "meta",
    "mihomo",
    "sing-box",
    "wireguard",
    "openvpn",
    "vpn",
    "radmin",
    "hamachi",
    "sangfor",
    "easyconnect",
    "nekoray",
    "v2ray",
    "shadowsocks",
)


def _detect_default_outbound_ip() -> str:
    """Detect the primary LAN IPv4 address used for default routing."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def list_network_interfaces() -> List[NetworkInterfaceInfo]:
    """List IPv4 interfaces, prioritizing physical LAN NICs over WSL/VPN virtual ones."""
    default_ip = _detect_default_outbound_ip()
    interfaces: List[NetworkInterfaceInfo] = []
    stats = psutil.net_if_stats()

    for name, addrs in psutil.net_if_addrs().items():
        if name in stats and not stats[name].isup:
            continue
        lower = name.lower()
        is_virtual = any(kw in lower for kw in VIRTUAL_NIC_KEYWORDS)
        for addr in addrs:
            if addr.family != socket.AF_INET:
                continue
            ip = addr.address
            if ip.startswith("127.") or ip.startswith("169.254."):
                continue
            ip_is_virtual = is_virtual
            try:
                ip_obj = ipaddress.IPv4Address(ip)
                if (
                    ip_obj in ipaddress.IPv4Network("198.18.0.0/15")
                    or ip_obj in ipaddress.IPv4Network("100.64.0.0/10")
                ):
                    ip_is_virtual = True
            except ValueError:
                pass
            interfaces.append(
                NetworkInterfaceInfo(
                    name=name,
                    ip=ip,
                    is_default=(ip == default_ip),
                    is_virtual=ip_is_virtual,
                )
            )

    # Sort: physical default first, then physical, then virtual
    interfaces.sort(key=lambda x: (x.is_virtual, not x.is_default, x.name))
    if not interfaces:
        interfaces.append(
            NetworkInterfaceInfo(
                name="Localhost",
                ip="127.0.0.1",
                is_default=True,
                is_virtual=True,
            )
        )
    return interfaces


def get_subnet_broadcast_addresses(bind_ip: str = "") -> List[str]:
    """Compute directed subnet broadcast address(es) for bind_ip plus 255.255.255.255."""
    targets: List[str] = []
    stats = psutil.net_if_stats()
    all_physical_bcasts: List[str] = []

    for name, addrs in psutil.net_if_addrs().items():
        if name in stats and not stats[name].isup:
            continue
        is_virtual = any(kw in name.lower() for kw in VIRTUAL_NIC_KEYWORDS)
        for addr in addrs:
            if addr.family != socket.AF_INET:
                continue
            ip = addr.address
            if not ip or ip.startswith("127.") or ip.startswith("169.254."):
                continue
            bcast = None
            if getattr(addr, "netmask", None):
                try:
                    iface = ipaddress.IPv4Interface(f"{ip}/{addr.netmask}")
                    bcast_str = str(iface.network.broadcast_address)
                    if bcast_str != ip:
                        bcast = bcast_str
                except ValueError:
                    pass
            if not bcast and getattr(addr, "broadcast", None):
                bcast = addr.broadcast

            if bind_ip and ip == bind_ip and bcast:
                if bcast not in targets:
                    targets.append(bcast)
            elif not is_virtual and bcast:
                if bcast not in all_physical_bcasts:
                    all_physical_bcasts.append(bcast)

    if not targets:
        targets.extend(all_physical_bcasts)
    if "255.255.255.255" not in targets:
        targets.append("255.255.255.255")
    return targets


def resolve_active_bind_ip(configured_ip: str) -> Tuple[str, bool]:
    """Return (active_ip, changed). Falls back to best active NIC if configured_ip disappeared."""
    nics = list_network_interfaces()
    valid_ips = {n.ip for n in nics}
    if configured_ip and configured_ip != "127.0.0.1" and configured_ip in valid_ips:
        return configured_ip, False
    best_ip = nics[0].ip if nics else "127.0.0.1"
    return best_ip, (best_ip != configured_ip)


def detect_docker_vhdx_path() -> str:
    """Auto-detect Docker Desktop WSL2 docker_data.vhdx / ext4.vhdx via Docker settings, WSL registry, and common paths."""
    local_app = os.environ.get("LOCALAPPDATA", "")
    app_data = os.environ.get("APPDATA", "")
    candidates: List[Path] = []

    # 1. Read Docker Desktop settings-store.json (DataFolder) if available
    if app_data:
        for fname in ("settings-store.json", "settings.json"):
            cfg_file = Path(app_data) / "Docker" / fname
            if cfg_file.exists():
                try:
                    data = json.loads(cfg_file.read_text(encoding="utf-8"))
                    data_folder = data.get("DataFolder") or data.get("dataFolder") or ""
                    if data_folder:
                        base = Path(data_folder)
                        candidates.extend([
                            base / "disk" / "docker_data.vhdx",
                            base / "data" / "ext4.vhdx",
                            base / "docker_data.vhdx",
                            base / "ext4.vhdx",
                        ])
                except Exception:
                    pass

    # 2. Read Windows WSL Lxss registry for docker-desktop-data / docker-desktop
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Lxss") as root:
                i = 0
                while True:
                    try:
                        sub_name = winreg.EnumKey(root, i)
                        i += 1
                    except OSError:
                        break
                    with winreg.OpenKey(root, sub_name) as sub:
                        try:
                            dist, _ = winreg.QueryValueEx(sub, "DistributionName")
                            base_path, _ = winreg.QueryValueEx(sub, "BasePath")
                        except OSError:
                            continue
                        if str(dist).lower() in ("docker-desktop-data", "docker-desktop"):
                            clean = str(base_path).removeprefix("\\\\?\\")
                            bp = Path(clean)
                            candidates.extend([bp / "ext4.vhdx", bp / "docker_data.vhdx"])
        except Exception:
            pass

    # 3. Standard default & common D: drive paths
    default_path = Path(local_app) / "Docker" / "wsl" / "disk" / "docker_data.vhdx"
    candidates.extend([
        default_path,
        Path(local_app) / "Docker" / "wsl" / "data" / "ext4.vhdx",
        Path(r"D:\DockerWSL\disk\docker_data.vhdx"),
        Path(r"D:\DockerWSL\data\ext4.vhdx"),
        Path(r"D:\Docker\wsl\disk\docker_data.vhdx"),
        Path(r"D:\Docker\wsl\data\ext4.vhdx"),
    ])

    for p in candidates:
        if p.exists():
            return str(p)
    return str(default_path)


def ensure_ssh_keypair() -> Tuple[Path, Path, str]:
    """Silently ensure a dedicated Ed25519 SSH keypair exists under ~/.labgpu/."""
    APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not SSH_PRIVATE_KEY_PATH.exists() or not SSH_PUBLIC_KEY_PATH.exists():
        private_key = ed25519.Ed25519PrivateKey.generate()
        priv_bytes = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.OpenSSH,
            encryption_algorithm=serialization.NoEncryption(),
        )
        pub_bytes = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.OpenSSH,
            format=serialization.PublicFormat.OpenSSH,
        )
        comment = f"{getpass.getuser()}@labgpu"
        SSH_PRIVATE_KEY_PATH.write_bytes(priv_bytes)
        SSH_PUBLIC_KEY_PATH.write_text(f"{pub_bytes.decode('utf-8')} {comment}\n", encoding="utf-8")
        try:
            os.chmod(SSH_PRIVATE_KEY_PATH, 0o600)
        except OSError:
            pass
        if os.name == "nt":
            try:
                import subprocess
                user = getpass.getuser()
                subprocess.run(
                    ["icacls", str(SSH_PRIVATE_KEY_PATH), "/inheritance:r", "/grant:r", f"{user}:(R)"],
                    capture_output=True,
                    timeout=5,
                )
            except Exception:
                pass

    pub_text = SSH_PUBLIC_KEY_PATH.read_text(encoding="utf-8").strip()
    return SSH_PRIVATE_KEY_PATH, SSH_PUBLIC_KEY_PATH, pub_text


def _default_temp_dir() -> str:
    if os.path.exists("D:\\"):
        return r"D:\LabGPU_Temp"
    return str(APP_DATA_DIR / "temp_workspaces")


class ConfigManager:
    def __init__(self, path: Path = CONFIG_PATH):
        self._path = path
        self._lock = threading.RLock()
        self._config: AppConfig = self._load_or_create()

    def _build_default(self) -> AppConfig:
        cpu_total = os.cpu_count() or 8
        mem_total_gb = max(4, int(psutil.virtual_memory().total / (1024 ** 3)))
        half_cpu = max(2, cpu_total // 2)
        half_mem = max(4, mem_total_gb // 2)
        shm_gb = max(2, min(16, half_mem // 2))
        nics = list_network_interfaces()
        bind_ip = nics[0].ip if nics else "127.0.0.1"
        hostname = platform.node() or "LabGPU-Node"
        user = getpass.getuser() or "lab-user"

        return AppConfig(
            node_name=hostname,
            borrower_name=user,
            client_id=f"cli-{uuid.uuid4().hex[:10]}",
            bind_ip=bind_ip,
            max_cpu_cores=half_cpu,
            max_memory_gb=half_mem,
            shm_size_gb=shm_gb,
            temp_workspace_dir=_default_temp_dir(),
            docker_vhdx_path=detect_docker_vhdx_path(),
        )

    def _load_or_create(self) -> AppConfig:
        APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
        ensure_ssh_keypair()

        if self._path.exists():
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                cfg = AppConfig(**raw)
                changed = False
                if not cfg.client_id:
                    cfg.client_id = f"cli-{uuid.uuid4().hex[:10]}"
                    changed = True
                nics = list_network_interfaces()
                valid_ips = {n.ip for n in nics}
                if not cfg.bind_ip or cfg.bind_ip not in valid_ips:
                    cfg.bind_ip = nics[0].ip if nics else "127.0.0.1"
                    changed = True
                if not cfg.docker_vhdx_path:
                    cfg.docker_vhdx_path = detect_docker_vhdx_path()
                    changed = True
                if changed:
                    self._save_unlocked(cfg)
                return cfg
            except Exception:
                pass

        cfg = self._build_default()
        self._save_unlocked(cfg)
        return cfg

    def _save_unlocked(self, cfg: AppConfig) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(
            json.dumps(cfg.model_dump(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def get(self) -> AppConfig:
        with self._lock:
            return self._config.model_copy(deep=True)

    def update(self, patch: dict) -> AppConfig:
        with self._lock:
            merged = self._config.model_dump()
            for k, v in patch.items():
                if k in merged and v is not None:
                    merged[k] = v
            self._config = AppConfig(**merged)
            self._save_unlocked(self._config)
            return self._config.model_copy(deep=True)

    def get_public_key(self) -> str:
        _, _, pub = ensure_ssh_keypair()
        return pub

    def get_private_key_path(self) -> str:
        priv, _, _ = ensure_ssh_keypair()
        return str(priv)

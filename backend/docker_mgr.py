import io
import logging
import os
import re
import secrets
import shutil
import socket
import stat
import string
import tarfile
import threading
import time
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .config import ConfigManager
from .models import BuildTaskState, LeaseInfo, LeaseRequest, ReadyImageInfo

logger = logging.getLogger("labgpu.docker")

try:
    import docker
    from docker.errors import DockerException, ImageNotFound, NotFound
    from docker.types import DeviceRequest, LogConfig

    _HAS_DOCKER_SDK = True
except Exception:
    docker = None
    DockerException = Exception
    ImageNotFound = Exception
    NotFound = Exception
    DeviceRequest = None
    LogConfig = None
    _HAS_DOCKER_SDK = False

MANAGED_LABEL = {"managed-by": "lab-gpu"}
WRAPPED_PREFIX = "labgpu-ssh/"

ENTRYPOINT_SCRIPT = r"""#!/bin/bash
set -e
mkdir -p /root/.ssh /var/run/sshd /workspace /workspace/.cache/torch /workspace/.cache/huggingface /workspace/.cache/pip /workspace/.tmp /etc/profile.d
chmod 700 /root/.ssh
if [ -n "$LABGPU_SSH_PUBKEY" ]; then
  printf '%s\n' "$LABGPU_SSH_PUBKEY" > /root/.ssh/authorized_keys
  chmod 600 /root/.ssh/authorized_keys
fi
if [ -n "$LABGPU_ROOT_PASSWORD" ]; then
  echo "root:$LABGPU_ROOT_PASSWORD" | chpasswd
fi
# Ensure SSH host keys exist on minimal base images
if [ ! -f /etc/ssh/ssh_host_ed25519_key ] && [ ! -f /etc/ssh/ssh_host_rsa_key ]; then
  ssh-keygen -A >/dev/null 2>&1 || true
fi
# Persist container env (PATH/conda, CUDA, cache redirects) for both login and non-interactive SSH sessions
: > /etc/profile.d/labgpu-env.sh
: > /etc/environment
while IFS='=' read -r -d '' k v; do
  [[ "$k" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
  case "$k" in
    LABGPU_SSH_PUBKEY|LABGPU_ROOT_PASSWORD|HOSTNAME|PWD|OLDPWD|SHLVL|_|HOME) continue ;;
  esac
  [[ "$v" == *$'\n'* ]] && continue
  printf '%s=%s\n' "$k" "$v" >> /etc/environment
  printf 'export %s=%q\n' "$k" "$v" >> /etc/profile.d/labgpu-env.sh
done < /proc/1/environ
chmod 644 /etc/environment /etc/profile.d/labgpu-env.sh
grep -q 'labgpu-env.sh' /root/.bashrc 2>/dev/null || echo '[ -f /etc/profile.d/labgpu-env.sh ] && source /etc/profile.d/labgpu-env.sh' >> /root/.bashrc
exec /usr/sbin/sshd -D
"""


def _generate_password(length: int = 12) -> str:
    alphabet = string.ascii_letters + string.digits
    return "Lg#" + "".join(secrets.choice(alphabet) for _ in range(length - 3))


def _normalize_image_ref(image: str) -> str:
    cleaned = image.strip()
    if not cleaned:
        return ""
    # Always ensure an explicit tag so docker-py api.pull() never pulls all tags of a repo
    last_seg = cleaned.split("/")[-1]
    if ":" not in last_seg and "@" not in last_seg:
        cleaned = f"{cleaned}:latest"
    return cleaned


def _force_rmtree(path: Path, retries: int = 3) -> None:
    """Remove a directory tree on Windows even when it contains read-only .git files or brief Docker locks."""
    if not path.exists():
        return

    def _handle_readonly(func, p, _exc_info):
        try:
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
            func(p)
        except Exception:
            pass

    for attempt in range(retries):
        try:
            shutil.rmtree(path, onerror=_handle_readonly)
            if not path.exists():
                return
        except Exception:
            pass
        if attempt < retries - 1:
            time.sleep(0.3)


def _wait_for_ssh_ready(port: int, timeout_sec: float = 5.0) -> None:
    """Wait briefly until sshd inside the container emits its SSH banner so clients can connect immediately."""
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5) as s:
                s.settimeout(0.5)
                banner = s.recv(32)
                if banner.startswith(b"SSH-"):
                    return
        except OSError:
            pass
        time.sleep(0.15)


def wrapped_image_name(base_image: str) -> str:
    cleaned = _normalize_image_ref(base_image)
    if cleaned.startswith(WRAPPED_PREFIX):
        return cleaned
    repo_tag = cleaned.split("/")[-1]
    safe = re.sub(r"[^a-zA-Z0-9._:-]+", "-", repo_tag).lower()
    return f"{WRAPPED_PREFIX}{safe}"


def _build_context_tar(base_image: str, use_china_mirror: bool) -> io.BytesIO:
    """Create an in-memory tar build context compatible with both legacy Docker builder and BuildKit."""
    mirror_cmd = ""
    if use_china_mirror:
        mirror_cmd = (
            "for f in /etc/apt/sources.list /etc/apt/sources.list.d/ubuntu.sources /etc/apt/sources.list.d/debian.sources; do "
            "if [ -f \"$f\" ]; then "
            "sed -i 's|https\\?://archive.ubuntu.com|http://mirrors.tuna.tsinghua.edu.cn|g; "
            "s|https\\?://security.ubuntu.com|http://mirrors.tuna.tsinghua.edu.cn|g; "
            "s|https\\?://deb.debian.org|http://mirrors.tuna.tsinghua.edu.cn|g' \"$f\" || true; "
            "fi; done && "
        )

    dockerfile = f"""FROM {base_image}
ENV DEBIAN_FRONTEND=noninteractive
RUN {mirror_cmd}apt-get update && \\
    apt-get install -y --no-install-recommends openssh-server git tmux rsync vim htop ca-certificates && \\
    rm -rf /var/lib/apt/lists/* && \\
    mkdir -p /var/run/sshd /root/.ssh /workspace /etc/ssh/sshd_config.d && \\
    printf 'PermitRootLogin yes\\nPubkeyAuthentication yes\\nPasswordAuthentication yes\\nUsePAM yes\\n' > /etc/ssh/sshd_config.d/00-labgpu.conf && \\
    sed -i 's/^#\\?PermitRootLogin.*/PermitRootLogin yes/' /etc/ssh/sshd_config && \\
    sed -i 's/^#\\?PubkeyAuthentication.*/PubkeyAuthentication yes/' /etc/ssh/sshd_config && \\
    sed -i 's/^#\\?PasswordAuthentication.*/PasswordAuthentication yes/' /etc/ssh/sshd_config && \\
    grep -q '^cd /workspace' /root/.bashrc || echo 'cd /workspace' >> /root/.bashrc
COPY labgpu-entrypoint.sh /usr/local/bin/labgpu-entrypoint.sh
RUN chmod +x /usr/local/bin/labgpu-entrypoint.sh
WORKDIR /workspace
EXPOSE 22
ENTRYPOINT ["/usr/local/bin/labgpu-entrypoint.sh"]
"""
    entrypoint_lf = ENTRYPOINT_SCRIPT.replace("\r\n", "\n").encode("utf-8")
    dockerfile_lf = dockerfile.replace("\r\n", "\n").encode("utf-8")

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        df_info = tarfile.TarInfo(name="Dockerfile")
        df_info.size = len(dockerfile_lf)
        tar.addfile(df_info, io.BytesIO(dockerfile_lf))

        ep_info = tarfile.TarInfo(name="labgpu-entrypoint.sh")
        ep_info.size = len(entrypoint_lf)
        ep_info.mode = 0o755
        tar.addfile(ep_info, io.BytesIO(entrypoint_lf))
    buf.seek(0)
    return buf


def _is_port_free(port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("0.0.0.0", port))
            return True
    except OSError:
        return False


class DockerManager:
    """Manages GPU Docker containers, SSH wrapper image builds, port allocation, and self-healing."""

    def __init__(self, config_mgr: ConfigManager, mock_mode: bool = False):
        self._config_mgr = config_mgr
        self._mock_mode = mock_mode
        self._client = None
        self._lock = threading.RLock()
        self._gpu_locks: Dict[int, threading.Lock] = {}
        self._leases: Dict[int, LeaseInfo] = {}
        self._reserved_ports: set = set()
        self._pending_gpus: Dict[int, str] = {}
        self._tasks: Dict[str, BuildTaskState] = {}
        self._cancelled_tasks: set = set()
        self._images_cache: List[ReadyImageInfo] = []
        self._images_cache_ts: float = 0.0
        self._last_docker_warn_ts: float = 0.0
        self._get_gpus_cb = None
        self._mock_images: List[ReadyImageInfo] = [
            ReadyImageInfo(name="labgpu-ssh/pytorch:2.4.1-cu121", size_mb=8601.6, is_wrapped=True),
            ReadyImageInfo(name="labgpu-ssh/pytorch:2.3.1-cu118", size_mb=8089.6, is_wrapped=True),
        ]

        if not self._mock_mode:
            self._connect_docker()
            self.cleanup_orphans_on_startup()

    def set_telemetry_provider(self, get_gpus_cb) -> None:
        self._get_gpus_cb = get_gpus_cb

    def _connect_docker(self) -> bool:
        if not _HAS_DOCKER_SDK:
            return False
        try:
            client = docker.from_env(timeout=5)
            client.ping()
            self._client = client
            logger.info("Connected to Docker Desktop.")
            return True
        except Exception as exc:
            now = time.time()
            if now - self._last_docker_warn_ts >= 60.0:
                self._last_docker_warn_ts = now
                logger.warning("Docker Desktop unavailable: %s", exc)
            self._client = None
            return False

    def is_available(self) -> bool:
        if self._mock_mode:
            return True
        if self._client is None:
            return self._connect_docker()
        try:
            self._client.ping()
            return True
        except Exception:
            self._client = None
            return False

    def _get_gpu_lock(self, gpu_index: int) -> threading.Lock:
        with self._lock:
            if gpu_index not in self._gpu_locks:
                self._gpu_locks[gpu_index] = threading.Lock()
            return self._gpu_locks[gpu_index]

    def cleanup_orphans_on_startup(self) -> int:
        """Self-heal on startup: re-adopt running LabGPU containers, remove exited ones and orphan temp dirs."""
        removed = 0
        adopted = 0
        cfg = self._config_mgr.get()
        active_task_ids = set()

        if self.is_available() and not self._mock_mode and self._client is not None:
            try:
                containers = self._client.containers.list(all=True, filters={"label": "managed-by=lab-gpu"})
                for c in containers:
                    labels = c.labels or {}
                    if c.status == "running" and "labgpu-gpu-index" in labels and "labgpu-task-id" in labels:
                        try:
                            gpu_idx = int(labels["labgpu-gpu-index"])
                            task_id = str(labels["labgpu-task-id"])
                            ssh_port = int(labels.get("labgpu-ssh-port", 0))
                            if gpu_idx not in self._leases and ssh_port > 0:
                                temp_dir = str(Path(cfg.temp_workspace_dir) / task_id)
                                img_name = (c.image.tags[0] if c.image and c.image.tags else c.attrs.get("Config", {}).get("Image", ""))
                                lease = LeaseInfo(
                                    task_id=task_id,
                                    gpu_index=gpu_idx,
                                    borrower=str(labels.get("labgpu-borrower", "lab-user")),
                                    client_id=str(labels.get("labgpu-client-id", "")),
                                    container_id=c.short_id,
                                    image=img_name,
                                    ssh_port=ssh_port,
                                    password=None,
                                    temp_dir=temp_dir,
                                    started_at=time.time(),
                                )
                                with self._lock:
                                    self._leases[gpu_idx] = lease
                                active_task_ids.add(task_id)
                                adopted += 1
                                continue
                        except Exception as exc:
                            logger.warning("Could not re-adopt running container %s: %s", c.short_id, exc)
                    try:
                        c.remove(force=True, v=True)
                        removed += 1
                    except Exception as exc:
                        logger.warning("Failed to remove orphan container %s: %s", c.short_id, exc)
            except Exception as exc:
                logger.warning("Failed to scan orphan containers: %s", exc)

        temp_root = Path(cfg.temp_workspace_dir)
        if temp_root.exists() and temp_root.is_dir():
            for child in temp_root.iterdir():
                if child.is_dir() and child.name.startswith("task_") and child.name not in active_task_ids:
                    _force_rmtree(child, retries=1)
        if adopted:
            logger.info("Startup self-heal re-adopted %d running LabGPU container(s).", adopted)
        if removed:
            logger.info("Startup self-heal removed %d lingering LabGPU container(s).", removed)
        return removed

    def get_active_leases(self) -> Dict[int, LeaseInfo]:
        """Return active leases, reconciling any unexpectedly exited Docker containers."""
        with self._lock:
            if not self._mock_mode and self._client is not None and self._leases:
                stale_gpus: List[int] = []
                for gpu_idx, lease in list(self._leases.items()):
                    try:
                        c = self._client.containers.get(lease.container_id)
                        if c.status not in ("running", "created", "restarting"):
                            stale_gpus.append(gpu_idx)
                    except NotFound:
                        stale_gpus.append(gpu_idx)
                    except Exception:
                        pass
                for gpu_idx in stale_gpus:
                    logger.warning("Container for GPU %d exited unexpectedly; reclaiming lease.", gpu_idx)
                    self._cleanup_lease_unlocked(gpu_idx)

            return {k: v.model_copy(deep=True) for k, v in self._leases.items()}

    def list_ready_images(self, force_refresh: bool = False) -> List[ReadyImageInfo]:
        if self._mock_mode:
            return list(self._mock_images)
        now = time.time()
        with self._lock:
            if not force_refresh and self._images_cache and (now - self._images_cache_ts) < 10.0:
                return list(self._images_cache)
        if not self.is_available() or self._client is None:
            return []
        result: List[ReadyImageInfo] = []
        try:
            for img in self._client.images.list():
                size_mb = round((img.attrs.get("Size", 0) or 0) / (1024 * 1024), 1)
                for tag in img.tags or []:
                    if tag == "<none>:<none>":
                        continue
                    is_wrapped = tag.startswith(WRAPPED_PREFIX)
                    result.append(ReadyImageInfo(name=tag, size_mb=size_mb, is_wrapped=is_wrapped))
        except Exception as exc:
            logger.warning("Failed to list Docker images: %s", exc)
        # Wrapped ready images first
        result.sort(key=lambda x: (not x.is_wrapped, x.name))
        with self._lock:
            self._images_cache = result
            self._images_cache_ts = time.time()
        return list(result)

    def _allocate_port(self) -> int:
        cfg = self._config_mgr.get()
        with self._lock:
            used = {lease.ssh_port for lease in self._leases.values()} | self._reserved_ports
            for port in range(cfg.ssh_port_start, cfg.ssh_port_end + 1):
                if port not in used and _is_port_free(port):
                    self._reserved_ports.add(port)
                    return port
        raise RuntimeError(f"No free SSH ports in range {cfg.ssh_port_start}-{cfg.ssh_port_end}")

    def _ensure_gpu_borrowable(self, gpu_index: int) -> None:
        cfg = self._config_mgr.get()
        if not cfg.sharing_enabled:
            raise RuntimeError("该节点当前已暂停对外共享")
        if self._get_gpus_cb is not None:
            gpus = self._get_gpus_cb()
            target_gpu = next((g for g in gpus if g.index == gpu_index), None)
            if target_gpu is None:
                raise RuntimeError(f"GPU {gpu_index} 不存在")
            if target_gpu.status == "HOST_BUSY":
                raise RuntimeError(
                    f"GPU {gpu_index} 当前正被机主自用（显存占用 {target_gpu.used_vram_mb} MB），暂不可借用"
                )
            if target_gpu.status == "PAUSED":
                raise RuntimeError("该节点当前已暂停对外共享")

    def start_lease(self, req: LeaseRequest) -> Tuple[str, Optional[LeaseInfo], str]:
        """
        Start a GPU lease.
        Returns: (status='running'|'building', lease_or_none, task_id)
        """
        req.image = _normalize_image_ref(req.image)
        if not req.image:
            raise RuntimeError("镜像名称不能为空")
        cfg = self._config_mgr.get()
        if not cfg.sharing_enabled:
            raise RuntimeError("该节点当前已暂停对外共享")
        if not self.is_available():
            raise RuntimeError("目标节点 Docker Desktop 未运行")

        gpu_lock = self._get_gpu_lock(req.gpu_index)
        if not gpu_lock.acquire(blocking=False):
            raise RuntimeError(f"GPU {req.gpu_index} 正在处理其他借用请求，请稍后再试")

        try:
            self._ensure_gpu_borrowable(req.gpu_index)

            with self._lock:
                if req.gpu_index in self._leases:
                    raise RuntimeError(f"GPU {req.gpu_index} 已被借用")
                if req.gpu_index in self._pending_gpus:
                    raise RuntimeError(f"GPU {req.gpu_index} 正在拉取或构建镜像，请稍后再试")

            task_id = f"task_{uuid.uuid4().hex[:8]}"
            target_image = wrapped_image_name(req.image)
            ready_names = {img.name for img in self.list_ready_images(force_refresh=True)}

            if req.image in ready_names and req.image.startswith(WRAPPED_PREFIX):
                lease = self._run_container(req, req.image, task_id)
                return "running", lease, task_id

            if target_image in ready_names:
                lease = self._run_container(req, target_image, task_id)
                return "running", lease, task_id

            # Async pull + SSH wrap + start
            task_state = BuildTaskState(
                task_id=task_id,
                gpu_index=req.gpu_index,
                image=req.image,
                stage="pulling",
                progress=5,
                logs=[f"[labgpu] 开始处理镜像 {req.image} …"],
            )
            with self._lock:
                self._tasks[task_id] = task_state
                self._pending_gpus[req.gpu_index] = task_id

            t = threading.Thread(
                target=self._async_pull_wrap_and_start,
                args=(task_id, req, target_image),
                name=f"build-{task_id}",
                daemon=True,
            )
            t.start()
            return "building", None, task_id
        finally:
            gpu_lock.release()

    def _append_task_log(self, task_id: str, line: str, stage: Optional[str] = None, progress: Optional[int] = None) -> None:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                return
            if line:
                task.logs.append(line)
                if len(task.logs) > 200:
                    task.logs = task.logs[-200:]
            if stage is not None:
                task.stage = stage
            if progress is not None:
                task.progress = progress

    def _async_pull_wrap_and_start(self, task_id: str, req: LeaseRequest, target_image: str) -> None:
        try:
            if self._mock_mode:
                self._append_task_log(task_id, f"[docker] Pulling {req.image} ...", stage="pulling", progress=25)
                time.sleep(0.8)
                if task_id in self._cancelled_tasks:
                    self._append_task_log(task_id, "[labgpu] 任务已取消", stage="cancelled")
                    return
                self._append_task_log(task_id, f"[build] 正在封装 SSH 镜像 {target_image} ...", stage="building_ssh", progress=65)
                time.sleep(0.8)
                if task_id in self._cancelled_tasks:
                    self._append_task_log(task_id, "[labgpu] 任务已取消", stage="cancelled")
                    return
                if not any(i.name == target_image for i in self._mock_images):
                    self._mock_images.insert(0, ReadyImageInfo(name=target_image, size_mb=8900.0, is_wrapped=True))
                self._append_task_log(task_id, "[docker] 启动单卡 GPU 容器并注入公钥 ...", stage="starting", progress=90)
                time.sleep(0.4)
                lease = self._run_container(req, target_image, task_id)
                with self._lock:
                    task = self._tasks[task_id]
                    task.stage = "done"
                    task.progress = 100
                    task.lease = lease
                    task.logs.append(f"[labgpu] 容器就绪，SSH 端口 {lease.ssh_port}")
                return

            assert self._client is not None
            cfg = self._config_mgr.get()

            # Step 1: Pull base image if missing
            base_exists = False
            try:
                self._client.images.get(req.image)
                base_exists = True
            except ImageNotFound:
                base_exists = False

            if not base_exists:
                self._append_task_log(task_id, f"[docker] 正在拉取基础镜像 {req.image} ...", stage="pulling", progress=15)
                for chunk in self._client.api.pull(req.image, stream=True, decode=True):
                    if task_id in self._cancelled_tasks:
                        self._append_task_log(task_id, "[labgpu] 任务已取消", stage="cancelled")
                        return
                    if "error" in chunk:
                        raise RuntimeError(chunk["error"])
                    status = chunk.get("status", "")
                    prog = chunk.get("progress", "")
                    if status:
                        self._append_task_log(task_id, f"{status} {prog}".strip())
                self._append_task_log(task_id, "[docker] 基础镜像拉取完成", progress=50)
            else:
                self._append_task_log(task_id, "[docker] 本地已存在基础镜像，跳过拉取", progress=50)

            if task_id in self._cancelled_tasks:
                self._append_task_log(task_id, "[labgpu] 任务已取消", stage="cancelled")
                return

            # Step 2: Build minimal SSH wrapper layer using tar build context
            self._append_task_log(task_id, f"[build] 构建 SSH 封装镜像 {target_image} ...", stage="building_ssh", progress=60)
            context_tar = _build_context_tar(req.image, cfg.use_china_apt_mirror)
            for chunk in self._client.api.build(
                fileobj=context_tar,
                custom_context=True,
                tag=target_image,
                rm=True,
                decode=True,
            ):
                if task_id in self._cancelled_tasks:
                    self._append_task_log(task_id, "[labgpu] 任务已取消", stage="cancelled")
                    return
                if "stream" in chunk:
                    line = chunk["stream"].strip()
                    if line:
                        self._append_task_log(task_id, line)
                elif "error" in chunk:
                    raise RuntimeError(chunk["error"])

            # Invalidate image cache so new wrapped image appears immediately
            with self._lock:
                self._images_cache_ts = 0.0

            if task_id in self._cancelled_tasks:
                self._append_task_log(task_id, "[labgpu] 任务已取消", stage="cancelled")
                return

            # Re-verify host state after a potentially long pull/build
            self._ensure_gpu_borrowable(req.gpu_index)

            # Step 3: Start container
            self._append_task_log(task_id, "[docker] 启动单卡 GPU 容器 ...", stage="starting", progress=90)
            lease = self._run_container(req, target_image, task_id)
            with self._lock:
                task = self._tasks[task_id]
                task.stage = "done"
                task.progress = 100
                task.lease = lease
                task.logs.append(f"[labgpu] 启动成功，SSH 端口 {lease.ssh_port}")
        except Exception as exc:
            logger.exception("Build/start task %s failed", task_id)
            with self._lock:
                task = self._tasks.get(task_id)
                if task:
                    task.stage = "failed"
                    task.error = str(exc)
                    task.logs.append(f"[error] {exc}")
        finally:
            with self._lock:
                if self._pending_gpus.get(req.gpu_index) == task_id:
                    self._pending_gpus.pop(req.gpu_index, None)

    def _run_container(self, req: LeaseRequest, image_name: str, task_id: str) -> LeaseInfo:
        cfg = self._config_mgr.get()
        ssh_port = self._allocate_port()
        password = _generate_password()
        temp_dir = Path(cfg.temp_workspace_dir) / task_id
        try:
            temp_dir.mkdir(parents=True, exist_ok=True)

            env = {
                "LABGPU_SSH_PUBKEY": req.public_key.strip(),
                "LABGPU_ROOT_PASSWORD": password,
                "XDG_CACHE_HOME": "/workspace/.cache",
                "TORCH_HOME": "/workspace/.cache/torch",
                "HF_HOME": "/workspace/.cache/huggingface",
                "PIP_CACHE_DIR": "/workspace/.cache/pip",
                "TMPDIR": "/workspace/.tmp",
            }
            labels = {
                "managed-by": "lab-gpu",
                "labgpu-gpu-index": str(req.gpu_index),
                "labgpu-borrower": req.borrower,
                "labgpu-client-id": req.client_id,
                "labgpu-task-id": task_id,
                "labgpu-ssh-port": str(ssh_port),
            }

            if self._mock_mode:
                container_id = uuid.uuid4().hex[:12]
            else:
                assert self._client is not None
                device_requests = [
                    DeviceRequest(device_ids=[str(req.gpu_index)], capabilities=[["gpu"]])
                ]
                log_config = LogConfig(
                    type=LogConfig.types.JSON,
                    config={"max-size": "50m", "max-file": "1"},
                )
                container = self._client.containers.run(
                    image=image_name,
                    name=f"labgpu-g{req.gpu_index}-{task_id}",
                    detach=True,
                    ports={"22/tcp": ssh_port},
                    volumes={str(temp_dir): {"bind": "/workspace", "mode": "rw"}},
                    working_dir="/workspace",
                    environment=env,
                    labels=labels,
                    device_requests=device_requests,
                    nano_cpus=int(cfg.max_cpu_cores * 1_000_000_000),
                    mem_limit=f"{cfg.max_memory_gb}g",
                    shm_size=f"{cfg.shm_size_gb}g",
                    log_config=log_config,
                )
                container_id = container.short_id
                _wait_for_ssh_ready(ssh_port, timeout_sec=5.0)

            lease = LeaseInfo(
                task_id=task_id,
                gpu_index=req.gpu_index,
                borrower=req.borrower,
                client_id=req.client_id,
                container_id=container_id,
                image=image_name,
                ssh_port=ssh_port,
                password=password,
                temp_dir=str(temp_dir),
                started_at=time.time(),
            )
            with self._lock:
                self._leases[req.gpu_index] = lease
            return lease
        except Exception:
            _force_rmtree(temp_dir, retries=1)
            raise
        finally:
            with self._lock:
                self._reserved_ports.discard(ssh_port)

    def get_task(self, task_id: str) -> Optional[BuildTaskState]:
        with self._lock:
            t = self._tasks.get(task_id)
            return t.model_copy(deep=True) if t else None

    def cancel_task(self, task_id: str) -> bool:
        with self._lock:
            if task_id in self._tasks:
                self._cancelled_tasks.add(task_id)
                return True
            return False

    def start_prepull_image(self, base_image: str) -> str:
        """Pre-pull a base image and build its labgpu-ssh wrapper locally without starting a container."""
        image_clean = _normalize_image_ref(base_image)
        if not image_clean:
            raise RuntimeError("镜像名称不能为空")
        if not self.is_available():
            raise RuntimeError("本机 Docker Desktop 未运行")

        task_id = f"img_{uuid.uuid4().hex[:8]}"
        target_image = wrapped_image_name(image_clean)
        task_state = BuildTaskState(
            task_id=task_id,
            gpu_index=-1,
            image=image_clean,
            stage="pulling",
            progress=5,
            logs=[f"[labgpu] 开始预装镜像 {image_clean} …"],
        )
        with self._lock:
            self._tasks[task_id] = task_state

        t = threading.Thread(
            target=self._async_prepull_only,
            args=(task_id, image_clean, target_image),
            name=f"prepull-{task_id}",
            daemon=True,
        )
        t.start()
        return task_id

    def _async_prepull_only(self, task_id: str, base_image: str, target_image: str) -> None:
        try:
            if self._mock_mode:
                self._append_task_log(task_id, f"[docker] Pulling {base_image} ...", stage="pulling", progress=30)
                time.sleep(0.8)
                if task_id in self._cancelled_tasks:
                    self._append_task_log(task_id, "[labgpu] 任务已取消", stage="cancelled")
                    return
                self._append_task_log(task_id, f"[build] 正在封装 SSH 镜像 {target_image} ...", stage="building_ssh", progress=70)
                time.sleep(0.8)
                if task_id in self._cancelled_tasks:
                    self._append_task_log(task_id, "[labgpu] 任务已取消", stage="cancelled")
                    return
                if not any(i.name == target_image for i in self._mock_images):
                    self._mock_images.insert(0, ReadyImageInfo(name=target_image, size_mb=9420.8, is_wrapped=True))
                self._append_task_log(task_id, f"[labgpu] 预装完成：{target_image}（已就绪，可秒开）", stage="done", progress=100)
                return

            assert self._client is not None
            cfg = self._config_mgr.get()

            base_exists = False
            try:
                self._client.images.get(base_image)
                base_exists = True
            except ImageNotFound:
                base_exists = False

            if not base_exists:
                self._append_task_log(task_id, f"[docker] 正在拉取基础镜像 {base_image} ...", stage="pulling", progress=15)
                for chunk in self._client.api.pull(base_image, stream=True, decode=True):
                    if task_id in self._cancelled_tasks:
                        self._append_task_log(task_id, "[labgpu] 任务已取消", stage="cancelled")
                        return
                    if "error" in chunk:
                        raise RuntimeError(chunk["error"])
                    status = chunk.get("status", "")
                    prog = chunk.get("progress", "")
                    if status:
                        self._append_task_log(task_id, f"{status} {prog}".strip())
                self._append_task_log(task_id, "[docker] 基础镜像拉取完成", progress=55)
            else:
                self._append_task_log(task_id, "[docker] 本地已存在基础镜像，跳过拉取", progress=55)

            if task_id in self._cancelled_tasks:
                self._append_task_log(task_id, "[labgpu] 任务已取消", stage="cancelled")
                return

            self._append_task_log(task_id, f"[build] 构建 SSH 封装镜像 {target_image} ...", stage="building_ssh", progress=65)
            context_tar = _build_context_tar(base_image, cfg.use_china_apt_mirror)
            for chunk in self._client.api.build(
                fileobj=context_tar,
                custom_context=True,
                tag=target_image,
                rm=True,
                decode=True,
            ):
                if task_id in self._cancelled_tasks:
                    self._append_task_log(task_id, "[labgpu] 任务已取消", stage="cancelled")
                    return
                if "stream" in chunk:
                    line = chunk["stream"].strip()
                    if line:
                        self._append_task_log(task_id, line)
                elif "error" in chunk:
                    raise RuntimeError(chunk["error"])

            with self._lock:
                self._images_cache_ts = 0.0
            self._append_task_log(task_id, f"[labgpu] 预装完成：{target_image}（已就绪，可秒开）", stage="done", progress=100)
        except Exception as exc:
            logger.exception("Prepull task %s failed", task_id)
            with self._lock:
                task = self._tasks.get(task_id)
                if task:
                    task.stage = "failed"
                    task.error = str(exc)
                    task.logs.append(f"[error] {exc}")

    def delete_image(self, image_name: str) -> bool:
        """Delete a locally cached LabGPU wrapped image if not in use by an active lease."""
        with self._lock:
            for lease in self._leases.values():
                if lease.image == image_name:
                    raise RuntimeError("该镜像正被运行中的容器使用，无法删除")

        if self._mock_mode:
            before = len(self._mock_images)
            self._mock_images = [i for i in self._mock_images if i.name != image_name]
            return len(self._mock_images) < before

        if not self.is_available() or self._client is None:
            raise RuntimeError("本机 Docker Desktop 未运行")
        self._client.images.remove(image=image_name, force=False)
        with self._lock:
            self._images_cache_ts = 0.0
        return True

    def release_lease(self, gpu_index: int, client_id: Optional[str] = None, force: bool = False) -> bool:
        gpu_lock = self._get_gpu_lock(gpu_index)
        with gpu_lock:
            with self._lock:
                lease = self._leases.get(gpu_index)
                if not lease:
                    return False
                if not force and client_id and lease.client_id != client_id:
                    raise PermissionError("只能释放自己借用的显卡（机主可使用强制停止）")
                self._cleanup_lease_unlocked(gpu_index)
                return True

    def force_stop_all(self) -> int:
        with self._lock:
            gpu_indices = list(self._leases.keys())
        count = 0
        for idx in gpu_indices:
            if self.release_lease(idx, force=True):
                count += 1
        return count

    def _cleanup_lease_unlocked(self, gpu_index: int) -> None:
        lease = self._leases.pop(gpu_index, None)
        if not lease:
            return
        if not self._mock_mode and self._client is not None:
            try:
                c = self._client.containers.get(lease.container_id)
                c.remove(force=True, v=True)
            except NotFound:
                pass
            except Exception as exc:
                logger.warning("Error removing container %s: %s", lease.container_id, exc)

        if lease.temp_dir:
            _force_rmtree(Path(lease.temp_dir))

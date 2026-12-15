import json
import logging
import sys
import time
import uuid
from pathlib import Path
from typing import Dict, List, Optional

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .config import APP_DATA_DIR, ConfigManager, detect_docker_vhdx_path, list_network_interfaces
from .discovery import DiscoveryManager
from .docker_mgr import DockerManager
from .models import (
    BuildTaskState,
    LeaseInfo,
    LeaseRequest,
    LeaseResponse,
    NodeStatus,
    ReadyImageInfo,
    ReleaseRequest,
)
from .ssh_config import build_config_block, remove_ssh_host, sanitize_alias, upsert_ssh_host
from .storage import StorageManager, configure_windows_firewall
from .telemetry import TelemetryManager

logger = logging.getLogger("labgpu.api")

MY_LEASES_CACHE_PATH = APP_DATA_DIR / "my_leases.json"
_BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
FRONTEND_DIR = _BASE_DIR / "frontend"


class UiBorrowRequest(BaseModel):
    node_id: str
    node_name: str
    ip: str
    http_port: int
    gpu_index: int
    image: str
    pull_if_missing: bool = False


class UiReleaseRequest(BaseModel):
    node_id: str
    ip: str
    http_port: int
    gpu_index: int
    alias: str = ""


class UiTaskQuery(BaseModel):
    node_id: str
    node_name: str
    ip: str
    http_port: int
    task_id: str


class UiLocalImageRequest(BaseModel):
    image: str


class LocalLeaseStore:
    """Persists borrower-side connection secrets (alias, password, ssh_config) across client restarts."""

    def __init__(self, path: Path = MY_LEASES_CACHE_PATH):
        self._path = path
        self._data: Dict[str, dict] = self._load()

    def _load(self) -> Dict[str, dict]:
        if self._path.exists():
            try:
                return json.loads(self._path.read_text(encoding="utf-8"))
            except Exception:
                return {}
        return {}

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")

    def key(self, node_id: str, gpu_index: int) -> str:
        return f"{node_id}:{gpu_index}"

    def put(self, node_id: str, gpu_index: int, record: dict) -> None:
        self._data[self.key(node_id, gpu_index)] = record
        self._save()

    def get(self, node_id: str, gpu_index: int) -> Optional[dict]:
        return self._data.get(self.key(node_id, gpu_index))

    def remove(self, node_id: str, gpu_index: int) -> None:
        if self._data.pop(self.key(node_id, gpu_index), None) is not None:
            self._save()

    def list_all(self) -> List[dict]:
        return [dict(v) for v in self._data.values()]


class LabGpuAppContext:
    def __init__(self, mock_mode: bool = False):
        self.mock_mode = mock_mode
        self.config_mgr = ConfigManager()
        self.docker_mgr = DockerManager(self.config_mgr, mock_mode=mock_mode)
        self.telemetry_mgr = TelemetryManager(
            self.config_mgr,
            get_active_leases=self.docker_mgr.get_active_leases,
            mock_mode=mock_mode,
        )
        self.docker_mgr.set_telemetry_provider(self.telemetry_mgr.get_gpus)
        self.storage_mgr = StorageManager(self.config_mgr, self.docker_mgr, mock_mode=mock_mode)
        self.discovery_mgr = DiscoveryManager(
            self.config_mgr,
            get_self_status=self.get_self_status,
            mock_mode=mock_mode,
        )
        self.lease_store = LocalLeaseStore()
        self._mock_remote_tasks: Dict[str, BuildTaskState] = {}

    def start(self) -> None:
        self.telemetry_mgr.start()
        self.discovery_mgr.start()

    def stop(self) -> None:
        self.discovery_mgr.stop()
        self.telemetry_mgr.stop()

    def get_self_status(self) -> NodeStatus:
        cfg = self.config_mgr.get()
        gpus = self.telemetry_mgr.get_gpus()
        images = self.docker_mgr.list_ready_images()
        return NodeStatus(
            node_id=cfg.client_id,
            node_name=cfg.node_name,
            ip=cfg.bind_ip,
            http_port=cfg.http_port,
            online=True,
            is_self=True,
            sharing_enabled=cfg.sharing_enabled,
            docker_available=self.docker_mgr.is_available(),
            max_cpu_cores=cfg.max_cpu_cores,
            max_memory_gb=cfg.max_memory_gb,
            shm_size_gb=cfg.shm_size_gb,
            gpus=gpus,
            ready_images=images,
            last_seen=time.time(),
            discovery_source="self",
        )


def create_app(ctx: LabGpuAppContext) -> FastAPI:
    app = FastAPI(title="LabGPU", version="2.0.0")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def restrict_local_ui_api(request: Request, call_next):
        if request.url.path.startswith("/api/ui/"):
            client_host = request.client.host if request.client else ""
            if client_host not in ("127.0.0.1", "::1", "localhost"):
                return JSONResponse(status_code=403, content={"detail": "Local UI API is restricted to localhost"})
        return await call_next(request)

    def _verify_token(x_labgpu_token: Optional[str]) -> None:
        cfg = ctx.config_mgr.get()
        if cfg.shared_token and x_labgpu_token != cfg.shared_token:
            raise HTTPException(status_code=401, detail="Invalid LabGPU shared token")

    def _peer_headers() -> Dict[str, str]:
        cfg = ctx.config_mgr.get()
        return {"X-LabGPU-Token": cfg.shared_token} if cfg.shared_token else {}

    def _finalize_borrower_lease(node_id: str, node_name: str, ip: str, lease: LeaseInfo) -> dict:
        alias = sanitize_alias(node_name, lease.gpu_index, host_ip=ip)
        lease.alias = alias
        cfg_block = upsert_ssh_host(alias, ip, lease.ssh_port, ctx.config_mgr.get_private_key_path())
        rec = {
            "node_id": node_id,
            "node_name": node_name,
            "ip": ip,
            "gpu_index": lease.gpu_index,
            "alias": alias,
            "ssh_port": lease.ssh_port,
            "password": lease.password,
            "temp_dir": lease.temp_dir,
            "image": lease.image,
            "container_id": lease.container_id,
            "ssh_config_block": cfg_block,
            "started_at": lease.started_at,
        }
        ctx.lease_store.put(node_id, lease.gpu_index, rec)
        return rec

    def _sync_peer_now(ip: str, http_port: int) -> None:
        """Immediately pull fresh NodeStatus from a peer so the UI updates without waiting for UDP."""
        try:
            with httpx.Client(timeout=3.0, trust_env=False) as client:
                r = client.get(f"http://{ip}:{http_port}/api/node/status", headers=_peer_headers())
                if r.status_code == 200:
                    peer = NodeStatus(**r.json())
                    if ip and ip not in ("127.0.0.1", "localhost"):
                        peer.ip = ip
                    ctx.discovery_mgr.upsert_peer_snapshot(peer)
        except Exception:
            pass

    # =========================================================================
    # P2P NODE API (Peer-to-Peer)
    # =========================================================================

    @app.get("/api/node/status", response_model=NodeStatus)
    def node_status(x_labgpu_token: Optional[str] = Header(default=None)):
        _verify_token(x_labgpu_token)
        status = ctx.get_self_status()
        status.is_self = False
        for g in status.gpus:
            if g.lease:
                g.lease.password = None
        return status

    @app.get("/api/node/images", response_model=List[ReadyImageInfo])
    def node_images(x_labgpu_token: Optional[str] = Header(default=None)):
        _verify_token(x_labgpu_token)
        return ctx.docker_mgr.list_ready_images()

    @app.post("/api/node/lease", response_model=LeaseResponse)
    def node_lease(req: LeaseRequest, x_labgpu_token: Optional[str] = Header(default=None)):
        _verify_token(x_labgpu_token)
        try:
            status_str, lease, task_id = ctx.docker_mgr.start_lease(req)
            ctx.telemetry_mgr.poll_once()
            return LeaseResponse(status=status_str, task_id=task_id, lease=lease)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/node/tasks/{task_id}", response_model=BuildTaskState)
    def node_task_status(task_id: str, x_labgpu_token: Optional[str] = Header(default=None)):
        _verify_token(x_labgpu_token)
        task = ctx.docker_mgr.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        return task

    @app.post("/api/node/tasks/{task_id}/cancel")
    def node_task_cancel(task_id: str, x_labgpu_token: Optional[str] = Header(default=None)):
        _verify_token(x_labgpu_token)
        ok = ctx.docker_mgr.cancel_task(task_id)
        return {"ok": ok}

    @app.post("/api/node/release")
    def node_release(req: ReleaseRequest, x_labgpu_token: Optional[str] = Header(default=None)):
        _verify_token(x_labgpu_token)
        try:
            ok = ctx.docker_mgr.release_lease(req.gpu_index, client_id=req.client_id, force=req.force)
            ctx.telemetry_mgr.poll_once()
            return {"ok": ok}
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # =========================================================================
    # LOCAL UI API (Called by Desktop Frontend)
    # =========================================================================

    @app.get("/api/ui/overview")
    def ui_overview():
        cfg = ctx.config_mgr.get()
        self_node = ctx.get_self_status()
        peers = ctx.discovery_mgr.get_peers()

        # Collect all active leases belonging to this client_id across peers
        my_leases = []
        active_lease_keys = set()
        online_peer_ids = set()
        for peer in peers:
            if not peer.online:
                continue
            online_peer_ids.add(peer.node_id)
            for gpu in peer.gpus:
                if gpu.status == "ALLOCATED" and gpu.lease and gpu.lease.client_id == cfg.client_id:
                    active_lease_keys.add((peer.node_id, gpu.index))
                    cached = ctx.lease_store.get(peer.node_id, gpu.index)
                    if not cached or cached.get("container_id") != gpu.lease.container_id or cached.get("ssh_port") != gpu.lease.ssh_port:
                        # Auto-heal ~/.ssh/config if user closed the drawer during async build or restarted client
                        cached = _finalize_borrower_lease(peer.node_id, peer.node_name, peer.ip, gpu.lease)
                    alias = cached.get("alias") or sanitize_alias(peer.node_name, gpu.index, host_ip=peer.ip)
                    ssh_block = cached.get("ssh_config_block") or build_config_block(
                        alias, peer.ip, gpu.lease.ssh_port, ctx.config_mgr.get_private_key_path()
                    )
                    my_leases.append(
                        {
                            "node_id": peer.node_id,
                            "node_name": peer.node_name,
                            "ip": peer.ip,
                            "http_port": peer.http_port,
                            "gpu_index": gpu.index,
                            "gpu_model": gpu.model,
                            "alias": alias,
                            "ssh_port": gpu.lease.ssh_port,
                            "password": cached.get("password") or "（客户端重启前生成，请用 SSH 密钥直连）",
                            "temp_dir": cached.get("temp_dir") or gpu.lease.temp_dir or "/workspace",
                            "ssh_config_block": ssh_block,
                            "started_at": gpu.lease.started_at,
                            "image": gpu.lease.image,
                        }
                    )

        # Clean up stale local SSH config entries for leases forcefully stopped on an online host
        for rec in ctx.lease_store.list_all():
            nid = rec.get("node_id")
            gidx = rec.get("gpu_index")
            if nid in online_peer_ids and (nid, gidx) not in active_lease_keys:
                if rec.get("alias"):
                    remove_ssh_host(rec["alias"])
                ctx.lease_store.remove(nid, gidx)

        return {
            "self_node": self_node.model_dump(),
            "peers": [p.model_dump() for p in peers],
            "my_leases": my_leases,
            "client_id": cfg.client_id,
            "borrower_name": cfg.borrower_name,
            "mock_mode": ctx.mock_mode,
        }

    @app.post("/api/ui/refresh")
    def ui_refresh():
        ctx.telemetry_mgr.poll_once()
        ctx.discovery_mgr.trigger_broadcast_now()
        ctx.discovery_mgr.poll_static_peers_once()
        ctx.discovery_mgr.trigger_lan_scan_now()
        return {"ok": True}

    @app.post("/api/ui/borrow")
    def ui_borrow(req: UiBorrowRequest):
        cfg = ctx.config_mgr.get()
        pub_key = ctx.config_mgr.get_public_key()
        lease_payload = LeaseRequest(
            gpu_index=req.gpu_index,
            image=req.image,
            pull_if_missing=req.pull_if_missing,
            borrower=cfg.borrower_name or "lab-user",
            client_id=cfg.client_id,
            public_key=pub_key,
        )

        # Handle simulated remote peer in --mock mode
        if ctx.mock_mode and req.node_id.startswith("mock-"):
            peers = {p.node_id: p for p in ctx.discovery_mgr.get_peers()}
            peer = peers.get(req.node_id)
            if not peer:
                raise HTTPException(status_code=404, detail="Mock peer not found")
            gpu = next((g for g in peer.gpus if g.index == req.gpu_index), None)
            if not gpu or gpu.status != "IDLE":
                raise HTTPException(status_code=400, detail="该 GPU 当前不可借用")

            task_id = f"task_{uuid.uuid4().hex[:8]}"
            ssh_port = 20004 + req.gpu_index
            lease = LeaseInfo(
                task_id=task_id,
                gpu_index=req.gpu_index,
                borrower=lease_payload.borrower,
                client_id=cfg.client_id,
                container_id=uuid.uuid4().hex[:12],
                image=req.image if req.image.startswith("labgpu-ssh/") else f"labgpu-ssh/{req.image.split('/')[-1]}",
                ssh_port=ssh_port,
                password="Lg#" + uuid.uuid4().hex[:9],
                temp_dir=rf"D:\LabGPU_Temp\{task_id}",
                started_at=time.time(),
            )
            if req.pull_if_missing:
                tstate = BuildTaskState(
                    task_id=task_id,
                    gpu_index=req.gpu_index,
                    image=req.image,
                    stage="pulling",
                    progress=25,
                    logs=[f"[docker] 正在拉取 {req.image} ..."],
                )
                ctx._mock_remote_tasks[task_id] = tstate

                def _finish_mock():
                    time.sleep(0.9)
                    tstate.stage = "building_ssh"
                    tstate.progress = 65
                    tstate.logs.append(f"[build] 安装 openssh-server / git / tmux 并封装 {lease.image} ...")
                    time.sleep(0.9)
                    gpu.status = "ALLOCATED"
                    gpu.used_vram_mb = 1280
                    gpu.utilization = 5
                    gpu.temperature = 40
                    gpu.lease = lease
                    ctx.discovery_mgr.upsert_peer_snapshot(peer)
                    tstate.stage = "done"
                    tstate.progress = 100
                    tstate.lease = lease
                    tstate.logs.append(f"[labgpu] 启动成功，SSH 端口 {ssh_port}")

                import threading
                threading.Thread(target=_finish_mock, daemon=True).start()
                return {"status": "building", "task_id": task_id}

            gpu.status = "ALLOCATED"
            gpu.used_vram_mb = 1280
            gpu.utilization = 5
            gpu.temperature = 40
            gpu.lease = lease
            ctx.discovery_mgr.upsert_peer_snapshot(peer)
            rec = _finalize_borrower_lease(peer.node_id, peer.node_name, peer.ip, lease)
            return {"status": "running", "task_id": task_id, "lease": rec}

        # Real peer HTTP request (bypass system proxy for LAN traffic)
        url = f"http://{req.ip}:{req.http_port}/api/node/lease"
        try:
            with httpx.Client(timeout=20.0, trust_env=False) as client:
                resp = client.post(url, json=lease_payload.model_dump(), headers=_peer_headers())
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"无法连接目标节点 {req.ip}:{req.http_port}：{exc}")

        if resp.status_code != 200:
            detail = resp.json().get("detail", resp.text) if resp.headers.get("content-type", "").startswith("application/json") else resp.text
            raise HTTPException(status_code=resp.status_code, detail=detail)

        data = LeaseResponse(**resp.json())
        if data.status == "running" and data.lease:
            rec = _finalize_borrower_lease(req.node_id, req.node_name, req.ip, data.lease)
            _sync_peer_now(req.ip, req.http_port)
            return {"status": "running", "task_id": data.task_id, "lease": rec}
        return {"status": "building", "task_id": data.task_id}

    @app.post("/api/ui/borrow/task")
    def ui_borrow_task(q: UiTaskQuery):
        if ctx.mock_mode and q.node_id.startswith("mock-"):
            t = ctx._mock_remote_tasks.get(q.task_id)
            if not t:
                raise HTTPException(status_code=404, detail="Task not found")
            res = t.model_dump()
            if t.stage == "done" and t.lease:
                rec = _finalize_borrower_lease(q.node_id, q.node_name, q.ip, t.lease)
                res["lease"] = rec
            return res

        url = f"http://{q.ip}:{q.http_port}/api/node/tasks/{q.task_id}"
        try:
            with httpx.Client(timeout=8.0, trust_env=False) as client:
                resp = client.get(url, headers=_peer_headers())
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"查询任务失败：{exc}")

        if resp.status_code != 200:
            raise HTTPException(status_code=resp.status_code, detail=resp.text)

        task = BuildTaskState(**resp.json())
        res = task.model_dump()
        if task.stage == "done" and task.lease:
            rec = _finalize_borrower_lease(q.node_id, q.node_name, q.ip, task.lease)
            _sync_peer_now(q.ip, q.http_port)
            res["lease"] = rec
        return res

    @app.post("/api/ui/borrow/cancel")
    def ui_borrow_cancel(q: UiTaskQuery):
        if ctx.mock_mode and q.node_id.startswith("mock-"):
            t = ctx._mock_remote_tasks.get(q.task_id)
            if t:
                t.stage = "cancelled"
            return {"ok": True}
        url = f"http://{q.ip}:{q.http_port}/api/node/tasks/{q.task_id}/cancel"
        try:
            with httpx.Client(timeout=5.0, trust_env=False) as client:
                client.post(url, headers=_peer_headers())
        except Exception:
            pass
        return {"ok": True}

    @app.post("/api/ui/release")
    def ui_release(req: UiReleaseRequest):
        cfg = ctx.config_mgr.get()
        if ctx.mock_mode and req.node_id.startswith("mock-"):
            peers = {p.node_id: p for p in ctx.discovery_mgr.get_peers()}
            peer = peers.get(req.node_id)
            if peer:
                gpu = next((g for g in peer.gpus if g.index == req.gpu_index), None)
                if gpu:
                    gpu.status = "IDLE"
                    gpu.used_vram_mb = 320
                    gpu.utilization = 1
                    gpu.temperature = 33
                    gpu.lease = None
                    ctx.discovery_mgr.upsert_peer_snapshot(peer)
            if req.alias:
                remove_ssh_host(req.alias)
            ctx.lease_store.remove(req.node_id, req.gpu_index)
            return {"ok": True}

        url = f"http://{req.ip}:{req.http_port}/api/node/release"
        payload = ReleaseRequest(gpu_index=req.gpu_index, client_id=cfg.client_id, force=False)
        try:
            with httpx.Client(timeout=15.0, trust_env=False) as client:
                resp = client.post(url, json=payload.model_dump(), headers=_peer_headers())
                if resp.status_code != 200:
                    raise HTTPException(status_code=resp.status_code, detail=resp.text)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"释放请求失败：{exc}")

        if req.alias:
            remove_ssh_host(req.alias)
        ctx.lease_store.remove(req.node_id, req.gpu_index)
        _sync_peer_now(req.ip, req.http_port)
        return {"ok": True}

    @app.post("/api/ui/local/force-stop")
    def ui_local_force_stop():
        count = ctx.docker_mgr.force_stop_all()
        ctx.telemetry_mgr.poll_once()
        return {"ok": True, "stopped": count}

    @app.post("/api/ui/local/images/pull")
    def ui_local_image_pull(req: UiLocalImageRequest):
        try:
            task_id = ctx.docker_mgr.start_prepull_image(req.image)
            return {"task_id": task_id}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/ui/local/images/tasks/{task_id}")
    def ui_local_image_task(task_id: str):
        task = ctx.docker_mgr.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        return task.model_dump()

    @app.post("/api/ui/local/images/tasks/{task_id}/cancel")
    def ui_local_image_cancel(task_id: str):
        return {"ok": ctx.docker_mgr.cancel_task(task_id)}

    @app.post("/api/ui/local/images/delete")
    def ui_local_image_delete(req: UiLocalImageRequest):
        try:
            ok = ctx.docker_mgr.delete_image(req.image)
            return {"ok": ok}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/ui/storage")
    def ui_storage():
        return ctx.storage_mgr.get_stats().model_dump()

    @app.post("/api/ui/storage/clean")
    def ui_storage_clean():
        return ctx.storage_mgr.run_normal_cleanup()

    @app.post("/api/ui/storage/compact")
    def ui_storage_compact():
        try:
            return ctx.storage_mgr.run_vhdx_compact()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/ui/config")
    def ui_get_config():
        cfg = ctx.config_mgr.get()
        return {
            "config": cfg.model_dump(),
            "public_key": ctx.config_mgr.get_public_key(),
            "private_key_path": ctx.config_mgr.get_private_key_path(),
            "interfaces": [n.model_dump() for n in list_network_interfaces()],
        }

    @app.put("/api/ui/config")
    def ui_update_config(patch: dict):
        updated = ctx.config_mgr.update(patch)
        ctx.telemetry_mgr.poll_once()
        ctx.discovery_mgr.trigger_broadcast_now()
        if "static_peers" in patch:
            import threading
            threading.Thread(target=ctx.discovery_mgr.poll_static_peers_once, daemon=True).start()
        return {"config": updated.model_dump()}

    @app.get("/api/ui/detect-vhdx")
    def ui_detect_vhdx():
        return {"path": detect_docker_vhdx_path()}

    @app.post("/api/ui/firewall")
    def ui_firewall():
        cfg = ctx.config_mgr.get()
        return configure_windows_firewall(
            cfg.http_port, cfg.udp_port, cfg.ssh_port_start, cfg.ssh_port_end
        )

    # Static Frontend Assets
    if FRONTEND_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")

    @app.get("/")
    def index():
        idx = FRONTEND_DIR / "index.html"
        if idx.exists():
            return FileResponse(str(idx))
        return {"status": "LabGPU backend running"}

    return app

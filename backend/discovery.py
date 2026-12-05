import json
import logging
import socket
import threading
import time
from typing import Callable, Dict, List, Optional

import httpx

from .config import ConfigManager, get_subnet_broadcast_addresses, resolve_active_bind_ip
from .models import GpuTelemetry, LeaseInfo, NodeStatus, ReadyImageInfo

logger = logging.getLogger("labgpu.discovery")

BROADCAST_INTERVAL_SEC = 4.0
OFFLINE_TIMEOUT_SEC = 25.0
UDP_SAFE_PAYLOAD_BYTES = 1200
HTTP_SYNC_COOLDOWN_SEC = 30.0


class DiscoveryManager:
    """
    Peer-to-peer LAN discovery:
    1) Broadcasts local NodeStatus every 4s over UDP.
    2) Listens for peers' UDP broadcasts.
    3) Polls configured static_peers via HTTP JSON API as campus-network fallback.
    """

    def __init__(
        self,
        config_mgr: ConfigManager,
        get_self_status: Callable[[], NodeStatus],
        mock_mode: bool = False,
    ):
        self._config_mgr = config_mgr
        self._get_self_status = get_self_status
        self._mock_mode = mock_mode
        self._lock = threading.RLock()
        self._peers: Dict[str, NodeStatus] = {}
        self._stop_event = threading.Event()
        self._broadcast_wakeup = threading.Event()
        self._last_http_sync: Dict[str, float] = {}
        self._last_warn_ts: Dict[str, float] = {}
        self._threads: List[threading.Thread] = []

        if self._mock_mode:
            self._seed_mock_peers()

    def _seed_mock_peers(self) -> None:
        now = time.time()
        self._peers["mock-zhang"] = NodeStatus(
            node_id="mock-zhang",
            node_name="张师兄-4090-Dual",
            ip="192.168.1.108",
            http_port=8765,
            online=True,
            is_self=False,
            sharing_enabled=True,
            docker_available=True,
            max_cpu_cores=16,
            max_memory_gb=32,
            shm_size_gb=12,
            last_seen=now,
            discovery_source="mock",
            ready_images=[
                ReadyImageInfo(name="labgpu-ssh/pytorch:2.4.1-cu121", size_mb=8601.6, is_wrapped=True),
                ReadyImageInfo(name="labgpu-ssh/pytorch:2.3.1-cu118", size_mb=8089.6, is_wrapped=True),
            ],
            gpus=[
                GpuTelemetry(index=0, model="RTX 4090", total_vram_mb=24576, used_vram_mb=410, utilization=2, temperature=34, status="IDLE"),
                GpuTelemetry(index=1, model="RTX 4090", total_vram_mb=24576, used_vram_mb=18900, utilization=94, temperature=71, status="ALLOCATED", lease=LeaseInfo(
                    task_id="task_demo1",
                    gpu_index=1,
                    borrower="陈同学",
                    client_id="cli-chen",
                    container_id="a71d0e44b912",
                    image="labgpu-ssh/pytorch:2.4.1-cu121",
                    ssh_port=20001,
                    started_at=now - 9420,
                )),
            ],
        )
        self._peers["mock-wang"] = NodeStatus(
            node_id="mock-wang",
            node_name="王师姐-4090",
            ip="192.168.1.115",
            http_port=8765,
            online=True,
            is_self=False,
            sharing_enabled=True,
            docker_available=True,
            max_cpu_cores=12,
            max_memory_gb=24,
            shm_size_gb=8,
            last_seen=now,
            discovery_source="mock",
            ready_images=[ReadyImageInfo(name="labgpu-ssh/pytorch:2.4.1-cu121", size_mb=8601.6, is_wrapped=True)],
            gpus=[
                GpuTelemetry(index=0, model="RTX 4090", total_vram_mb=24576, used_vram_mb=11468, utilization=61, temperature=64, status="HOST_BUSY"),
            ],
        )
        self._peers["mock-zhao"] = NodeStatus(
            node_id="mock-zhao",
            node_name="赵同学-3090",
            ip="192.168.1.132",
            http_port=8765,
            online=False,
            is_self=False,
            sharing_enabled=True,
            docker_available=False,
            max_cpu_cores=8,
            max_memory_gb=16,
            shm_size_gb=8,
            last_seen=now - 120,
            discovery_source="mock",
            gpus=[GpuTelemetry(index=0, model="RTX 3090", total_vram_mb=24576, used_vram_mb=0, utilization=0, temperature=0, status="OFFLINE")],
        )

    def start(self) -> None:
        self._stop_event.clear()
        targets = [
            ("udp-broadcast", self._broadcast_loop),
            ("udp-listener", self._listen_loop),
            ("static-peers-poll", self._static_peers_loop),
        ]
        for name, fn in targets:
            t = threading.Thread(target=fn, name=name, daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._stop_event.set()
        self._broadcast_wakeup.set()

    def trigger_broadcast_now(self) -> None:
        """Wake the UDP broadcast loop immediately (e.g. after changing NIC or refreshing)."""
        self._broadcast_wakeup.set()

    def _warn_throttled(self, key: str, msg: str, *args, interval: float = 60.0) -> None:
        now = time.time()
        if now - self._last_warn_ts.get(key, 0.0) >= interval:
            self._last_warn_ts[key] = now
            logger.warning(msg, *args)

    def _build_compact_udp_payload(self, status: NodeStatus) -> bytes:
        """Build a UDP beacon kept below MTU (~1200 bytes) to avoid Wi-Fi IP fragmentation loss."""
        payload_dict = status.model_dump()
        payload_dict["is_self"] = False
        wrapped_only = [img for img in payload_dict.get("ready_images", []) if img.get("is_wrapped")]
        for g in payload_dict.get("gpus", []):
            if g.get("lease"):
                g["lease"]["password"] = None

        payload_dict["ready_images"] = wrapped_only[:20]
        raw = json.dumps(payload_dict, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(raw) <= UDP_SAFE_PAYLOAD_BYTES:
            return raw

        # Trim ready_images progressively so the UDP packet stays unfragmented;
        # peers fetch the complete image list over HTTP on discovery.
        for limit in (8, 4, 2, 0):
            payload_dict["ready_images"] = wrapped_only[:limit]
            raw = json.dumps(payload_dict, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if len(raw) <= UDP_SAFE_PAYLOAD_BYTES:
                return raw
        return raw

    def _sync_peer_http_async(self, ip: str, http_port: int, node_id: str) -> None:
        now = time.time()
        with self._lock:
            if now - self._last_http_sync.get(node_id, 0.0) < HTTP_SYNC_COOLDOWN_SEC:
                return
            self._last_http_sync[node_id] = now

        def _worker():
            cfg = self._config_mgr.get()
            headers = {"X-LabGPU-Token": cfg.shared_token} if cfg.shared_token else {}
            url = f"http://{ip}:{http_port}/api/node/status"
            try:
                with httpx.Client(timeout=2.5, trust_env=False) as client:
                    resp = client.get(url, headers=headers)
                    if resp.status_code == 200:
                        full_peer = NodeStatus(**resp.json())
                        if full_peer.node_id == cfg.client_id:
                            return
                        full_peer.ip = ip
                        full_peer.is_self = False
                        full_peer.online = True
                        full_peer.last_seen = time.time()
                        full_peer.discovery_source = "udp"
                        with self._lock:
                            self._peers[full_peer.node_id] = full_peer
            except Exception as exc:
                logger.debug("Async peer HTTP sync failed (%s:%d): %s", ip, http_port, exc)

        threading.Thread(target=_worker, name=f"peer-sync-{node_id[:8]}", daemon=True).start()

    def _broadcast_loop(self) -> None:
        while not self._stop_event.is_set():
            self._broadcast_wakeup.clear()
            try:
                cfg = self._config_mgr.get()
                active_ip, ip_changed = resolve_active_bind_ip(cfg.bind_ip)
                if ip_changed and active_ip != "127.0.0.1":
                    logger.info("Active NIC IP changed from %s to %s; updating bind_ip.", cfg.bind_ip, active_ip)
                    cfg = self._config_mgr.update({"bind_ip": active_ip})

                status = self._get_self_status()
                if active_ip and active_ip != "127.0.0.1":
                    status.ip = active_ip
                raw = self._build_compact_udp_payload(status)
                targets = get_subnet_broadcast_addresses(active_ip)

                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                    if active_ip and active_ip != "127.0.0.1":
                        try:
                            sock.bind((active_ip, 0))
                        except OSError as exc:
                            self._warn_throttled(
                                "bind-fail",
                                "Failed to bind UDP broadcast socket to %s: %s",
                                active_ip,
                                exc,
                            )
                    for bcast_addr in targets:
                        try:
                            sock.sendto(raw, (bcast_addr, cfg.udp_port))
                        except OSError as exc:
                            self._warn_throttled(
                                f"send-{bcast_addr}",
                                "UDP broadcast send to %s:%d failed (from %s): %s",
                                bcast_addr,
                                cfg.udp_port,
                                active_ip,
                                exc,
                            )
            except Exception as exc:
                self._warn_throttled("bcast-loop", "UDP broadcast loop error: %s", exc)
            self._broadcast_wakeup.wait(BROADCAST_INTERVAL_SEC)

    def _listen_loop(self) -> None:
        cfg = self._config_mgr.get()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("", cfg.udp_port))
            sock.settimeout(1.5)
        except OSError as exc:
            logger.warning("Could not bind UDP discovery port %d: %s", cfg.udp_port, exc)
            sock.close()
            return

        while not self._stop_event.is_set():
            try:
                data, addr = sock.recvfrom(65535)
                payload = json.loads(data.decode("utf-8"))
                peer = NodeStatus(**payload)
                self_cfg = self._config_mgr.get()
                if peer.node_id == self_cfg.client_id:
                    continue
                src_ip = addr[0] if addr else ""
                if src_ip and not src_ip.startswith("127."):
                    # Prefer the actual reachable LAN packet source IP over self-reported IP
                    peer.ip = src_ip
                elif not peer.ip or peer.ip == "127.0.0.1":
                    peer.ip = src_ip
                peer.is_self = False
                peer.online = True
                peer.last_seen = time.time()
                peer.discovery_source = "udp"
                need_http_sync = False
                with self._lock:
                    prev = self._peers.get(peer.node_id)
                    if prev is None:
                        need_http_sync = True
                    elif not peer.ready_images and prev.ready_images:
                        # Keep cached full image list when beacon was compacted
                        peer.ready_images = prev.ready_images
                        need_http_sync = True
                    self._peers[peer.node_id] = peer
                if need_http_sync and peer.ip and not peer.ip.startswith("127."):
                    self._sync_peer_http_async(peer.ip, peer.http_port, peer.node_id)
            except socket.timeout:
                continue
            except Exception as exc:
                logger.debug("UDP receive parse error: %s", exc)
        sock.close()

    def poll_static_peers_once(self) -> None:
        cfg = self._config_mgr.get()
        if not cfg.static_peers:
            return
        headers = {}
        if cfg.shared_token:
            headers["X-LabGPU-Token"] = cfg.shared_token

        with httpx.Client(timeout=2.5, trust_env=False) as client:
            for entry in cfg.static_peers:
                entry = entry.strip()
                if not entry:
                    continue
                if ":" in entry:
                    target_host, _port = entry.rsplit(":", 1)
                    target = entry
                else:
                    target_host = entry
                    target = f"{entry}:{cfg.http_port}"
                url = f"http://{target}/api/node/status"
                try:
                    resp = client.get(url, headers=headers)
                    if resp.status_code == 200:
                        peer = NodeStatus(**resp.json())
                        if peer.node_id == cfg.client_id:
                            continue
                        if target_host and target_host not in ("127.0.0.1", "localhost"):
                            # Preserve the reachable static target IP even if peer misconfigured bind_ip
                            peer.ip = target_host
                        peer.is_self = False
                        peer.online = True
                        peer.last_seen = time.time()
                        peer.discovery_source = "static"
                        with self._lock:
                            self._peers[peer.node_id] = peer
                except Exception as exc:
                    logger.debug("Static peer poll failed (%s): %s", target, exc)

    def _static_peers_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.poll_static_peers_once()
            except Exception:
                pass
            self._stop_event.wait(BROADCAST_INTERVAL_SEC)

    def get_peers(self) -> List[NodeStatus]:
        now = time.time()
        result: List[NodeStatus] = []
        with self._lock:
            for peer in self._peers.values():
                copy = peer.model_copy(deep=True)
                if copy.discovery_source == "mock":
                    # Preserve simulated online/offline state in mock mode
                    result.append(copy)
                    continue
                if now - copy.last_seen > OFFLINE_TIMEOUT_SEC:
                    copy.online = False
                    for g in copy.gpus:
                        g.status = "OFFLINE"
                result.append(copy)
        result.sort(key=lambda n: (not n.online, n.node_name.lower()))
        return result

    def upsert_peer_snapshot(self, peer: NodeStatus) -> None:
        with self._lock:
            peer.last_seen = time.time()
            peer.is_self = False
            self._peers[peer.node_id] = peer

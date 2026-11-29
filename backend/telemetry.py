import logging
import random
import threading
import time
from typing import Callable, Dict, List, Optional

from .config import ConfigManager
from .models import GpuTelemetry, LeaseInfo

logger = logging.getLogger("labgpu.telemetry")

try:
    import pynvml  # provided by nvidia-ml-py
    _HAS_NVML = True
except Exception:
    pynvml = None
    _HAS_NVML = False


class TelemetryManager:
    """Polls physical GPUs via nvidia-ml-py every 3s and maintains the 4-state per-GPU state machine."""

    def __init__(
        self,
        config_mgr: ConfigManager,
        get_active_leases: Callable[[], Dict[int, LeaseInfo]],
        mock_mode: bool = False,
    ):
        self._config_mgr = config_mgr
        self._get_active_leases = get_active_leases
        self._mock_mode = mock_mode
        self._lock = threading.RLock()
        self._gpus: List[GpuTelemetry] = []
        self._nvml_ready = False
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        if not self._mock_mode and _HAS_NVML:
            try:
                pynvml.nvmlInit()
                self._nvml_ready = True
                logger.info("NVML initialized successfully.")
            except Exception as exc:
                logger.warning("NVML init failed (%s); falling back to empty GPU list.", exc)

        self.poll_once()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="telemetry-poller", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._nvml_ready and _HAS_NVML:
            try:
                pynvml.nvmlShutdown()
            except Exception:
                pass
            self._nvml_ready = False

    def _loop(self) -> None:
        while not self._stop_event.wait(3.0):
            try:
                self.poll_once()
            except Exception as exc:
                logger.debug("Telemetry poll error: %s", exc)

    def poll_once(self) -> List[GpuTelemetry]:
        cfg = self._config_mgr.get()
        leases = self._get_active_leases()
        collected: List[GpuTelemetry] = []

        if self._mock_mode:
            collected = self._poll_mock(leases)
        elif self._nvml_ready and _HAS_NVML:
            collected = self._poll_nvml(leases)

        # Apply strict 4-state machine per GPU
        for gpu in collected:
            lease = leases.get(gpu.index)
            gpu.lease = lease
            if lease is not None:
                gpu.status = "ALLOCATED"
            elif not cfg.sharing_enabled:
                gpu.status = "PAUSED"
            elif gpu.used_vram_mb >= cfg.host_busy_vram_mb:
                gpu.status = "HOST_BUSY"
            else:
                gpu.status = "IDLE"

        with self._lock:
            self._gpus = collected
            return [g.model_copy(deep=True) for g in self._gpus]

    def _poll_nvml(self, leases: Dict[int, LeaseInfo]) -> List[GpuTelemetry]:
        result: List[GpuTelemetry] = []
        count = pynvml.nvmlDeviceGetCount()
        for idx in range(count):
            handle = pynvml.nvmlDeviceGetHandleByIndex(idx)
            raw_name = pynvml.nvmlDeviceGetName(handle)
            model = raw_name.decode("utf-8") if isinstance(raw_name, bytes) else str(raw_name)
            model = model.replace("NVIDIA GeForce ", "").replace("NVIDIA ", "")

            mem = pynvml.nvmlDeviceGetMemoryInfo(handle)
            total_mb = int(mem.total // (1024 * 1024))
            used_mb = int(mem.used // (1024 * 1024))

            try:
                util = int(pynvml.nvmlDeviceGetUtilizationRates(handle).gpu)
            except Exception:
                util = 0

            try:
                temp = int(pynvml.nvmlDeviceGetTemperature(handle, pynvml.NVML_TEMPERATURE_GPU))
            except Exception:
                temp = 0

            result.append(
                GpuTelemetry(
                    index=idx,
                    model=model,
                    total_vram_mb=total_mb,
                    used_vram_mb=used_mb,
                    utilization=util,
                    temperature=temp,
                )
            )
        return result

    def _poll_mock(self, leases: Dict[int, LeaseInfo]) -> List[GpuTelemetry]:
        # Provide a realistic local GPU in mock mode
        lease0 = leases.get(0)
        if lease0:
            used_mb = 4200 + random.randint(-120, 180)
            util = 86 + random.randint(-4, 6)
            temp = 66 + random.randint(-2, 3)
        else:
            used_mb = 640 + random.randint(-40, 40)
            util = random.randint(1, 5)
            temp = 37 + random.randint(-1, 2)
        return [
            GpuTelemetry(
                index=0,
                model="RTX 4060 Laptop GPU",
                total_vram_mb=8188,
                used_vram_mb=used_mb,
                utilization=util,
                temperature=temp,
            )
        ]

    def get_gpus(self) -> List[GpuTelemetry]:
        with self._lock:
            return [g.model_copy(deep=True) for g in self._gpus]

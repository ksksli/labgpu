from typing import Dict, List, Literal, Optional
from pydantic import BaseModel, Field


GpuStatus = Literal["IDLE", "ALLOCATED", "HOST_BUSY", "PAUSED", "OFFLINE"]


class NetworkInterfaceInfo(BaseModel):
    name: str
    ip: str
    is_default: bool = False
    is_virtual: bool = False


class AppConfig(BaseModel):
    node_name: str = ""
    borrower_name: str = ""
    client_id: str = ""
    bind_ip: str = ""
    http_port: int = 8765
    udp_port: int = 8766
    static_peers: List[str] = Field(default_factory=list)
    shared_token: str = ""
    sharing_enabled: bool = True
    max_cpu_cores: int = 4
    max_memory_gb: int = 8
    shm_size_gb: int = 4
    host_busy_vram_mb: int = 2048
    temp_workspace_dir: str = r"D:\LabGPU_Temp"
    docker_vhdx_path: str = ""
    use_china_apt_mirror: bool = True
    ssh_port_start: int = 20000
    ssh_port_end: int = 20050


class LeaseInfo(BaseModel):
    task_id: str
    gpu_index: int
    borrower: str
    client_id: str
    container_id: str
    image: str
    ssh_port: int
    alias: str = ""
    password: Optional[str] = None
    temp_dir: str = ""
    started_at: float


class GpuTelemetry(BaseModel):
    index: int
    model: str
    total_vram_mb: int
    used_vram_mb: int
    utilization: int
    temperature: int
    status: GpuStatus = "IDLE"
    lease: Optional[LeaseInfo] = None


class ReadyImageInfo(BaseModel):
    name: str
    size_mb: float
    is_wrapped: bool = True


class NodeStatus(BaseModel):
    node_id: str
    node_name: str
    ip: str
    http_port: int
    online: bool = True
    is_self: bool = False
    sharing_enabled: bool = True
    docker_available: bool = True
    max_cpu_cores: int = 4
    max_memory_gb: int = 8
    shm_size_gb: int = 4
    gpus: List[GpuTelemetry] = Field(default_factory=list)
    ready_images: List[ReadyImageInfo] = Field(default_factory=list)
    last_seen: float = 0.0
    discovery_source: str = "udp"


class LeaseRequest(BaseModel):
    gpu_index: int
    image: str
    pull_if_missing: bool = False
    borrower: str
    client_id: str
    public_key: str


class LeaseResponse(BaseModel):
    status: Literal["running", "building"]
    task_id: str
    lease: Optional[LeaseInfo] = None


class BuildTaskState(BaseModel):
    task_id: str
    gpu_index: int
    image: str
    stage: Literal["pulling", "building_ssh", "starting", "done", "failed", "cancelled"]
    progress: int = 0
    logs: List[str] = Field(default_factory=list)
    error: Optional[str] = None
    lease: Optional[LeaseInfo] = None


class ReleaseRequest(BaseModel):
    gpu_index: int
    client_id: Optional[str] = None
    force: bool = False


class StorageStats(BaseModel):
    vhdx_path: str
    vhdx_exists: bool
    vhdx_size_gb: float
    images_gb: float
    reclaimable_cache_gb: float
    temp_dir_path: str
    temp_dir_gb: float
    vhdx_void_gb: float
    disk_drive: str
    disk_free_gb: float
    can_compact_vhdx: bool
    active_containers_count: int

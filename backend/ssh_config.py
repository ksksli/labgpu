import hashlib
import re
import sys
import threading
from pathlib import Path
from typing import Optional

from .config import SSH_PRIVATE_KEY_PATH

SSH_CONFIG_PATH = Path.home() / ".ssh" / "config"
_lock = threading.RLock()


def sanitize_alias(node_name: str, gpu_index: int, host_ip: str = "") -> str:
    """Create a clean, unique, SSH-safe Host alias like lab-4090-134-gpu0 or lab-ip-134-gpu0."""
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", node_name.strip().lower()).strip("-")
    ip_suffix = host_ip.split(".")[-1] if (host_ip and "." in host_ip) else ""
    if not slug:
        if ip_suffix:
            slug = f"ip-{ip_suffix}"
        else:
            slug = f"n-{hashlib.md5(node_name.encode('utf-8')).hexdigest()[:4]}"
    elif ip_suffix and not slug.endswith(f"-{ip_suffix}"):
        slug = f"{slug}-{ip_suffix}"
    return f"lab-{slug}-gpu{gpu_index}"


def _markers(alias: str):
    return f"# >>> LabGPU: {alias} >>>", f"# <<< LabGPU: {alias} <<<"


def build_config_block(alias: str, host_ip: str, port: int, identity_file: Optional[str] = None) -> str:
    start, end = _markers(alias)
    key_path = (identity_file or str(SSH_PRIVATE_KEY_PATH)).replace("\\", "/")
    null_device = "NUL" if sys.platform == "win32" else "/dev/null"
    return "\n".join(
        [
            start,
            f"Host {alias}",
            f"    HostName {host_ip}",
            f"    Port {port}",
            "    User root",
            f"    IdentityFile \"{key_path}\"",
            "    IdentitiesOnly yes",
            "    StrictHostKeyChecking no",
            f"    UserKnownHostsFile {null_device}",
            "    ServerAliveInterval 30",
            end,
        ]
    )


def upsert_ssh_host(alias: str, host_ip: str, port: int, identity_file: Optional[str] = None) -> str:
    """Safely insert or replace a LabGPU-owned block in ~/.ssh/config without touching user entries."""
    block = build_config_block(alias, host_ip, port, identity_file)
    start, end = _markers(alias)

    with _lock:
        SSH_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        existing = SSH_CONFIG_PATH.read_text(encoding="utf-8") if SSH_CONFIG_PATH.exists() else ""

        pattern = re.compile(
            re.escape(start) + r".*?" + re.escape(end) + r"\n?",
            flags=re.DOTALL,
        )
        if pattern.search(existing):
            updated = pattern.sub(block + "\n", existing)
        else:
            sep = "\n\n" if existing and not existing.endswith("\n\n") else ("\n" if existing and not existing.endswith("\n") else "")
            updated = f"{existing}{sep}{block}\n"

        SSH_CONFIG_PATH.write_text(updated, encoding="utf-8")
    return block


def remove_ssh_host(alias: str) -> bool:
    """Remove only the LabGPU-managed block for `alias` from ~/.ssh/config."""
    start, end = _markers(alias)
    with _lock:
        if not SSH_CONFIG_PATH.exists():
            return False
        existing = SSH_CONFIG_PATH.read_text(encoding="utf-8")
        pattern = re.compile(
            r"\n?" + re.escape(start) + r".*?" + re.escape(end) + r"\n?",
            flags=re.DOTALL,
        )
        updated, count = pattern.subn("\n", existing)
        if count > 0:
            cleaned = re.sub(r"\n{3,}", "\n\n", updated).strip()
            SSH_CONFIG_PATH.write_text((cleaned + "\n") if cleaned else "", encoding="utf-8")
            return True
        return False

import argparse
import ctypes
import logging
import os
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Optional

# Ensure pythonw.exe (no console window) never crashes on None stdout/stderr
if sys.stdout is None or sys.stderr is None:
    _log_dir = Path.home() / ".labgpu"
    _log_dir.mkdir(parents=True, exist_ok=True)
    _log_file = open(_log_dir / "labgpu.log", "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = _log_file
    if sys.stderr is None:
        sys.stderr = _log_file

import uvicorn

from backend.api import LabGpuAppContext, create_app
from backend.storage import ensure_windows_firewall_on_startup

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("labgpu.main")


def _get_ico_path() -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / "assets" / "labgpu.ico"


def _apply_windows_app_icon(window_title: str) -> None:
    """Apply LabGPU's custom .ico to the Windows titlebar and taskbar (replacing the Python icon)."""
    if sys.platform != "win32":
        return
    ico_path = _get_ico_path()
    if not ico_path.exists():
        return
    try:
        user32 = ctypes.windll.user32
        IMAGE_ICON = 1
        LR_LOADFROMFILE = 0x0010
        WM_SETICON = 0x0080

        hwnd = None
        for _ in range(20):
            hwnd = user32.FindWindowW(None, window_title)
            if hwnd:
                break
            time.sleep(0.05)
        if not hwnd:
            return

        hicon_small = user32.LoadImageW(0, str(ico_path), IMAGE_ICON, 16, 16, LR_LOADFROMFILE)
        hicon_big = user32.LoadImageW(0, str(ico_path), IMAGE_ICON, 32, 32, LR_LOADFROMFILE)
        if hicon_small:
            user32.SendMessageW(hwnd, WM_SETICON, 0, hicon_small)
        if hicon_big:
            user32.SendMessageW(hwnd, WM_SETICON, 1, hicon_big)
    except Exception as exc:
        logger.debug("Could not apply window icon: %s", exc)


def _make_tray_icon_image(color_hex: str):
    from PIL import Image, ImageDraw

    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    # Dark rounded tile + status center dot
    draw.rounded_rectangle([4, 4, 60, 60], radius=14, fill="#18181b")
    draw.ellipse([18, 18, 46, 46], fill=color_hex)
    return img


class DesktopShell:
    """Hosts the FastAPI server, pywebview desktop window, and pystray Windows system tray."""

    def __init__(self, ctx: LabGpuAppContext, port: int):
        self.ctx = ctx
        self.port = port
        self.url = f"http://127.0.0.1:{port}/"
        self.window = None
        self.tray_icon = None
        self._quitting = False

    def _tray_state(self):
        status = self.ctx.get_self_status()
        leases = [g.lease for g in status.gpus if g.status == "ALLOCATED" and g.lease]
        if leases:
            borrowers = ", ".join(sorted({l.borrower for l in leases}))
            return "#006fee", f"LabGPU · 被借用中 ({borrowers})"
        if not status.sharing_enabled:
            return "#a1a1aa", "LabGPU · 已暂停对外共享"
        if any(g.status == "HOST_BUSY" for g in status.gpus):
            return "#f5a524", "LabGPU · 机主自用中"
        return "#17c964", f"LabGPU · 空闲可借 ({status.node_name})"

    def show_window(self, *_args):
        if self.window is not None:
            try:
                self.window.show()
                self.window.restore()
            except Exception:
                pass
        else:
            webbrowser.open(self.url)

    def toggle_sharing(self, *_args):
        cfg = self.ctx.config_mgr.get()
        self.ctx.config_mgr.update({"sharing_enabled": not cfg.sharing_enabled})
        self.ctx.telemetry_mgr.poll_once()
        self._update_tray_appearance()

    def force_stop_local(self, *_args):
        self.ctx.docker_mgr.force_stop_all()
        self.ctx.telemetry_mgr.poll_once()
        self._update_tray_appearance()

    def quit_app(self, *_args):
        self._quitting = True
        if self.tray_icon is not None:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
        if self.window is not None:
            try:
                self.window.destroy()
            except Exception:
                pass
        self.ctx.stop()
        os._exit(0)

    def _update_tray_appearance(self):
        if self.tray_icon is None:
            return
        try:
            color, title = self._tray_state()
            self.tray_icon.icon = _make_tray_icon_image(color)
            self.tray_icon.title = title
        except Exception:
            pass

    def _start_tray(self):
        try:
            import pystray
            from pystray import MenuItem as Item
        except Exception as exc:
            logger.warning("pystray unavailable (%s); running without system tray.", exc)
            return

        color, title = self._tray_state()
        menu = pystray.Menu(
            Item("打开控制面板", self.show_window, default=True),
            Item(
                lambda _item: "暂停对外共享" if self.ctx.config_mgr.get().sharing_enabled else "开启对外共享",
                self.toggle_sharing,
            ),
            Item("强制停止本机受管容器", self.force_stop_local),
            pystray.Menu.SEPARATOR,
            Item("退出 LabGPU", self.quit_app),
        )
        self.tray_icon = pystray.Icon("LabGPU", _make_tray_icon_image(color), title, menu)

        def _tray_refresh_loop():
            while not self._quitting:
                time.sleep(4.0)
                self._update_tray_appearance()

        threading.Thread(target=_tray_refresh_loop, name="tray-updater", daemon=True).start()
        threading.Thread(target=self.tray_icon.run, name="tray-thread", daemon=True).start()

    def run_desktop(self):
        self._start_tray()
        try:
            import webview
        except Exception as exc:
            logger.warning("pywebview unavailable (%s); opening in browser instead.", exc)
            webbrowser.open(self.url)
            while not self._quitting:
                time.sleep(1.0)
            return

        self.window = webview.create_window(
            title="LabGPU",
            url=self.url,
            width=1060,
            height=760,
            min_size=(820, 580),
            background_color="#fafafa",
        )

        def on_closing():
            if self._quitting:
                return True
            if self.tray_icon is not None:
                self.window.hide()
                return False
            return True

        def on_shown():
            threading.Thread(target=_apply_windows_app_icon, args=("LabGPU",), daemon=True).start()

        self.window.events.shown += on_shown
        self.window.events.closing += on_closing
        webview.start(debug=False)


def _bring_existing_window_to_front(window_title: str) -> bool:
    """If another LabGPU desktop window already exists (even hidden in tray), restore and focus it."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.FindWindowW(None, window_title)
        if hwnd:
            SW_SHOW = 5
            SW_RESTORE = 9
            user32.ShowWindow(hwnd, SW_SHOW)
            user32.ShowWindow(hwnd, SW_RESTORE)
            user32.SetForegroundWindow(hwnd)
            return True
    except Exception:
        pass
    return False


def _acquire_single_instance_mutex(port: int):
    """Acquire a Windows named mutex to prevent duplicate desktop instances on the same port."""
    if sys.platform != "win32":
        return None
    try:
        kernel32 = ctypes.windll.kernel32
        ERROR_ALREADY_EXISTS = 183
        mutex = kernel32.CreateMutexW(None, False, f"Global\\LabGPU_SingleInstance_{port}")
        if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            if mutex:
                kernel32.CloseHandle(mutex)
            return False
        return mutex
    except Exception:
        return None


def main():
    if sys.platform == "win32":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("LabGPU.Desktop.App")
        except Exception:
            pass
    parser = argparse.ArgumentParser(description="LabGPU — 局域网 GPU 静态共享工具")
    parser.add_argument("--port", type=int, default=None, help="Override local HTTP port")
    parser.add_argument("--mock", action="store_true", help="Enable mock LAN peers & mock Docker for local testing")
    parser.add_argument("--browser", action="store_true", help="Run as HTTP server only (without pywebview window)")
    args = parser.parse_args()

    mock_mode = args.mock or os.environ.get("LABGPU_MOCK") == "1"
    ctx = LabGpuAppContext(mock_mode=mock_mode)
    cfg = ctx.config_mgr.get()
    port = args.port or cfg.http_port
    if args.port and args.port != cfg.http_port:
        ctx.config_mgr.update({"http_port": args.port})

    _instance_mutex = None
    if not args.browser:
        _instance_mutex = _acquire_single_instance_mutex(port)
        if _instance_mutex is False:
            _bring_existing_window_to_front("LabGPU")
            return

    ctx.start()
    if sys.platform == "win32" and not mock_mode:
        threading.Thread(
            target=ensure_windows_firewall_on_startup,
            args=(port, cfg.udp_port, cfg.ssh_port_start, cfg.ssh_port_end),
            name="firewall-auto-setup",
            daemon=True,
        ).start()
    fastapi_app = create_app(ctx)

    server_config = uvicorn.Config(
        fastapi_app,
        host="0.0.0.0",
        port=port,
        log_level="warning",
        log_config=None,
    )
    server = uvicorn.Server(server_config)

    if args.browser:
        logger.info("LabGPU running at http://127.0.0.1:%d (mock=%s)", port, mock_mode)
        server.run()
        return

    t = threading.Thread(target=server.run, name="fastapi-server", daemon=True)
    t.start()
    import socket
    deadline = time.time() + 5.0
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.1)

    shell = DesktopShell(ctx, port)
    shell.run_desktop()


if __name__ == "__main__":
    main()

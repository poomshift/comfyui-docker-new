import asyncio
import os
import signal
import sys
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import httpx

from services.config import (
    COMFY_LOG_FILE,
    COMFYUI_AUTH_PROXY,
    COMFYUI_DIR,
    COMFYUI_INTERNAL_PORT,
    COMFYUI_PORT,
)
from services.log_service import log_service
from services.system_service import get_setup_state
from services.ws_hub import ws_hub


class ComfyUIManager:
    """Supervises the ComfyUI process so Dashboard can cleanly start, stop, and restart it."""

    def __init__(self) -> None:
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._output_task: Optional[asyncio.Task] = None
        self._monitor_task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()

        self.state: str = "stopped"
        self.ready: bool = False
        self.pid: Optional[int] = None
        self.started_at: Optional[str] = None
        self.last_error: Optional[str] = None
        self.use_sage_attention: bool = (
            (os.getenv("USE_SAGE_ATTENTION", "false") or "").strip().lower() == "true"
        )
        self._stop_monitor = asyncio.Event()

    async def start_monitor(self) -> None:
        self._stop_monitor.clear()
        self._monitor_task = asyncio.create_task(self._monitor_loop())

    async def stop_monitor(self) -> None:
        self._stop_monitor.set()
        if self._monitor_task:
            self._monitor_task.cancel()
            try:
                await self._monitor_task
            except asyncio.CancelledError:
                pass
            self._monitor_task = None

    def get_status(self) -> Dict[str, Any]:
        setup_state = get_setup_state()
        effective_state = "installing" if setup_state == "installing" and self._proc is None else self.state
        return {
            "state": effective_state,
            "setupState": setup_state,
            "ready": self.ready,
            "pid": self.pid,
            "port": COMFYUI_PORT,
            "startedAt": self.started_at,
            "useSageAttention": self.use_sage_attention,
            "lastError": self.last_error,
            "comfyInstalled": (COMFYUI_DIR / "main.py").is_file(),
        }

    async def _broadcast_status(self) -> None:
        await ws_hub.broadcast("comfyui_status", self.get_status())

    async def _probe_http_ready(self) -> bool:
        try:
            async with httpx.AsyncClient(timeout=1.5) as client:
                resp = await client.get(f"http://127.0.0.1:{COMFYUI_INTERNAL_PORT}/system_stats")
                return resp.status_code == 200
        except Exception:
            return False

    async def _monitor_loop(self) -> None:
        last_snapshot: Optional[Dict[str, Any]] = None
        while not self._stop_monitor.is_set():
            try:
                proc = self._proc
                if proc is not None and proc.returncode is not None:
                    code = proc.returncode
                    self._proc = None
                    self.pid = None
                    self.ready = False
                    if self.state not in ("restarting", "stopped"):
                        self.state = "error" if code != 0 else "stopped"
                        if code != 0:
                            self.last_error = f"ComfyUI exited unexpectedly (exit code {code})"
                            log_service.append_log(self.last_error, prefix="Supervisor")

                http_ok = await self._probe_http_ready()
                self.ready = http_ok
                if http_ok and self.state in ("starting", "restarting", "stopped"):
                    self.state = "running"
                    self.last_error = None

                snapshot = self.get_status()
                if snapshot != last_snapshot:
                    last_snapshot = snapshot
                    await self._broadcast_status()
            except Exception as exc:
                print(f"ComfyUI monitor error: {exc}")

            await asyncio.sleep(2.0)

    def _build_env(self) -> Dict[str, str]:
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        # Dashboard runs with CUDA_VISIBLE_DEVICES="" so restore GPU visibility for ComfyUI
        gpu_devices = (os.getenv("COMFYUI_CUDA_VISIBLE_DEVICES") or "0").strip()
        if gpu_devices.lower() == "all":
            env.pop("CUDA_VISIBLE_DEVICES", None)
        else:
            env["CUDA_VISIBLE_DEVICES"] = gpu_devices
        return env

    async def _pump_output(self, proc: asyncio.subprocess.Process) -> None:
        if proc.stdout is None:
            return
        log_service.ensure_log_file()
        try:
            with open(COMFY_LOG_FILE, "a", encoding="utf-8", buffering=1) as log_fp:
                while True:
                    raw = await proc.stdout.readline()
                    if not raw:
                        break
                    line = raw.decode("utf-8", errors="replace")
                    log_fp.write(line)
                    log_fp.flush()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"Error pumping ComfyUI output: {exc}")

    async def _terminate_current_process(self) -> None:
        proc = self._proc
        if proc is None:
            return
        if proc.returncode is None:
            log_service.append_log(f"Stopping ComfyUI (PID {proc.pid})...", prefix="Supervisor")
            try:
                if os.name != "nt":
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                else:
                    proc.terminate()
            except ProcessLookupError:
                pass
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass

            try:
                await asyncio.wait_for(proc.wait(), timeout=10.0)
            except asyncio.TimeoutError:
                log_service.append_log("ComfyUI did not exit gracefully; forcing kill...", prefix="Supervisor")
                try:
                    if os.name != "nt":
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    else:
                        proc.kill()
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    pass

        if self._output_task:
            self._output_task.cancel()
            try:
                await self._output_task
            except asyncio.CancelledError:
                pass
            self._output_task = None

        self._proc = None
        self.pid = None
        self.ready = False

    async def start(self, use_sage_attention: Optional[bool] = None) -> Dict[str, Any]:
        async with self._lock:
            if use_sage_attention is not None:
                self.use_sage_attention = bool(use_sage_attention)

            if self._proc is not None and self._proc.returncode is None:
                return self.get_status()

            main_py = COMFYUI_DIR / "main.py"
            if not main_py.is_file():
                self.state = "error"
                self.last_error = f"ComfyUI main.py not found at {main_py}"
                log_service.append_log(self.last_error, prefix="Supervisor")
                await self._broadcast_status()
                return self.get_status()

            self.state = "starting"
            self.ready = False
            self.last_error = None
            await self._broadcast_status()

            listen_host = "127.0.0.1" if COMFYUI_AUTH_PROXY else "0.0.0.0"
            bind_port = COMFYUI_INTERNAL_PORT if COMFYUI_AUTH_PROXY else COMFYUI_PORT
            cmd = [
                sys.executable,
                "-u",
                str(main_py),
                "--listen",
                listen_host,
                "--port",
                str(bind_port),
            ]
            if self.use_sage_attention:
                cmd.append("--use-sage-attention")

            log_service.append_log("====================================================================", prefix="Supervisor")
            log_service.append_log(
                f"Starting ComfyUI on {listen_host}:{bind_port} (public :{COMFYUI_PORT}, auth_proxy={COMFYUI_AUTH_PROXY}, sage_attention={self.use_sage_attention})...",
                prefix="Supervisor",
            )

            kwargs: Dict[str, Any] = {
                "cwd": str(COMFYUI_DIR),
                "env": self._build_env(),
                "stdout": asyncio.subprocess.PIPE,
                "stderr": asyncio.subprocess.STDOUT,
            }
            if os.name != "nt":
                kwargs["start_new_session"] = True

            try:
                proc = await asyncio.create_subprocess_exec(*cmd, **kwargs)
            except Exception as exc:
                self.state = "error"
                self.last_error = f"Failed to start ComfyUI: {exc}"
                log_service.append_log(self.last_error, prefix="Supervisor")
                await self._broadcast_status()
                return self.get_status()

            self._proc = proc
            self.pid = proc.pid
            self.started_at = datetime.now(timezone.utc).isoformat()
            self._output_task = asyncio.create_task(self._pump_output(proc))
            log_service.append_log(f"ComfyUI process spawned (PID {proc.pid})", prefix="Supervisor")
            await self._broadcast_status()
            return self.get_status()

    async def stop(self) -> Dict[str, Any]:
        async with self._lock:
            self.state = "stopped"
            await self._terminate_current_process()
            log_service.append_log("ComfyUI stopped.", prefix="Supervisor")
            await self._broadcast_status()
            return self.get_status()

    async def restart(self, use_sage_attention: Optional[bool] = None) -> Dict[str, Any]:
        async with self._lock:
            if use_sage_attention is not None:
                self.use_sage_attention = bool(use_sage_attention)
            self.state = "restarting"
            self.ready = False
            await self._broadcast_status()
            log_service.append_log("Restarting ComfyUI...", prefix="Supervisor")
            await self._terminate_current_process()
            await asyncio.sleep(1.0)
        return await self.start(use_sage_attention=self.use_sage_attention)


comfyui_manager = ComfyUIManager()

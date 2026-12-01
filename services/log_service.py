import asyncio
import re
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Deque, Dict, List, Optional

from services.config import COMFY_LOG_FILE, LOGS_DIR
from services.ws_hub import ws_hub

_TS_RE = re.compile(r"^\[([\d\-:\s\.]+)\]\s*(.*)$")
_ERROR_RE = re.compile(r"\b(error|exception|traceback|failed|critical|fatal)\b", re.IGNORECASE)
_WARN_RE = re.compile(r"\b(warn|warning|caution|deprecated)\b", re.IGNORECASE)
_SUCCESS_RE = re.compile(r"(✓|completed|successfully|ready on port|to see the gui go to)", re.IGNORECASE)
_DOWNLOAD_RE = re.compile(r"(\[download\]|downloading|queued download|aria2|huggingface|civitai)", re.IGNORECASE)


def classify_log_line(raw_line: str) -> Dict[str, str]:
    line = raw_line.rstrip("\r\n")
    match = _TS_RE.match(line)
    if match:
        ts = match.group(1).strip()
        text = match.group(2)
    else:
        ts = datetime.now().strftime("%H:%M:%S")
        text = line

    level = "info"
    if _ERROR_RE.search(text):
        level = "error"
    elif _WARN_RE.search(text):
        level = "warning"
    elif _SUCCESS_RE.search(text):
        level = "success"
    elif _DOWNLOAD_RE.search(text):
        level = "download"

    return {"ts": ts, "level": level, "text": text}


class LogService:
    """Async log tailer with structured ring buffer and live WebSocket streaming."""

    def __init__(self, log_file: Path = COMFY_LOG_FILE, max_lines: int = 1500) -> None:
        self.log_file = log_file
        self._buffer: Deque[Dict[str, object]] = deque(maxlen=max_lines)
        self._next_id = 1
        self._task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()

    def ensure_log_file(self) -> None:
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.log_file.exists():
            self.log_file.touch()

    def append_log(self, message: str, prefix: str = "") -> None:
        """Write a timestamped line to the shared log file."""
        self.ensure_log_file()
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        tag = f"[{prefix}] " if prefix else ""
        try:
            with open(self.log_file, "a", encoding="utf-8") as f:
                f.write(f"[{ts}] {tag}{message}\n")
        except Exception as exc:
            print(f"Failed writing to log file: {exc}")

    def get_recent(self, limit: int = 500) -> List[Dict[str, object]]:
        if limit <= 0:
            return []
        items = list(self._buffer)
        return items[-limit:]

    def clear_buffer(self) -> None:
        self._buffer.clear()

    def _record_line(self, raw_line: str) -> Optional[Dict[str, object]]:
        stripped = raw_line.strip()
        if not stripped:
            return None
        parsed = classify_log_line(stripped)
        entry: Dict[str, object] = {
            "id": self._next_id,
            "ts": parsed["ts"],
            "level": parsed["level"],
            "text": parsed["text"],
        }
        self._next_id += 1
        self._buffer.append(entry)
        return entry

    async def start(self) -> None:
        self.ensure_log_file()
        self._stop_event.clear()
        self._task = asyncio.create_task(self._tail_loop())

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _tail_loop(self) -> None:
        position = 0
        # Initial load of existing file (keep last 800 lines in memory on boot)
        try:
            with open(self.log_file, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
                position = f.tell()
                for line in lines[-800:]:
                    self._record_line(line)
        except Exception as exc:
            print(f"Initial log load error: {exc}")

        while not self._stop_event.is_set():
            try:
                if not self.log_file.exists():
                    self.ensure_log_file()
                    position = 0
                file_size = self.log_file.stat().st_size
                if file_size < position:
                    position = 0
                if file_size > position:
                    with open(self.log_file, "r", encoding="utf-8", errors="replace") as f:
                        f.seek(position)
                        new_lines = f.readlines()
                        position = f.tell()
                    for line in new_lines:
                        entry = self._record_line(line)
                        if entry:
                            await ws_hub.broadcast("log_line", entry)
            except Exception as exc:
                print(f"Log tail loop error: {exc}")
                await asyncio.sleep(1.0)
                continue

            await asyncio.sleep(0.15)


log_service = LogService()

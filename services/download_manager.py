import asyncio
import os
import re
import shutil
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from services.config import (
    MODELS_DIR,
    WORKSPACE_DIR,
    find_installed_model,
    normalize_model_directory,
    resolve_safe_model_path,
    suggest_model_directory,
)
from services.log_service import log_service
from services.ws_hub import ws_hub
from utils.hfAuth import get_hf_token, hf_auth_args, is_huggingface_url, redact_token
from utils.hfDownload import (
    download_via_hf,
    hf_client_enabled,
    normalize_hf_file_url,
    parse_hf_url,
)

# Regex to parse aria2c progress summaries like:
# [#2089b0 128MiB/2.0GiB(6%) CN:8 DL:45.2MiB ETA:42s]
_ARIA2_PROGRESS_RE = re.compile(
    r"(?P<done>[\d\.]+)(?P<done_unit>[KMGT]?i?B)/(?P<total>[\d\.]+)(?P<total_unit>[KMGT]?i?B)\((?P<pct>\d+)%\)"
    r"(?:.*?DL:(?P<speed>[\d\.]+)(?P<speed_unit>[KMGT]?i?B))?"
    r"(?:.*?ETA:(?P<eta>[0-9hms]+))?"
)

_UNIT_MULT = {
    "B": 1,
    "KB": 1000,
    "MB": 1000**2,
    "GB": 1000**3,
    "TB": 1000**4,
    "KIB": 1024,
    "MIB": 1024**2,
    "GIB": 1024**3,
    "TIB": 1024**4,
}

_CIVITAI_TYPE_TO_DIR = {
    "checkpoint": "checkpoints",
    "lora": "loras",
    "locon": "loras",
    "dora": "loras",
    "lycoris": "loras",
    "vae": "vae",
    "controlnet": "controlnet",
    "upscaler": "upscale_models",
    "textualinversion": "embeddings",
    "hypernetwork": "loras",
    "aestheticgradient": "embeddings",
    "poses": "controlnet",
    "motionmodule": "diffusion_models",
}

_HF_MODEL_EXTS = {
    ".safetensors",
    ".gguf",
    ".ckpt",
    ".pt",
    ".pth",
    ".bin",
    ".onnx",
    ".sft",
}


def _parse_size_to_bytes(val: str, unit: str) -> int:
    try:
        return int(float(val) * _UNIT_MULT.get(unit.upper(), 1))
    except Exception:
        return 0


def _parse_eta_to_seconds(eta_str: Optional[str]) -> Optional[int]:
    if not eta_str:
        return None
    total = 0
    for amount, unit in re.findall(r"(\d+)([hms])", eta_str):
        n = int(amount)
        if unit == "h":
            total += n * 3600
        elif unit == "m":
            total += n * 60
        elif unit == "s":
            total += n
    return total


def _get_civitai_key(explicit_key: Optional[str] = None) -> Optional[str]:
    if explicit_key and explicit_key.strip():
        return explicit_key.strip()
    env_key = (os.getenv("CIVITAI_API_KEY") or "").strip()
    return env_key or None


@dataclass
class DownloadJob:
    id: str
    url: str
    filename: str
    directory: str
    source: str  # "template" | "civitai" | "huggingface"
    workflow_name: Optional[str] = None
    api_key: Optional[str] = None
    force: bool = False
    status: str = "queued"  # queued | downloading | completed | failed | cancelled | skipped
    progress: float = 0.0
    downloaded_bytes: int = 0
    total_bytes: int = 0
    speed_bps: float = 0.0
    eta_seconds: Optional[int] = None
    engine: str = ""
    error: Optional[str] = None
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    completed_at: Optional[str] = None
    _task: Optional[asyncio.Task] = field(default=None, repr=False)
    _proc: Optional[asyncio.subprocess.Process] = field(default=None, repr=False)
    _cancel_flag: bool = field(default=False, repr=False)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "url": self.url,
            "filename": self.filename,
            "directory": self.directory,
            "source": self.source,
            "workflowName": self.workflow_name,
            "status": self.status,
            "progress": round(self.progress, 1),
            "downloadedBytes": self.downloaded_bytes,
            "totalBytes": self.total_bytes,
            "speedBps": round(self.speed_bps, 1),
            "etaSeconds": self.eta_seconds,
            "engine": self.engine,
            "error": self.error,
            "createdAt": self.created_at,
            "completedAt": self.completed_at,
        }


class DownloadManager:
    """Manages queued/concurrent model downloads with real-time progress, cancel, and retry."""

    def __init__(self, max_concurrent: int = 3) -> None:
        self._jobs: "OrderedDict[str, DownloadJob]" = OrderedDict()
        self._semaphore = asyncio.Semaphore(max_concurrent)

    def list_jobs(self) -> List[Dict[str, Any]]:
        return [job.to_dict() for job in reversed(self._jobs.values())]

    def _emit_job(self, job: DownloadJob) -> None:
        ws_hub.broadcast_threadsafe("download_update", job.to_dict())

    async def _emit_job_async(self, job: DownloadJob) -> None:
        await ws_hub.broadcast("download_update", job.to_dict())

    async def enqueue_items(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        created: List[Dict[str, Any]] = []

        for item in items:
            raw_url = (item.get("url") or "").strip()
            if not raw_url:
                continue

            source = (item.get("source") or "huggingface").strip().lower()
            if is_huggingface_url(raw_url):
                raw_url = normalize_hf_file_url(raw_url)

            directory = normalize_model_directory(item.get("directory") or item.get("model_type") or "loras")
            raw_filename = (item.get("filename") or "").strip()
            if not raw_filename:
                parsed_name = Path(unquote(urlparse(raw_url).path)).name
                raw_filename = parsed_name if "." in parsed_name else f"model_{uuid.uuid4().hex[:8]}.safetensors"
            filename = Path(raw_filename.replace("\\", "/")).name
            force = bool(item.get("force", False))
            api_key = (item.get("api_key") or "").strip() or None
            workflow_name = item.get("workflow_name") or item.get("workflowName")

            if source == "civitai" or "civitai.com" in raw_url.lower():
                if not _get_civitai_key(api_key):
                    raise ValueError("กรุณาใส่ Civitai API Key ก่อนดาวน์โหลด (หรือตั้งค่า CIVITAI_API_KEY ใน env)")

            # Avoid duplicate active download for the same destination
            existing_active = next(
                (
                    j
                    for j in self._jobs.values()
                    if j.directory == directory
                    and j.filename.lower() == filename.lower()
                    and j.status in ("queued", "downloading")
                ),
                None,
            )
            if existing_active:
                created.append(existing_active.to_dict())
                continue

            job = DownloadJob(
                id=uuid.uuid4().hex[:10],
                url=raw_url,
                filename=filename,
                directory=directory,
                source=source,
                workflow_name=workflow_name,
                api_key=api_key,
                force=force,
            )

            # Skip if already installed on disk (unless force)
            if not force and find_installed_model(directory, filename) is not None:
                job.status = "skipped"
                job.progress = 100.0
                job.completed_at = datetime.now(timezone.utc).isoformat()
                self._jobs[job.id] = job
                log_service.append_log(f"Skipped {filename} (already in models/{directory})", prefix="Download")
                await self._emit_job_async(job)
                created.append(job.to_dict())
                continue

            self._jobs[job.id] = job
            log_service.append_log(f"Queued {filename} -> models/{directory} ({source})", prefix="Download")
            await self._emit_job_async(job)
            job._task = asyncio.create_task(self._run_job(job))
            created.append(job.to_dict())

        return created

    async def cancel_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        job = self._jobs.get(job_id)
        if not job:
            return None
        if job.status in ("completed", "failed", "cancelled", "skipped"):
            return job.to_dict()

        job._cancel_flag = True
        job.status = "cancelled"
        job.error = "Cancelled by user"
        job.completed_at = datetime.now(timezone.utc).isoformat()

        if job._proc and job._proc.returncode is None:
            try:
                job._proc.terminate()
            except Exception:
                pass
        if job._task and not job._task.done():
            job._task.cancel()

        log_service.append_log(f"Cancelled download: {job.filename}", prefix="Download")
        await self._emit_job_async(job)
        return job.to_dict()

    async def retry_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        old = self._jobs.get(job_id)
        if not old:
            return None
        results = await self.enqueue_items(
            [
                {
                    "url": old.url,
                    "filename": old.filename,
                    "directory": old.directory,
                    "source": old.source,
                    "workflow_name": old.workflow_name,
                    "api_key": old.api_key,
                    "force": True,
                }
            ]
        )
        return results[0] if results else None

    def clear_finished(self) -> int:
        to_remove = [
            jid
            for jid, job in self._jobs.items()
            if job.status in ("completed", "failed", "cancelled", "skipped")
        ]
        for jid in to_remove:
            self._jobs.pop(jid, None)
        return len(to_remove)

    async def _run_job(self, job: DownloadJob) -> None:
        try:
            async with self._semaphore:
                if job._cancel_flag:
                    return

                target_path = resolve_safe_model_path(job.directory, job.filename)
                target_path.parent.mkdir(parents=True, exist_ok=True)

                job.status = "downloading"
                job.error = None
                await self._emit_job_async(job)
                log_service.append_log(
                    f"Downloading {job.filename} -> models/{job.directory}", prefix="Download"
                )

                success = False

                # 1. Hugging Face client with Xet dedup when applicable
                if hf_client_enabled() and parse_hf_url(job.url):
                    job.engine = "hf-xet"
                    await self._emit_job_async(job)
                    success = await self._download_with_hf_xet(job, target_path)
                    if not success and not job._cancel_flag:
                        log_service.append_log(
                            f"HF Xet failed for {job.filename}, falling back to HTTP downloader...",
                            prefix="Download",
                        )

                # 2. aria2c if available on system
                if not success and not job._cancel_flag and shutil.which("aria2c"):
                    job.engine = "aria2c"
                    job.error = None
                    await self._emit_job_async(job)
                    success = await self._download_with_aria2c(job, target_path)

                # 3. Built-in httpx streaming fallback (always available)
                if not success and not job._cancel_flag:
                    job.engine = "http"
                    job.error = None
                    await self._emit_job_async(job)
                    success = await self._download_with_httpx(job, target_path)

                if job._cancel_flag:
                    self._cleanup_partials(target_path)
                    return

                if success:
                    job.status = "completed"
                    job.error = None
                    job.progress = 100.0
                    job.eta_seconds = 0
                    job.speed_bps = 0.0
                    if target_path.is_file():
                        size = target_path.stat().st_size
                        job.downloaded_bytes = size
                        job.total_bytes = size
                    job.completed_at = datetime.now(timezone.utc).isoformat()
                    log_service.append_log(
                        f"✓ Completed {job.filename} ({job.directory}) via {job.engine}",
                        prefix="Download",
                    )
                    await self._emit_job_async(job)
                    await ws_hub.broadcast("models_changed", {"filename": job.filename, "directory": job.directory})
                else:
                    self._cleanup_partials(target_path)
                    job.status = "failed"
                    job.completed_at = datetime.now(timezone.utc).isoformat()
                    if not job.error:
                        job.error = "Download failed"
                    log_service.append_log(
                        f"✗ Failed {job.filename}: {job.error}", prefix="Download"
                    )
                    await self._emit_job_async(job)
        except asyncio.CancelledError:
            job.status = "cancelled"
            job.completed_at = datetime.now(timezone.utc).isoformat()
            await self._emit_job_async(job)
        except Exception as exc:
            job.status = "failed"
            job.error = redact_token(str(exc), job.api_key)
            job.completed_at = datetime.now(timezone.utc).isoformat()
            log_service.append_log(f"✗ Error downloading {job.filename}: {job.error}", prefix="Download")
            await self._emit_job_async(job)

    @staticmethod
    def _cleanup_partials(target_path: Path) -> None:
        for suffix in (".part", ".aria2"):
            p = target_path.with_name(target_path.name + suffix)
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass

    async def _download_with_hf_xet(self, job: DownloadJob, target_path: Path) -> bool:
        manager = self
        last_emit = [0.0]

        class JobTqdm:
            """Lightweight tqdm-compatible progress hook for huggingface_hub."""

            def __init__(self, *args, **kwargs):
                self.total = int(kwargs.get("total") or 0)
                self.n = int(kwargs.get("initial") or 0)
                self._start = time.monotonic()
                if self.total > 0:
                    job.total_bytes = self.total

            def update(self, n=1):
                if job._cancel_flag:
                    raise RuntimeError("Download cancelled")
                self.n += int(n)
                now = time.monotonic()
                elapsed = max(now - self._start, 0.001)
                job.downloaded_bytes = self.n
                if self.total > 0:
                    job.total_bytes = self.total
                    job.progress = min(99.9, (self.n / self.total) * 100.0)
                job.speed_bps = self.n / elapsed
                if self.total > self.n and job.speed_bps > 0:
                    job.eta_seconds = int((self.total - self.n) / job.speed_bps)
                if now - last_emit[0] >= 0.4:
                    last_emit[0] = now
                    manager._emit_job(job)

            def set_description(self, *args, **kwargs):
                pass

            def set_postfix(self, *args, **kwargs):
                pass

            def close(self):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        staging_root = str(WORKSPACE_DIR / ".hf_staging")
        staging_dir = Path(staging_root) / re.sub(r"[^\w.-]", "_", target_path.name)
        tqdm_active = [False]

        # Best-effort HEAD to learn total_bytes upfront (helps progress on huggingface_hub 0.x)
        try:
            tok = get_hf_token(job.api_key)
            head_headers = {"User-Agent": "ComfyUI-Dashboard/2.0"}
            if tok:
                head_headers["Authorization"] = f"Bearer {tok}"
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
                head = await client.head(job.url, headers=head_headers)
                if head.status_code < 400:
                    total = int(head.headers.get("content-length") or 0)
                    if total > 0:
                        job.total_bytes = total
                        await self._emit_job_async(job)
        except Exception:
            pass

        orig_update = JobTqdm.update

        def tracked_update(self, n=1):
            tqdm_active[0] = True
            return orig_update(self, n)

        JobTqdm.update = tracked_update

        stop_watch = asyncio.Event()

        async def _watch_staging_bytes() -> None:
            """Fallback progress watcher when huggingface_hub 0.x doesn't use tqdm_class."""
            start_t = time.monotonic()
            while not stop_watch.is_set() and not job._cancel_flag:
                await asyncio.sleep(0.6)
                if tqdm_active[0] or stop_watch.is_set():
                    continue
                if not staging_dir.exists():
                    continue
                try:
                    current_bytes = 0
                    for root, _, files in os.walk(staging_dir):
                        for fn in files:
                            try:
                                sz = os.path.getsize(os.path.join(root, fn))
                                if sz > current_bytes:
                                    current_bytes = sz
                            except OSError:
                                pass
                    if current_bytes > job.downloaded_bytes:
                        elapsed = max(time.monotonic() - start_t, 0.001)
                        job.downloaded_bytes = current_bytes
                        job.speed_bps = current_bytes / elapsed
                        if job.total_bytes > 0:
                            job.progress = min(99.5, (current_bytes / job.total_bytes) * 100.0)
                            if job.total_bytes > current_bytes and job.speed_bps > 0:
                                job.eta_seconds = int((job.total_bytes - current_bytes) / job.speed_bps)
                        await self._emit_job_async(job)
                except Exception:
                    pass

        watcher = asyncio.create_task(_watch_staging_bytes())
        try:
            await asyncio.to_thread(
                download_via_hf,
                job.url,
                str(target_path.parent),
                target_path.name,
                staging_root,
                job.api_key,
                JobTqdm,
            )
            return target_path.is_file() and target_path.stat().st_size > 0
        except Exception as exc:
            if not job._cancel_flag:
                job.error = redact_token(str(exc), job.api_key)
            return False
        finally:
            stop_watch.set()
            watcher.cancel()
            try:
                await watcher
            except asyncio.CancelledError:
                pass

    async def _download_with_aria2c(self, job: DownloadJob, target_path: Path) -> bool:
        headers: List[str] = []
        if is_huggingface_url(job.url):
            headers.extend(hf_auth_args(job.url, job.api_key))
        elif "civitai.com" in job.url.lower():
            ckey = _get_civitai_key(job.api_key)
            if ckey:
                headers.append(f"--header=Authorization: Bearer {ckey}")

        cmd = [
            "aria2c",
            *headers,
            "--console-log-level=notice",
            "--summary-interval=1",
            "--download-result=hide",
            "-c",
            "-x",
            "8",
            "-s",
            "8",
            "-k",
            "1M",
            "--file-allocation=none",
            "--max-connection-per-server=16",
            "--max-tries=5",
            "--retry-wait=5",
            "--connect-timeout=30",
            "--timeout=600",
            job.url,
            "-d",
            str(target_path.parent),
            "-o",
            target_path.name,
        ]

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            job._proc = proc
            last_emit = 0.0
            last_error_lines: List[str] = []

            assert proc.stdout is not None
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                m = _ARIA2_PROGRESS_RE.search(line)
                if m:
                    job.downloaded_bytes = _parse_size_to_bytes(m.group("done"), m.group("done_unit"))
                    job.total_bytes = _parse_size_to_bytes(m.group("total"), m.group("total_unit"))
                    job.progress = float(m.group("pct"))
                    if m.group("speed") and m.group("speed_unit"):
                        job.speed_bps = float(_parse_size_to_bytes(m.group("speed"), m.group("speed_unit")))
                    job.eta_seconds = _parse_eta_to_seconds(m.group("eta"))
                    now = time.monotonic()
                    if now - last_emit >= 0.4:
                        last_emit = now
                        await self._emit_job_async(job)
                elif "error" in line.lower() or "exception" in line.lower():
                    last_error_lines.append(redact_token(line, job.api_key))

            await proc.wait()
            job._proc = None
            if proc.returncode == 0 and target_path.is_file():
                return True
            if last_error_lines:
                job.error = last_error_lines[-1]
            else:
                job.error = f"aria2c exited with code {proc.returncode}"
            return False
        except Exception as exc:
            job._proc = None
            job.error = redact_token(str(exc), job.api_key)
            return False

    async def _download_with_httpx(self, job: DownloadJob, target_path: Path) -> bool:
        headers: Dict[str, str] = {"User-Agent": "ComfyUI-Dashboard/2.0"}
        if is_huggingface_url(job.url):
            tok = get_hf_token(job.api_key)
            if tok:
                headers["Authorization"] = f"Bearer {tok}"
        elif "civitai.com" in job.url.lower():
            ckey = _get_civitai_key(job.api_key)
            if ckey:
                headers["Authorization"] = f"Bearer {ckey}"

        part_path = target_path.with_name(target_path.name + ".part")
        start_time = time.monotonic()
        last_emit = 0.0

        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=600.0), follow_redirects=True) as client:
                async with client.stream("GET", job.url, headers=headers) as resp:
                    if resp.status_code >= 400:
                        job.error = f"HTTP {resp.status_code} while downloading {job.filename}"
                        return False

                    total = int(resp.headers.get("content-length") or 0)
                    job.total_bytes = total
                    downloaded = 0

                    with open(part_path, "wb") as fp:
                        async for chunk in resp.aiter_bytes(chunk_size=1024 * 512):
                            if job._cancel_flag:
                                return False
                            fp.write(chunk)
                            downloaded += len(chunk)
                            now = time.monotonic()
                            if now - last_emit >= 0.35:
                                last_emit = now
                                elapsed = max(now - start_time, 0.001)
                                job.downloaded_bytes = downloaded
                                job.speed_bps = downloaded / elapsed
                                if total > 0:
                                    job.progress = min(99.9, (downloaded / total) * 100.0)
                                    if job.speed_bps > 0:
                                        job.eta_seconds = int((total - downloaded) / job.speed_bps)
                                await self._emit_job_async(job)

            shutil.move(str(part_path), str(target_path))
            return True
        except Exception as exc:
            job.error = redact_token(str(exc), job.api_key)
            return False


async def inspect_civitai(input_value: str, api_key: Optional[str] = None) -> Dict[str, Any]:
    """Parse any Civitai URL or ID and fetch structured model/version/file metadata."""
    raw = (input_value or "").strip()
    if not raw:
        raise ValueError("Please enter a Civitai URL or model ID")

    key = _get_civitai_key(api_key)
    headers = {"User-Agent": "ComfyUI-Dashboard/2.0"}
    if key:
        headers["Authorization"] = f"Bearer {key}"

    model_id: Optional[str] = None
    version_id: Optional[str] = None

    if raw.isdigit():
        model_id = raw
    else:
        parsed = urlparse(raw)
        path = parsed.path or ""
        qs = parse_qs(parsed.query)
        if "modelVersionId" in qs and qs["modelVersionId"]:
            version_id = qs["modelVersionId"][0]

        m_download = re.search(r"/api/download/models/(\d+)", path)
        m_model = re.search(r"/models/(\d+)", path)
        if m_download:
            version_id = m_download.group(1)
        elif m_model:
            model_id = m_model.group(1)
        else:
            raise ValueError("Could not recognize Civitai model or version ID from URL")

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        # If only version_id is known (e.g. /api/download/models/12345), resolve parent model_id first
        if version_id and not model_id:
            v_resp = await client.get(f"https://civitai.com/api/v1/model-versions/{version_id}", headers=headers)
            if v_resp.status_code == 401:
                raise ValueError("Civitai requires an API key for this model.")
            v_resp.raise_for_status()
            v_data = v_resp.json()
            model_id = str(v_data.get("modelId") or "")

        if not model_id:
            raise ValueError("Could not locate Civitai model metadata")

        m_resp = await client.get(f"https://civitai.com/api/v1/models/{model_id}", headers=headers)
        if m_resp.status_code == 401:
            raise ValueError("Civitai requires an API key for this model.")
        if m_resp.status_code == 404:
            raise ValueError(f"Civitai model #{model_id} was not found.")
        m_resp.raise_for_status()
        data = m_resp.json()

    model_type = (data.get("type") or "LORA").strip()
    suggested_dir = _CIVITAI_TYPE_TO_DIR.get(model_type.lower(), "loras")
    creator = (data.get("creator") or {}).get("username") or "Unknown"

    versions_out: List[Dict[str, Any]] = []
    thumbnail_url: Optional[str] = None

    for ver in data.get("modelVersions") or []:
        ver_id = str(ver.get("id") or "")
        images = ver.get("images") or []
        ver_thumb = None
        for img in images:
            if not isinstance(img, dict):
                continue
            img_url = (img.get("url") or "").strip()
            img_type = (img.get("type") or "").lower()
            low_url = img_url.lower().split("?")[0]
            if img_url and img_type != "video" and not low_url.endswith((".mp4", ".webm", ".mov")):
                ver_thumb = img_url
                break
        if not thumbnail_url and ver_thumb:
            thumbnail_url = ver_thumb

        files_out: List[Dict[str, Any]] = []
        for f in ver.get("files") or []:
            f_name = (f.get("name") or "").strip()
            dl_url = (f.get("downloadUrl") or ver.get("downloadUrl") or "").strip()
            if not f_name or not dl_url:
                continue
            size_kb = float(f.get("sizeKB") or 0)
            meta = f.get("metadata") or {}
            files_out.append(
                {
                    "id": f.get("id"),
                    "name": f_name,
                    "sizeBytes": int(size_kb * 1024),
                    "format": meta.get("format") or Path(f_name).suffix.lstrip("."),
                    "fp": meta.get("fp"),
                    "primary": bool(f.get("primary")),
                    "downloadUrl": dl_url,
                    "installed": find_installed_model(suggested_dir, f_name) is not None,
                }
            )

        if files_out:
            versions_out.append(
                {
                    "id": ver_id,
                    "name": ver.get("name") or f"Version {ver_id}",
                    "baseModel": ver.get("baseModel") or "",
                    "createdAt": (ver.get("createdAt") or "")[:10],
                    "thumbnailUrl": ver_thumb,
                    "files": files_out,
                }
            )

    selected_version_id = version_id if any(v["id"] == version_id for v in versions_out) else (
        versions_out[0]["id"] if versions_out else None
    )

    return {
        "modelId": str(data.get("id") or model_id),
        "name": data.get("name") or f"Model #{model_id}",
        "creator": creator,
        "type": model_type,
        "suggestedDirectory": suggested_dir,
        "thumbnailUrl": thumbnail_url,
        "selectedVersionId": selected_version_id,
        "versions": versions_out,
    }


async def inspect_huggingface(input_value: str, token: Optional[str] = None) -> Dict[str, Any]:
    """Inspect a Hugging Face file URL (blob or resolve), repo URL, or 'org/repo' ID."""
    raw = (input_value or "").strip()
    if not raw:
        raise ValueError("Please enter a Hugging Face URL or repo ID (e.g. Comfy-Org/z_image_turbo)")

    tok = get_hf_token(token)
    headers = {"User-Agent": "ComfyUI-Dashboard/2.0"}
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    # Case 1: Direct file URL (/resolve/ or /blob/)
    file_info = parse_hf_url(raw)
    if file_info:
        resolve_url = normalize_hf_file_url(raw)
        filename = Path(file_info["path"]).name
        suggested_dir = suggest_model_directory(file_info["path"], default="checkpoints")
        size_bytes = 0

        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            try:
                head = await client.head(resolve_url, headers=headers)
                if head.status_code in (401, 403):
                    raise ValueError("This Hugging Face file is gated or private. Provide a valid HF Access Token.")
                size_bytes = int(head.headers.get("content-length") or 0)
            except ValueError:
                raise
            except Exception:
                pass

        return {
            "mode": "file",
            "repoId": file_info["repo_id"],
            "revision": file_info["revision"],
            "files": [
                {
                    "path": file_info["path"],
                    "name": filename,
                    "sizeBytes": size_bytes,
                    "url": resolve_url,
                    "suggestedDirectory": suggested_dir,
                    "installed": find_installed_model(suggested_dir, filename) is not None,
                }
            ],
        }

    # Case 2: Repo URL or shorthand "org/repo"
    repo_id = ""
    repo_type = "models"
    revision = "main"
    subpath = ""

    if raw.startswith(("http://", "https://")):
        parsed = urlparse(raw)
        if (parsed.hostname or "").lower() not in ("huggingface.co", "hf.co"):
            raise ValueError("URL must point to huggingface.co or hf.co")
        parts = [p for p in parsed.path.strip("/").split("/") if p]
        if parts and parts[0] in ("datasets", "spaces"):
            repo_type = parts.pop(0)
        if len(parts) < 2:
            raise ValueError("Could not parse Hugging Face repository ID from URL")
        repo_id = f"{parts[0]}/{parts[1]}"
        if len(parts) >= 4 and parts[2] == "tree":
            revision = parts[3]
            subpath = "/".join(parts[4:])
    else:
        cleaned = raw.strip("/")
        if cleaned.count("/") == 1:
            repo_id = cleaned
        else:
            raise ValueError("Enter a valid Hugging Face URL or 'owner/repo' identifier")

    api_url = f"https://huggingface.co/api/{repo_type}/{repo_id}/tree/{revision}"
    if subpath:
        api_url += f"/{subpath}"

    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        resp = await client.get(api_url, params={"recursive": "true"}, headers=headers)
        if resp.status_code in (401, 403):
            raise ValueError("Repository is gated or private. Provide a Hugging Face Access Token.")
        if resp.status_code == 404:
            raise ValueError(f"Repository '{repo_id}' (branch '{revision}') was not found.")
        resp.raise_for_status()
        tree = resp.json()

    url_prefix = "" if repo_type == "models" else f"{repo_type}/"
    files_out: List[Dict[str, Any]] = []

    for entry in tree:
        if not isinstance(entry, dict) or entry.get("type") != "file":
            continue
        rel_path = entry.get("path") or ""
        ext = Path(rel_path).suffix.lower()
        if ext not in _HF_MODEL_EXTS:
            continue
        size_bytes = int((entry.get("lfs") or {}).get("size") or entry.get("size") or 0)
        filename = Path(rel_path).name
        suggested_dir = suggest_model_directory(rel_path, default="checkpoints")
        resolve_url = f"https://huggingface.co/{url_prefix}{repo_id}/resolve/{revision}/{rel_path}"

        files_out.append(
            {
                "path": rel_path,
                "name": filename,
                "sizeBytes": size_bytes,
                "url": resolve_url,
                "suggestedDirectory": suggested_dir,
                "installed": find_installed_model(suggested_dir, filename) is not None,
            }
        )

    files_out.sort(key=lambda item: item["path"].lower())
    return {
        "mode": "repo",
        "repoId": repo_id,
        "revision": revision,
        "totalFiles": len(files_out),
        "files": files_out,
    }


download_manager = DownloadManager(max_concurrent=3)

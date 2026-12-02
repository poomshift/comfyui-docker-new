import os
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    import psutil
    # Prime non-blocking cpu_percent measurement
    psutil.cpu_percent(interval=None)
except ImportError:
    psutil = None

from services.config import (
    COMFYUI_DIR,
    CUSTOM_NODES_DIR,
    MODEL_DIRECTORIES,
    MODELS_DIR,
    OUTPUT_DIR,
    SETUP_STATE_FILE,
    WORKSPACE_DIR,
    resolve_safe_model_path,
)
from utils.hfAuth import get_hf_token

_MODEL_EXTENSIONS = {
    ".safetensors",
    ".ckpt",
    ".pt",
    ".pth",
    ".bin",
    ".gguf",
    ".onnx",
    ".sft",
    ".pkl",
}


def get_setup_state() -> str:
    if SETUP_STATE_FILE.exists():
        try:
            state = SETUP_STATE_FILE.read_text(encoding="utf-8").strip().lower()
            if state:
                return state
        except Exception:
            pass
    if (COMFYUI_DIR / "main.py").exists():
        return "ready"
    return "ready"


def get_gpu_stats() -> Optional[Dict[str, Any]]:
    """Query nvidia-smi if available; returns None on CPU-only/dev hosts."""
    if not shutil.which("nvidia-smi"):
        return None
    try:
        result = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.used,memory.total,utilization.gpu,temperature.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if result.returncode != 0 or not result.stdout.strip():
            return None
        first_line = result.stdout.strip().splitlines()[0]
        parts = [p.strip() for p in first_line.split(",")]
        if len(parts) < 5:
            return None
        mem_used = int(float(parts[1]))
        mem_total = int(float(parts[2]))
        return {
            "name": parts[0],
            "memoryUsedMb": mem_used,
            "memoryTotalMb": mem_total,
            "memoryPercent": round((mem_used / mem_total) * 100, 1) if mem_total else 0,
            "utilization": int(float(parts[3])) if parts[3].replace(".", "").isdigit() else 0,
            "temperature": int(float(parts[4])) if parts[4].replace(".", "").isdigit() else 0,
        }
    except Exception:
        return None


def _read_int_file(path: str) -> Optional[int]:
    try:
        raw = Path(path).read_text(encoding="utf-8").strip()
        if raw.isdigit():
            return int(raw)
    except Exception:
        pass
    return None


def get_cpu_stats() -> Dict[str, Any]:
    """Return realtime CPU utilization (%) and logical core count."""
    cores = os.cpu_count() or 1
    percent = 0.0
    if psutil is not None:
        try:
            percent = float(psutil.cpu_percent(interval=None))
            cores = psutil.cpu_count(logical=True) or cores
        except Exception:
            percent = 0.0
    else:
        try:
            load1, _, _ = os.getloadavg()
            percent = min(100.0, (load1 / max(cores, 1)) * 100.0)
        except Exception:
            percent = 0.0

    return {
        "percent": round(max(0.0, min(100.0, percent)), 1),
        "cores": cores,
    }


def get_ram_stats() -> Dict[str, Any]:
    """Return realtime RAM usage, honoring Docker/RunPod cgroup memory limits when set."""
    total_bytes = 0
    used_bytes = 0
    percent = 0.0

    if psutil is not None:
        try:
            vm = psutil.virtual_memory()
            total_bytes = int(vm.total)
            used_bytes = int(vm.used)
            percent = float(vm.percent)
        except Exception:
            pass

    # On Linux containers (RunPod), prefer cgroup v2/v1 limit if it caps below host RAM
    if os.name == "posix" and total_bytes > 0:
        cg2_max = _read_int_file("/sys/fs/cgroup/memory.max")
        cg2_cur = _read_int_file("/sys/fs/cgroup/memory.current")
        if cg2_max and cg2_cur is not None and 0 < cg2_max < total_bytes:
            total_bytes = cg2_max
            used_bytes = min(cg2_cur, total_bytes)
            percent = (used_bytes / total_bytes) * 100.0
        else:
            cg1_max = _read_int_file("/sys/fs/cgroup/memory/memory.limit_in_bytes")
            cg1_cur = _read_int_file("/sys/fs/cgroup/memory/memory.usage_in_bytes")
            if cg1_max and cg1_cur is not None and 0 < cg1_max < total_bytes:
                total_bytes = cg1_max
                used_bytes = min(cg1_cur, total_bytes)
                percent = (used_bytes / total_bytes) * 100.0

    return {
        "totalBytes": total_bytes,
        "usedBytes": used_bytes,
        "freeBytes": max(0, total_bytes - used_bytes),
        "percent": round(max(0.0, min(100.0, percent)), 1),
    }


def get_realtime_telemetry() -> Dict[str, Any]:
    """Collect CPU, RAM, GPU, and Disk usage snapshot."""
    return {
        "cpu": get_cpu_stats(),
        "ram": get_ram_stats(),
        "gpu": get_gpu_stats(),
        "disk": get_disk_stats(),
    }


def get_disk_stats() -> Dict[str, Any]:
    target = WORKSPACE_DIR if WORKSPACE_DIR.exists() else Path.cwd()
    try:
        usage = shutil.disk_usage(target)
        percent = round((usage.used / usage.total) * 100, 1) if usage.total else 0
        return {
            "path": str(target),
            "totalBytes": usage.total,
            "usedBytes": usage.used,
            "freeBytes": usage.free,
            "percent": percent,
        }
    except Exception:
        return {
            "path": str(target),
            "totalBytes": 0,
            "usedBytes": 0,
            "freeBytes": 0,
            "percent": 0,
        }


def scan_installed_models() -> Dict[str, Any]:
    """Scan /workspace/ComfyUI/models on disk and group real files by category."""
    categories: Dict[str, List[Dict[str, Any]]] = {}
    total_count = 0
    total_bytes = 0

    if MODELS_DIR.exists():
        for root, dirs, files in os.walk(MODELS_DIR):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            rel_dir = Path(root).relative_to(MODELS_DIR)
            if str(rel_dir) == ".":
                continue
            category = rel_dir.parts[0]
            for filename in files:
                if filename.startswith(".") or filename.endswith(".part") or filename.endswith(".aria2"):
                    continue
                file_path = Path(root) / filename
                ext = file_path.suffix.lower()
                if ext not in _MODEL_EXTENSIONS:
                    continue
                try:
                    stat = file_path.stat()
                except OSError:
                    continue
                rel_path = file_path.relative_to(MODELS_DIR).as_posix()
                entry = {
                    "name": filename,
                    "category": category,
                    "subpath": rel_dir.as_posix(),
                    "relativePath": rel_path,
                    "sizeBytes": stat.st_size,
                    "modifiedAt": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
                }
                categories.setdefault(category, []).append(entry)
                total_count += 1
                total_bytes += stat.st_size

    for cat in categories:
        categories[cat].sort(key=lambda item: item["name"].lower())

    sorted_categories = dict(sorted(categories.items()))
    return {
        "categories": sorted_categories,
        "totalCount": total_count,
        "totalBytes": total_bytes,
        "availableDirectories": MODEL_DIRECTORIES,
    }


def delete_installed_model(relative_path: str) -> Dict[str, Any]:
    """Safely delete a model file inside MODELS_DIR."""
    cleaned = relative_path.strip().replace("\\", "/").lstrip("/")
    if "/" not in cleaned:
        raise ValueError("Expected '<directory>/<filename>'")
    directory, filename = cleaned.rsplit("/", 1)
    target = resolve_safe_model_path(directory, filename)
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"Model file not found: {cleaned}")
    size = target.stat().st_size
    target.unlink()
    return {"deleted": cleaned, "freedBytes": size}


def _extract_git_remote(node_dir: Path) -> Optional[str]:
    cfg = node_dir / ".git" / "config"
    if not cfg.is_file():
        return None
    try:
        text = cfg.read_text(encoding="utf-8", errors="ignore")
        match = re.search(r"url\s*=\s*(https?://\S+)", text)
        if match:
            return match.group(1).removesuffix(".git")
    except Exception:
        pass
    return None


def scan_installed_custom_nodes() -> List[Dict[str, Any]]:
    """Scan installed custom nodes on disk, falling back to start.sh while installing."""
    nodes: List[Dict[str, Any]] = []

    if CUSTOM_NODES_DIR.exists():
        for entry in CUSTOM_NODES_DIR.iterdir():
            if not entry.is_dir():
                continue
            if entry.name.startswith(".") or entry.name == "__pycache__":
                continue
            nodes.append(
                {
                    "name": entry.name,
                    "path": str(entry),
                    "url": _extract_git_remote(entry),
                    "installed": True,
                }
            )

    if not nodes:
        # Fallback: parse start.sh so user can see pre-configured nodes during initial setup
        for candidate in (Path("/notebooks/start.sh"), Path("./start.sh")):
            if candidate.is_file():
                try:
                    content = candidate.read_text(encoding="utf-8", errors="ignore")
                    pattern = r"git clone --depth=1 (https://github\.com/[^/\s]+/([^\.\s]+)\.git)"
                    for repo_url, repo_name in re.findall(pattern, content):
                        nodes.append(
                            {
                                "name": repo_name,
                                "path": str(CUSTOM_NODES_DIR / repo_name),
                                "url": repo_url.removesuffix(".git"),
                                "installed": False,
                            }
                        )
                except Exception:
                    pass
                break

    nodes.sort(key=lambda item: item["name"].lower())
    return nodes


_IMAGE_OUTPUT_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".avif"}
_VIDEO_OUTPUT_EXTS = {".mp4", ".webm", ".mov", ".mkv"}
_AUDIO_OUTPUT_EXTS = {".mp3", ".wav", ".flac", ".ogg", ".m4a"}


def resolve_safe_output_path(relative_path: str) -> Path:
    """Return an absolute Path guaranteed to stay inside OUTPUT_DIR."""
    cleaned = (relative_path or "").strip().replace("\\", "/").lstrip("/")
    if not cleaned:
        raise ValueError("Invalid output path")
    base = OUTPUT_DIR.resolve()
    target = (OUTPUT_DIR / cleaned).resolve()
    if base == target or base not in target.parents:
        raise ValueError("Path escapes ComfyUI output directory")
    return target


def scan_outputs() -> Dict[str, Any]:
    """Scan /workspace/ComfyUI/output for generated images, videos, and audio files."""
    from urllib.parse import quote

    files_out: List[Dict[str, Any]] = []
    counts = {"all": 0, "image": 0, "video": 0, "audio": 0, "other": 0}
    total_bytes = 0

    if OUTPUT_DIR.exists():
        for root, dirs, files in os.walk(OUTPUT_DIR):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for filename in files:
                if filename.startswith(".") or filename.endswith(".part"):
                    continue
                file_path = Path(root) / filename
                try:
                    stat = file_path.stat()
                except OSError:
                    continue
                ext = file_path.suffix.lower()
                if ext in _VIDEO_OUTPUT_EXTS:
                    media_type = "video"
                elif ext in _IMAGE_OUTPUT_EXTS:
                    media_type = "image"
                elif ext in _AUDIO_OUTPUT_EXTS:
                    media_type = "audio"
                else:
                    media_type = "other"

                rel_path = file_path.relative_to(OUTPUT_DIR).as_posix()
                folder = file_path.parent.relative_to(OUTPUT_DIR).as_posix()
                encoded_rel = quote(rel_path, safe="/")

                files_out.append(
                    {
                        "name": filename,
                        "relativePath": rel_path,
                        "folder": "" if folder == "." else folder,
                        "mediaType": media_type,
                        "ext": ext.lstrip("."),
                        "sizeBytes": stat.st_size,
                        "modifiedTs": stat.st_mtime,
                        "modifiedAt": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
                        "viewUrl": f"/api/outputs/file/{encoded_rel}",
                        "downloadUrl": f"/api/outputs/file/{encoded_rel}?download=1",
                    }
                )
                counts["all"] += 1
                counts[media_type] += 1
                total_bytes += stat.st_size

    files_out.sort(key=lambda item: item["modifiedTs"], reverse=True)
    return {
        "files": files_out,
        "totalCount": len(files_out),
        "totalBytes": total_bytes,
        "counts": counts,
    }


def delete_output_files(relative_paths: List[str]) -> Dict[str, Any]:
    deleted = []
    freed_bytes = 0
    for rel in relative_paths:
        target = resolve_safe_output_path(rel)
        if target.is_file():
            freed_bytes += target.stat().st_size
            target.unlink()
            deleted.append(rel)
    return {"deleted": deleted, "deletedCount": len(deleted), "freedBytes": freed_bytes}


def save_user_workflow(filename: str, workflow: Dict[str, Any]) -> Dict[str, Any]:
    """Save a user workflow JSON safely into ComfyUI/user/default/workflows/."""
    import json

    raw_name = Path((filename or "my_workflow").replace("\\", "/")).name
    stem = re.sub(r"[^a-zA-Z0-9._\-\u0E00-\u0E7F ]+", "_", raw_name).strip(" ._")
    if not stem:
        stem = "my_workflow"
    if not stem.lower().endswith(".json"):
        stem = f"{stem}.json"

    workflows_dir = COMFYUI_DIR / "user" / "default" / "workflows"
    workflows_dir.mkdir(parents=True, exist_ok=True)
    target = (workflows_dir / stem).resolve()
    base = workflows_dir.resolve()
    if base not in target.parents:
        raise ValueError("Invalid workflow filename")

    encoded = json.dumps(workflow, ensure_ascii=False, indent=2)
    if len(encoded.encode("utf-8")) > 10 * 1024 * 1024:
        raise ValueError("Workflow JSON exceeds 10 MB limit")

    target.write_text(encoded, encoding="utf-8")
    return {"filename": stem, "path": str(target)}


def get_env_status() -> Dict[str, Any]:
    return {
        "isRunpod": "RUNPOD_POD_ID" in os.environ,
        "podId": os.getenv("RUNPOD_POD_ID", ""),
        "hasHfToken": bool(get_hf_token()),
        "hasCivitaiKey": bool((os.getenv("CIVITAI_API_KEY") or "").strip()),
        "useHfXet": (os.getenv("USE_HF_XET", "true") or "").strip().lower() not in ("false", "0", "no"),
        "defaultSageAttention": (os.getenv("USE_SAGE_ATTENTION", "false") or "").strip().lower() == "true",
    }

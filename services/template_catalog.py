import asyncio
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse

import httpx

from services.config import (
    CACHE_DIR,
    find_installed_model,
    normalize_model_directory,
    suggest_model_directory,
)

GITHUB_TEMPLATES_RAW = "https://raw.githubusercontent.com/Comfy-Org/workflow_templates/main/templates"
COURSE_MINIMAX_CONFIG_URL = "https://raw.githubusercontent.com/poomshift/comfyui-docker-new/main/model_config_minimax_h3.json"
INDEX_CACHE_TTL = 6 * 3600  # 6 hours

_IMAGE_SUBTYPES = {"webp", "png", "jpg", "jpeg", "gif", "avif"}

# Fallback model list for the pinned Minimax H3 course preset if GitHub is unreachable
_COURSE_MINIMAX_H3_FALLBACK: Dict[str, List[str]] = {
    "vae": [
        "https://huggingface.co/Kijai/MiniMax-H3-experimental/resolve/main/minimax_h3_video_vae_int8_convrot.safetensors",
        "https://huggingface.co/Comfy-Org/MiniMax-H3/resolve/main/vae/minimax_h3_audio_vae_fp32.safetensors",
    ],
    "diffusion_models": [
        "https://huggingface.co/smhfacct/Minimax-H3-fl2va-ref2va-hybrid-models/resolve/main/minimax_h3_hybrid_fl2va_ref2va_b20-49-int8.safetensors",
    ],
    "text_encoders": [
        "https://huggingface.co/Comfy-Org/MiniMax-H3/resolve/main/text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
    ],
    "loras": [
        "https://huggingface.co/lightx2v/Minimax-h3-Turbo/resolve/main/minimax_h3_fl2v_turbo_4step_v1.1_768p_comfyui_bf16.safetensors",
        "https://huggingface.co/lightx2v/Minimax-h3-Turbo/resolve/main/minimax_h3_fl2v_turbo_8step_v1.0_768p_comfyui_bf16.safetensors",
        "https://huggingface.co/Kijai/MiniMax-H3_comfy/resolve/main/loras/minimax_h3_ref2v_lightx2v_turbo_4step_v0.1_resized_avg_rank_20_bf16.safetensors",
        "https://huggingface.co/fal/MiniMax-H3-Realism-People-LoRA/resolve/main/h3-realism-people-t2v-i2v-r2v.safetensors",
        "https://huggingface.co/akatz-ai/MiniMax-H3-Character-Swap-LoRA/resolve/main/h3_character_swap_v1.5.safetensors",
    ],
    "latent_upscale_models": [
        "https://huggingface.co/LBH-123-AI/Minimax_h3_latent_Upscaler/resolve/main/minimax_h3_latent_upscaler_3d_conv_v1/minimax_h3_latent_upscaler_3d_conv_v1_fp16.safetensors",
    ],
}

_PINNED_PRESETS: List[Dict[str, Any]] = [
    {
        "name": "course_minimax_h3",
        "title": "Minimax H3 (ComfyUI for AI Video Course)",
        "description": "สำหรับใช้เรียนในคอร์ส ComfyUI for AI Video",
        "categoryId": "video",
        "categoryTitle": "Course",
        "categoryGroup": "Featured",
        "type": "video",
        "tags": ["MiniMax H3", "AI Video Course", "10 Models"],
        "models": ["MiniMax H3", "Course Pack"],
        "sizeBytes": 0,
        "vramBytes": None,
        "usage": 9999999,
        "date": "2026-12-01",
        "thumbnailUrl": "/static/minimax_h3_card.webp",
        "videoUrl": "/static/minimax_h3_card.mp4",
        "tutorialUrl": "https://www.alchemistskill.com/courses/comfyui-for-ai-video",
        "pinned": True,
        "isPreset": True,
        "configUrl": COURSE_MINIMAX_CONFIG_URL,
    }
]


def _extract_models_from_category_config(config_data: Dict[str, Any]) -> List[Dict[str, str]]:
    """Convert {category: [url, ...]} model_config JSON into standard model entries."""
    extracted: List[Dict[str, str]] = []
    seen = set()
    for category, urls in (config_data or {}).items():
        if not isinstance(urls, list):
            continue
        directory = normalize_model_directory(str(category))
        for raw_url in urls:
            if not isinstance(raw_url, str):
                continue
            url = raw_url.strip()
            if not url.startswith(("http://", "https://")):
                continue
            filename = Path(unquote(urlparse(url).path)).name
            if not filename:
                continue
            key = (directory, filename.lower())
            if key in seen:
                continue
            seen.add(key)
            extracted.append({"name": filename, "url": url, "directory": directory})
    return extracted


def _find_local_templates_dir() -> Optional[Path]:
    """Locate templates directory inside installed comfyui_workflow_templates package if present."""
    for pkg_name in ("comfyui_workflow_templates_core", "comfyui_workflow_templates"):
        try:
            mod = __import__(pkg_name)
            pkg_root = Path(mod.__file__).resolve().parent
            for candidate in (pkg_root / "templates", pkg_root):
                if (candidate / "index.json").is_file():
                    return candidate
        except Exception:
            continue
    return None


def _slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-") or "other"


def _extract_models_from_workflow_json(workflow_data: Dict[str, Any]) -> List[Dict[str, str]]:
    """Extract all required models from top-level nodes and nested subgraphs."""
    nodes: List[Dict[str, Any]] = []
    if isinstance(workflow_data.get("nodes"), list):
        nodes.extend(workflow_data["nodes"])

    definitions = workflow_data.get("definitions")
    if isinstance(definitions, dict) and isinstance(definitions.get("subgraphs"), list):
        for subgraph in definitions["subgraphs"]:
            if isinstance(subgraph, dict) and isinstance(subgraph.get("nodes"), list):
                nodes.extend(subgraph["nodes"])

    extracted: List[Dict[str, str]] = []
    seen_local = set()

    for node in nodes:
        if not isinstance(node, dict):
            continue
        props = node.get("properties")
        if not isinstance(props, dict):
            continue
        models = props.get("models")
        if not isinstance(models, list):
            continue
        for item in models:
            if not isinstance(item, dict):
                continue
            url = (item.get("url") or "").strip()
            if not url or not url.startswith(("http://", "https://")):
                continue
            raw_name = (item.get("name") or "").strip()
            if not raw_name:
                raw_name = Path(unquote(urlparse(url).path)).name
            filename = Path(raw_name.replace("\\", "/")).name
            if not filename:
                continue

            raw_dir = item.get("directory") or item.get("folder") or ""
            if raw_dir:
                directory = normalize_model_directory(str(raw_dir))
            else:
                directory = suggest_model_directory(url + "/" + filename, default="checkpoints")

            dedup_key = (directory, filename.lower())
            if dedup_key in seen_local:
                continue
            seen_local.add(dedup_key)

            extracted.append(
                {
                    "name": filename,
                    "url": url,
                    "directory": directory,
                }
            )

    return extracted


class TemplateCatalogService:
    """Loads Official ComfyUI workflow templates and resolves their required models."""

    def __init__(self) -> None:
        self._cache_dir = CACHE_DIR / "workflow_templates"
        self._index_cache: Optional[List[Dict[str, Any]]] = None
        self._index_loaded_at: float = 0.0
        self._catalog_by_name: Dict[str, Dict[str, Any]] = {}
        self._workflow_json_mem: Dict[str, Dict[str, Any]] = {}
        self._lock = asyncio.Lock()

    async def _load_raw_index(self, force_refresh: bool = False) -> Tuple[List[Dict[str, Any]], str]:
        now = time.time()
        if not force_refresh and self._index_cache is not None and (now - self._index_loaded_at) < INDEX_CACHE_TTL:
            return self._index_cache, "memory"

        # 1. Try disk cache if fresh and not force_refresh
        disk_index = self._cache_dir / "index.json"
        if not force_refresh and disk_index.is_file():
            age = now - disk_index.stat().st_mtime
            if age < INDEX_CACHE_TTL:
                try:
                    data = json.loads(disk_index.read_text(encoding="utf-8"))
                    if isinstance(data, list):
                        self._index_cache = data
                        self._index_loaded_at = now
                        return data, "disk-cache"
                except Exception:
                    pass

        # 2. Fetch live from official Comfy-Org/workflow_templates repo
        try:
            async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
                resp = await client.get(f"{GITHUB_TEMPLATES_RAW}/index.json")
                resp.raise_for_status()
                data = resp.json()
                if isinstance(data, list):
                    self._cache_dir.mkdir(parents=True, exist_ok=True)
                    disk_index.write_text(json.dumps(data), encoding="utf-8")
                    self._index_cache = data
                    self._index_loaded_at = now
                    return data, "github"
        except Exception as exc:
            print(f"Failed fetching official templates from GitHub: {exc}")

        # 3. Fallback to stale disk cache or local installed comfyui_workflow_templates package
        if disk_index.is_file():
            try:
                data = json.loads(disk_index.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    self._index_cache = data
                    self._index_loaded_at = now
                    return data, "disk-cache-stale"
            except Exception:
                pass

        local_dir = _find_local_templates_dir()
        if local_dir and (local_dir / "index.json").is_file():
            data = json.loads((local_dir / "index.json").read_text(encoding="utf-8"))
            if isinstance(data, list):
                self._index_cache = data
                self._index_loaded_at = now
                return data, "local-package"

        return [], "unavailable"

    async def get_catalog(self, force_refresh: bool = False) -> Dict[str, Any]:
        async with self._lock:
            raw_index, source = await self._load_raw_index(force_refresh=force_refresh)

        categories: List[Dict[str, Any]] = []
        templates: List[Dict[str, Any]] = []
        by_name: Dict[str, Dict[str, Any]] = {}

        for cat_block in raw_index:
            if not isinstance(cat_block, dict):
                continue
            cat_title = cat_block.get("title") or "Other"
            cat_group = cat_block.get("category") or "Foundation"
            cat_type = cat_block.get("type") or "image"
            cat_id = _slugify(f"{cat_title}")

            cat_items = []
            for tpl in cat_block.get("templates") or []:
                if not isinstance(tpl, dict):
                    continue
                # Filter out closed-source / paid API-only templates (no local models to download)
                if tpl.get("openSource") is False:
                    continue
                name = (tpl.get("name") or "").strip()
                if not name:
                    continue
                size_bytes = int(tpl.get("size") or 0)
                # Skip empty utility templates with zero model weight size
                if size_bytes <= 0 and not tpl.get("models"):
                    continue

                media_subtype = (tpl.get("mediaSubtype") or "webp").lower()
                if media_subtype in _IMAGE_SUBTYPES:
                    thumb_url = f"{GITHUB_TEMPLATES_RAW}/{name}-1.{media_subtype}"
                else:
                    thumb_url = None

                entry = {
                    "name": name,
                    "title": tpl.get("title") or name.replace("_", " ").title(),
                    "description": tpl.get("description") or "",
                    "categoryId": cat_id,
                    "categoryTitle": cat_title,
                    "categoryGroup": cat_group,
                    "type": cat_type,
                    "tags": tpl.get("tags") or [],
                    "models": tpl.get("models") or [],
                    "sizeBytes": size_bytes,
                    "vramBytes": tpl.get("vram"),
                    "usage": int(tpl.get("usage") or 0),
                    "date": tpl.get("date") or "",
                    "thumbnailUrl": thumb_url,
                    "tutorialUrl": tpl.get("tutorialUrl"),
                }
                cat_items.append(entry)
                if name not in by_name:
                    by_name[name] = entry
                    templates.append(entry)

            if cat_items:
                categories.append(
                    {
                        "id": cat_id,
                        "title": cat_title,
                        "group": cat_group,
                        "type": cat_type,
                        "count": len(cat_items),
                    }
                )

        # Default sort: popularity desc, then newest
        templates.sort(key=lambda item: (item["usage"], item["date"]), reverse=True)

        # Prepend pinned featured course presets at the very top
        for preset in reversed(_PINNED_PRESETS):
            entry = dict(preset)
            by_name[entry["name"]] = entry
            templates.insert(0, entry)

        self._catalog_by_name = by_name

        return {
            "source": source,
            "total": len(templates),
            "categories": categories,
            "templates": templates,
        }

    async def _fetch_workflow_json(self, name: str, client: httpx.AsyncClient) -> Optional[Dict[str, Any]]:
        safe_name = re.sub(r"[^a-zA-Z0-9._-]", "", name)
        if not safe_name:
            return None

        # Special handling for pinned course presets backed by model_config_*.json
        preset = next((p for p in _PINNED_PRESETS if p["name"] == safe_name), None)
        if preset:
            try:
                resp = await client.get(preset["configUrl"])
                resp.raise_for_status()
                return {"__category_config__": resp.json()}
            except Exception as exc:
                print(f"Failed fetching preset config '{safe_name}', using embedded fallback: {exc}")
                return {"__category_config__": _COURSE_MINIMAX_H3_FALLBACK}

        if safe_name in self._workflow_json_mem:
            return self._workflow_json_mem[safe_name]

        # 1. Check local package
        local_dir = _find_local_templates_dir()
        if local_dir and (local_dir / f"{safe_name}.json").is_file():
            try:
                data = json.loads((local_dir / f"{safe_name}.json").read_text(encoding="utf-8"))
                self._workflow_json_mem[safe_name] = data
                return data
            except Exception:
                pass

        # 2. Check disk cache
        cache_file = self._cache_dir / "workflows" / f"{safe_name}.json"
        if cache_file.is_file():
            try:
                data = json.loads(cache_file.read_text(encoding="utf-8"))
                self._workflow_json_mem[safe_name] = data
                return data
            except Exception:
                pass

        # 3. Fetch from GitHub official repo
        try:
            resp = await client.get(f"{GITHUB_TEMPLATES_RAW}/{safe_name}.json")
            resp.raise_for_status()
            data = resp.json()
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(data), encoding="utf-8")
            self._workflow_json_mem[safe_name] = data
            return data
        except Exception as exc:
            print(f"Failed fetching workflow JSON '{safe_name}': {exc}")
            return None

    async def resolve_templates(self, names: List[str]) -> Dict[str, Any]:
        """Resolve one or more official template names into a deduplicated model download plan."""
        if not self._catalog_by_name:
            await self.get_catalog()

        unique_names = list(dict.fromkeys([n.strip() for n in names if n and n.strip()]))
        if not unique_names:
            return {
                "workflows": [],
                "files": [],
                "summary": {
                    "workflowCount": 0,
                    "totalFiles": 0,
                    "installedFiles": 0,
                    "toDownloadFiles": 0,
                    "estimatedBytes": 0,
                },
            }

        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            fetched = await asyncio.gather(
                *(self._fetch_workflow_json(name, client) for name in unique_names)
            )

        dedup_files: Dict[Tuple[str, str], Dict[str, Any]] = {}
        workflows_out: List[Dict[str, Any]] = []
        estimated_bytes = 0

        for name, wf_json in zip(unique_names, fetched):
            meta = self._catalog_by_name.get(name, {})
            title = meta.get("title") or name
            size_bytes = int(meta.get("sizeBytes") or 0)
            estimated_bytes += size_bytes

            if not wf_json:
                workflows_out.append(
                    {
                        "name": name,
                        "title": title,
                        "sizeBytes": size_bytes,
                        "modelCount": 0,
                        "installedCount": 0,
                        "error": "Could not load template workflow JSON",
                    }
                )
                continue

            if "__category_config__" in wf_json:
                models = _extract_models_from_category_config(wf_json["__category_config__"])
            else:
                models = _extract_models_from_workflow_json(wf_json)
            wf_installed = 0

            for m in models:
                key = (m["directory"], m["name"].lower())
                installed_path = find_installed_model(m["directory"], m["name"])
                is_installed = installed_path is not None
                if is_installed:
                    wf_installed += 1

                if key not in dedup_files:
                    dedup_files[key] = {
                        "id": f"{m['directory']}/{m['name']}",
                        "name": m["name"],
                        "directory": m["directory"],
                        "url": m["url"],
                        "installed": is_installed,
                        "installedSizeBytes": installed_path.stat().st_size if installed_path else 0,
                        "usedBy": [title],
                    }
                else:
                    if title not in dedup_files[key]["usedBy"]:
                        dedup_files[key]["usedBy"].append(title)

            workflows_out.append(
                {
                    "name": name,
                    "title": title,
                    "sizeBytes": size_bytes,
                    "modelCount": len(models),
                    "installedCount": wf_installed,
                    "error": None,
                }
            )

        files_list = list(dedup_files.values())
        files_list.sort(key=lambda item: (item["installed"], item["directory"], item["name"].lower()))
        installed_count = sum(1 for f in files_list if f["installed"])

        return {
            "workflows": workflows_out,
            "files": files_list,
            "summary": {
                "workflowCount": len(workflows_out),
                "totalFiles": len(files_list),
                "installedFiles": installed_count,
                "toDownloadFiles": len(files_list) - installed_count,
                "estimatedBytes": estimated_bytes,
            },
        }


template_catalog = TemplateCatalogService()

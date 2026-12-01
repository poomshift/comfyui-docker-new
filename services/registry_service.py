import asyncio
import io
import os
import re
import shutil
import sys
import zipfile
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set
from urllib.parse import urlparse

import httpx

from services.config import CUSTOM_NODES_DIR
from services.log_service import log_service
from services.system_service import scan_installed_custom_nodes
from services.ws_hub import ws_hub

COMFY_REGISTRY_API = "https://api.comfy.org"

# Popular starter queries/packs so the Registry view looks rich immediately on open
_CURATED_POPULAR_IDS = [
    "comfyui-impact-pack",
    "comfyui-kjnodes",
    "comfyui-videohelpersuite",
    "rgthree-comfy",
    "comfyui-gguf",
    "comfyui_controlnet_aux",
    "comfyui_essentials",
    "comfyui-custom-scripts",
    "comfyui-frame-interpolation",
    "comfyui_ipadapter_plus",
    "comfyui-wanvideowrapper",
    "comfyui-florence2",
    "comfyui-reactor",
    "comfyui-rmbg",
    "comfyui_layerstyle",
    "comfyui-nunchaku",
    "comfyui-easy-use",
    "comfyui-supir",
]

# Stdlib module names sometimes mistakenly put in Registry `dependencies`
_STDLIB_NAMES = set(getattr(sys, "stdlib_module_names", set())) | {"json", "io", "os", "sys", "re", "math", "time"}


def _normalize_repo_url(url: Optional[str]) -> str:
    if not url:
        return ""
    cleaned = url.strip().rstrip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    return cleaned.lower()


def _sanitize_folder_name(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]", "_", (name or "").strip())
    cleaned = cleaned.strip("._")
    if not cleaned or cleaned in (".", ".."):
        raise ValueError("Invalid custom node folder name")
    return cleaned


def _derive_folder_name(node_id: str, repository: Optional[str] = None) -> str:
    if repository:
        parsed = urlparse(repository.strip())
        parts = [p for p in parsed.path.strip("/").split("/") if p]
        if len(parts) >= 2:
            repo_name = parts[1].removesuffix(".git")
            if repo_name:
                return _sanitize_folder_name(repo_name)
    return _sanitize_folder_name(node_id)


def _installed_lookup() -> tuple[Set[str], Dict[str, str]]:
    """Return (set of lowercase folder names, map of normalized repo URL -> folder name)."""
    installed = scan_installed_custom_nodes()
    by_folder: Set[str] = set()
    by_repo: Dict[str, str] = {}
    for item in installed:
        if not item.get("installed"):
            continue
        fname = item["name"]
        by_folder.add(fname.lower())
        norm_url = _normalize_repo_url(item.get("url"))
        if norm_url:
            by_repo[norm_url] = fname
    return by_folder, by_repo


def _format_registry_node(
    raw: Dict[str, Any],
    installed_folders: Set[str],
    installed_repos: Dict[str, str],
) -> Dict[str, Any]:
    node_id = (raw.get("id") or "").strip()
    repo = (raw.get("repository") or "").strip()
    latest = raw.get("latest_version") or {}
    publisher = raw.get("publisher") or {}

    derived_folder = _derive_folder_name(node_id, repo) if node_id else ""
    norm_repo = _normalize_repo_url(repo)

    installed_folder: Optional[str] = None
    if norm_repo and norm_repo in installed_repos:
        installed_folder = installed_repos[norm_repo]
    elif derived_folder.lower() in installed_folders:
        installed_folder = derived_folder
    elif node_id.lower() in installed_folders:
        installed_folder = node_id

    return {
        "id": node_id,
        "name": (raw.get("name") or node_id).strip(),
        "description": (raw.get("description") or "").strip(),
        "repository": repo,
        "icon": (raw.get("icon") or "").strip(),
        "downloads": int(raw.get("downloads") or 0),
        "stars": int(raw.get("github_stars") or 0),
        "version": (latest.get("version") or "").strip(),
        "updatedAt": (latest.get("createdAt") or raw.get("created_at") or "")[:10],
        "publisher": (publisher.get("name") or publisher.get("id") or raw.get("author") or "Community").strip(),
        "tags": raw.get("tags") or latest.get("tags") or [],
        "folderName": installed_folder or derived_folder,
        "installed": installed_folder is not None,
    }


@dataclass
class NodeInstallJob:
    id: str
    node_id: str
    name: str
    folder_name: str
    repository: str = ""
    version: str = ""
    status: str = "queued"  # queued | installing | completed | failed
    step: str = "Queued"
    error: Optional[str] = None
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    completed_at: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "nodeId": self.node_id,
            "name": self.name,
            "folderName": self.folder_name,
            "repository": self.repository,
            "version": self.version,
            "status": self.status,
            "step": self.step,
            "error": self.error,
            "createdAt": self.created_at,
            "completedAt": self.completed_at,
        }


class ComfyRegistryService:
    """Browse/search Comfy Registry (api.comfy.org) and install/remove custom nodes."""

    def __init__(self) -> None:
        self._jobs: "OrderedDict[str, NodeInstallJob]" = OrderedDict()
        self._install_lock = asyncio.Lock()
        self._featured_cache: Optional[List[Dict[str, Any]]] = None
        self._featured_at: float = 0.0

    def list_jobs(self) -> List[Dict[str, Any]]:
        return [j.to_dict() for j in reversed(self._jobs.values())]

    async def _emit_job(self, job: NodeInstallJob) -> None:
        await ws_hub.broadcast("node_install_update", job.to_dict())

    async def search_nodes(
        self,
        query: str = "",
        page: int = 1,
        limit: int = 24,
        sort: str = "downloads",
        search_mode: str = "pack",
    ) -> Dict[str, Any]:
        installed_folders, installed_repos = await asyncio.to_thread(_installed_lookup)
        q = (query or "").strip()

        # Empty query + page 1: show curated popular Registry packs sorted by downloads
        if not q and page == 1:
            raw_nodes = await self._load_featured_packs()
            formatted = [
                _format_registry_node(n, installed_folders, installed_repos)
                for n in raw_nodes
                if n.get("id")
            ]
            self._sort_nodes(formatted, sort)
            return {
                "mode": "featured",
                "page": 1,
                "totalPages": 1,
                "total": len(formatted),
                "nodes": formatted,
            }

        params: Dict[str, Any] = {"page": max(1, page), "limit": min(50, max(1, limit))}
        if q:
            if search_mode == "comfy_node":
                params["comfy_node_search"] = q
            else:
                params["search"] = q
            endpoint = f"{COMFY_REGISTRY_API}/nodes/search"
        else:
            endpoint = f"{COMFY_REGISTRY_API}/nodes"

        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            resp = await client.get(
                endpoint,
                params=params,
                headers={"User-Agent": "ComfyUI-Dashboard/2.0"},
            )
            resp.raise_for_status()
            data = resp.json()

        raw_list = data.get("nodes") or []
        formatted = [
            _format_registry_node(n, installed_folders, installed_repos)
            for n in raw_list
            if isinstance(n, dict) and n.get("id")
        ]
        if sort != "relevance":
            self._sort_nodes(formatted, sort)

        return {
            "mode": "search" if q else "browse",
            "page": int(data.get("page") or page),
            "totalPages": int(data.get("totalPages") or 1),
            "total": int(data.get("total") or len(formatted)),
            "nodes": formatted,
        }

    @staticmethod
    def _sort_nodes(nodes: List[Dict[str, Any]], sort: str) -> None:
        if sort == "stars":
            nodes.sort(key=lambda x: (x["stars"], x["downloads"]), reverse=True)
        elif sort == "updated":
            nodes.sort(key=lambda x: (x["updatedAt"], x["downloads"]), reverse=True)
        elif sort == "name":
            nodes.sort(key=lambda x: x["name"].lower())
        else:
            nodes.sort(key=lambda x: (x["downloads"], x["stars"]), reverse=True)

    async def _load_featured_packs(self) -> List[Dict[str, Any]]:
        now = asyncio.get_running_loop().time()
        if self._featured_cache is not None and (now - self._featured_at) < 3600:
            return self._featured_cache

        async def fetch_one(client: httpx.AsyncClient, nid: str) -> Optional[Dict[str, Any]]:
            try:
                r = await client.get(
                    f"{COMFY_REGISTRY_API}/nodes/{nid}",
                    headers={"User-Agent": "ComfyUI-Dashboard/2.0"},
                )
                if r.status_code == 200:
                    return r.json()
            except Exception:
                return None
            return None

        async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
            results = await asyncio.gather(*(fetch_one(client, nid) for nid in _CURATED_POPULAR_IDS))

        packs = [r for r in results if isinstance(r, dict) and r.get("id")]
        if packs:
            self._featured_cache = packs
            self._featured_at = now
        return packs

    async def install_node(
        self,
        node_id: Optional[str] = None,
        repository: Optional[str] = None,
        name: Optional[str] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        nid = (node_id or "").strip()
        repo = (repository or "").strip()

        if not nid and not repo:
            raise ValueError("Provide a Comfy Registry node ID or GitHub repository URL")

        if repo and not repo.startswith(("https://github.com/", "http://github.com/")):
            raise ValueError("Custom repository URL must be a GitHub HTTPS URL")

        folder_name = _derive_folder_name(nid or "custom-node", repo or None)
        display_name = (name or nid or folder_name).strip()

        # Prevent duplicate concurrent install of the same node
        for existing in self._jobs.values():
            if existing.folder_name.lower() == folder_name.lower() and existing.status in ("queued", "installing"):
                return existing.to_dict()

        job_id = f"node_{folder_name}_{int(datetime.now().timestamp())}"
        job = NodeInstallJob(
            id=job_id,
            node_id=nid or folder_name,
            name=display_name,
            folder_name=folder_name,
            repository=repo,
        )
        self._jobs[job.id] = job
        await self._emit_job(job)
        asyncio.create_task(self._run_install_job(job, force=force))
        return job.to_dict()

    async def _run_cmd_logged(self, cmd: List[str], cwd: Optional[Path] = None, timeout: int = 300) -> int:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd) if cwd else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        assert proc.stdout is not None

        async def pump():
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if line:
                    log_service.append_log(line, prefix="Registry")

        try:
            await asyncio.wait_for(pump(), timeout=timeout)
            return await asyncio.wait_for(proc.wait(), timeout=15)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            raise RuntimeError(f"Command timed out after {timeout}s: {' '.join(cmd[:3])}")

    async def _run_install_job(self, job: NodeInstallJob, force: bool = False) -> None:
        async with self._install_lock:
            try:
                job.status = "installing"
                job.step = "Fetching registry metadata..."
                await self._emit_job(job)
                log_service.append_log(f"Installing custom node '{job.name}' ({job.node_id})...", prefix="Registry")

                download_url = ""
                registry_deps: List[str] = []

                # Fetch official metadata & install info from Comfy Registry when node_id is present
                if job.node_id and not job.repository.startswith(("http://", "https://")) or (
                    job.node_id and job.node_id != job.folder_name
                ):
                    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
                        if not job.repository:
                            meta_resp = await client.get(
                                f"{COMFY_REGISTRY_API}/nodes/{job.node_id}",
                                headers={"User-Agent": "ComfyUI-Dashboard/2.0"},
                            )
                            if meta_resp.status_code == 200:
                                meta = meta_resp.json()
                                job.repository = (meta.get("repository") or "").strip()
                                job.name = (meta.get("name") or job.name).strip()
                                job.folder_name = _derive_folder_name(job.node_id, job.repository or None)

                        inst_resp = await client.get(
                            f"{COMFY_REGISTRY_API}/nodes/{job.node_id}/install",
                            headers={"User-Agent": "ComfyUI-Dashboard/2.0"},
                        )
                        if inst_resp.status_code == 200:
                            inst = inst_resp.json()
                            download_url = (inst.get("downloadUrl") or "").strip()
                            job.version = (inst.get("version") or "").strip()
                            registry_deps = [
                                d.strip()
                                for d in (inst.get("dependencies") or [])
                                if isinstance(d, str) and d.strip()
                            ]

                CUSTOM_NODES_DIR.mkdir(parents=True, exist_ok=True)
                target_dir = (CUSTOM_NODES_DIR / _sanitize_folder_name(job.folder_name)).resolve()
                base_resolved = CUSTOM_NODES_DIR.resolve()
                if base_resolved not in target_dir.parents:
                    raise ValueError("Target folder escapes custom_nodes directory")

                if target_dir.exists():
                    if force:
                        job.step = "Removing previous installation..."
                        await self._emit_job(job)
                        await asyncio.to_thread(shutil.rmtree, target_dir)
                    else:
                        # Update existing git repo if possible
                        if (target_dir / ".git").exists() and shutil.which("git"):
                            job.step = "Updating git repository..."
                            await self._emit_job(job)
                            await self._run_cmd_logged(["git", "pull", "--ff-only"], cwd=target_dir)

                if not target_dir.exists():
                    installed_files = False
                    # Prefer git clone for clean ComfyUI-Manager compatibility
                    if job.repository and shutil.which("git"):
                        job.step = "Cloning repository..."
                        await self._emit_job(job)
                        log_service.append_log(f"git clone {job.repository} -> {target_dir.name}", prefix="Registry")
                        rc = await self._run_cmd_logged(
                            ["git", "clone", "--depth=1", job.repository, str(target_dir)]
                        )
                        if rc == 0 and target_dir.exists():
                            installed_files = True
                        else:
                            shutil.rmtree(target_dir, ignore_errors=True)

                    # Fallback to official Registry CDN zip archive
                    if not installed_files and download_url:
                        job.step = f"Downloading registry package ({job.version or 'latest'})..."
                        await self._emit_job(job)
                        log_service.append_log(f"Downloading zip: {download_url}", prefix="Registry")
                        async with httpx.AsyncClient(timeout=120.0, follow_redirects=True) as client:
                            zresp = await client.get(download_url)
                            zresp.raise_for_status()
                            await asyncio.to_thread(self._extract_zip_safely_sync, zresp.content, target_dir)
                            installed_files = True

                    if not installed_files:
                        raise RuntimeError("Could not clone GitHub repository or download Registry archive")

                # Install Python dependencies
                pip_prefix = ["uv", "pip", "install", "--no-cache"] if shutil.which("uv") else [
                    sys.executable,
                    "-m",
                    "pip",
                    "install",
                    "--no-cache-dir",
                ]
                req_file = target_dir / "requirements.txt"
                if req_file.is_file():
                    job.step = "Installing requirements.txt..."
                    await self._emit_job(job)
                    log_service.append_log(f"Installing requirements for {job.folder_name}...", prefix="Registry")
                    rc = await self._run_cmd_logged([*pip_prefix, "-r", str(req_file)], cwd=target_dir)
                    if rc != 0:
                        log_service.append_log(
                            f"Warning: some requirements in {job.folder_name} returned exit code {rc}",
                            prefix="Registry",
                        )
                elif registry_deps:
                    clean_deps = [
                        d for d in registry_deps
                        if re.split(r"[<>=!~;\[\s]", d)[0].strip().lower() not in _STDLIB_NAMES
                    ]
                    if clean_deps:
                        job.step = f"Installing {len(clean_deps)} dependencies..."
                        await self._emit_job(job)
                        await self._run_cmd_logged([*pip_prefix, *clean_deps], cwd=target_dir)

                # Run node install.py if present
                install_py = target_dir / "install.py"
                if install_py.is_file():
                    job.step = "Running node install.py..."
                    await self._emit_job(job)
                    rc = await self._run_cmd_logged([sys.executable, str(install_py)], cwd=target_dir)
                    if rc != 0:
                        log_service.append_log(
                            f"Warning: install.py for {job.folder_name} exited with code {rc}",
                            prefix="Registry",
                        )

                job.status = "completed"
                job.step = "Installed — Restart ComfyUI to load"
                job.error = None
                job.completed_at = datetime.now(timezone.utc).isoformat()
                log_service.append_log(
                    f"✓ Installed custom node '{job.name}' ({job.folder_name}). Restart ComfyUI to apply.",
                    prefix="Registry",
                )
                await self._emit_job(job)
                await ws_hub.broadcast("nodes_changed", {"installed": job.folder_name})
            except Exception as exc:
                job.status = "failed"
                job.step = "Install failed"
                job.error = str(exc)
                job.completed_at = datetime.now(timezone.utc).isoformat()
                log_service.append_log(f"✗ Failed installing '{job.name}': {exc}", prefix="Registry")
                await self._emit_job(job)

    def _extract_zip_safely_sync(self, zip_bytes: bytes, target_dir: Path) -> None:
        target_dir.mkdir(parents=True, exist_ok=True)
        resolved_base = target_dir.resolve()
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            names = [m.filename for m in zf.infolist() if m.filename]
            top_dirs = {n.split("/")[0] for n in names if "/" in n}
            strip_prefix = (
                f"{next(iter(top_dirs))}/"
                if len(top_dirs) == 1
                and all(
                    n.startswith(f"{next(iter(top_dirs))}/") or n == next(iter(top_dirs))
                    for n in names
                )
                else ""
            )

            for member in zf.infolist():
                rel = member.filename
                if strip_prefix and rel.startswith(strip_prefix):
                    rel = rel[len(strip_prefix) :]
                if not rel or rel.endswith("/"):
                    continue
                dest = (target_dir / rel).resolve()
                if resolved_base != dest and resolved_base not in dest.parents:
                    raise ValueError(f"Unsafe zip entry path: {member.filename}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member) as src, open(dest, "wb") as dst:
                    shutil.copyfileobj(src, dst)

    def uninstall_node(self, folder_name: str) -> Dict[str, Any]:
        safe_name = _sanitize_folder_name(folder_name)
        target = (CUSTOM_NODES_DIR / safe_name).resolve()
        base = CUSTOM_NODES_DIR.resolve()
        if base not in target.parents:
            raise ValueError("Path escapes custom_nodes directory")
        if not target.exists() or not target.is_dir():
            raise FileNotFoundError(f"Custom node folder not found: {safe_name}")
        shutil.rmtree(target)
        return {"removed": safe_name}


registry_service = ComfyRegistryService()

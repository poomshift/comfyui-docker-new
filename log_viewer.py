import asyncio
import json
import os
import tempfile
import zipfile
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator, Optional
from urllib.parse import parse_qs, quote

import uvicorn
from fastapi import Body, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from dto.downloadRequest import (
    ComfyActionRequest,
    DeleteModelRequest,
    EnqueueDownloadsRequest,
    InspectRequest,
    OutputPathsRequest,
    RegistryInstallRequest,
    SaveWorkflowRequest,
    TemplateResolveRequest,
)
from services.auth_service import (
    AUTH_COOKIE_NAME,
    SESSION_TTL_SECONDS,
    create_session_token,
    is_auth_enabled,
    is_direct_loopback,
    is_https_request,
    is_request_authenticated,
    sanitize_next_url,
    verify_password,
    verify_session_token,
)
from services.comfyui_manager import comfyui_manager
from services.config import (
    COMFYUI_PORT,
    DASHBOARD_PORT,
    JUPYTER_PORT,
    MODEL_DIRECTORIES,
    OUTPUT_DIR,
)
from services.download_manager import (
    download_manager,
    inspect_civitai,
    inspect_huggingface,
)
from services.log_service import log_service
from services.registry_service import registry_service
from services.system_service import (
    delete_installed_model,
    delete_output_files,
    get_disk_stats,
    get_env_status,
    get_gpu_stats,
    get_realtime_telemetry,
    resolve_safe_output_path,
    save_user_workflow,
    scan_installed_custom_nodes,
    scan_installed_models,
    scan_outputs,
)
from services.template_catalog import template_catalog
from services.ws_hub import ws_hub

BASE_DIR = Path(__file__).resolve().parent


async def _telemetry_loop(stop_event: asyncio.Event):
    """Push realtime CPU/RAM/GPU/Disk telemetry every 2s whenever a client is connected."""
    while not stop_event.is_set():
        try:
            if ws_hub.connection_count > 0:
                telemetry = await asyncio.to_thread(get_realtime_telemetry)
                await ws_hub.broadcast("telemetry", telemetry)
        except Exception as exc:
            print(f"Telemetry broadcast error: {exc}")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            pass


@asynccontextmanager
async def lifespan(_app: FastAPI):
    ws_hub.set_loop(asyncio.get_running_loop())
    await log_service.start()
    await comfyui_manager.start_monitor()
    stop_telemetry = asyncio.Event()
    telemetry_task = asyncio.create_task(_telemetry_loop(stop_telemetry))
    try:
        yield
    finally:
        stop_telemetry.set()
        telemetry_task.cancel()
        try:
            await telemetry_task
        except asyncio.CancelledError:
            pass
        await comfyui_manager.stop_monitor()
        await log_service.stop()


app = FastAPI(
    title="ComfyUI OneClick All In One 2.0",
    description="ComfyUI OneClick All In One 2.0 by Prompt Alchemist",
    docs_url=None,
    redoc_url=None,
    lifespan=lifespan,
)

app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

_PUBLIC_EXACT_PATHS = {
    "/login",
    "/logout",
    "/auth/login",
    "/auth/logout",
    "/auth/verify",
    "/api/health",
    "/static/style.css",
    "/static/logo.jpg",
}


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    if not is_auth_enabled():
        return await call_next(request)

    path = request.url.path
    if path in _PUBLIC_EXACT_PATHS:
        return await call_next(request)

    # Allow start.sh direct loopback call to start ComfyUI on container boot
    if path == "/api/comfyui/start" and request.method == "POST" and is_direct_loopback(request):
        return await call_next(request)

    if is_request_authenticated(request):
        return await call_next(request)

    if path.startswith("/api/") or path.startswith("/download/"):
        return JSONResponse({"detail": "Authentication required"}, status_code=401)

    target = request.url.path
    if request.url.query:
        target = f"{target}?{request.url.query}"
    return RedirectResponse(url=f"/login?next={quote(target, safe='/?=&')}", status_code=302)


def _public_url_override(env_var: str) -> Optional[str]:
    value = (os.getenv(env_var) or "").strip().rstrip("/")
    if not value:
        return None
    if "://" not in value:
        value = "http://" + value
    return value


def resolve_service_urls(request: Request) -> dict:
    is_runpod = "RUNPOD_POD_ID" in os.environ
    if is_runpod:
        pod_id = os.environ.get("RUNPOD_POD_ID", "")
        comfy_url = f"https://{pod_id}-{COMFYUI_PORT}.proxy.runpod.net"
        jupyter_url = f"https://{pod_id}-{JUPYTER_PORT}.proxy.runpod.net"
    else:
        host = request.url.hostname or "localhost"
        comfy_url = f"http://{host}:{COMFYUI_PORT}"
        jupyter_url = f"http://{host}:{JUPYTER_PORT}"

    comfy_url = _public_url_override("COMFYUI_PUBLIC_URL") or comfy_url
    jupyter_url = _public_url_override("JUPYTER_PUBLIC_URL") or jupyter_url
    return {
        "isRunpod": is_runpod,
        "comfyUrl": comfy_url,
        "jupyterUrl": jupyter_url,
    }


def _stream_output_zip() -> Iterator[bytes]:
    tmp = tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024)
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
        if OUTPUT_DIR.exists():
            for root, _, files in os.walk(OUTPUT_DIR):
                for file in files:
                    file_path = os.path.join(root, file)
                    arcname = os.path.relpath(file_path, OUTPUT_DIR)
                    zf.write(file_path, arcname)
    tmp.seek(0)
    try:
        while True:
            chunk = tmp.read(1024 * 512)
            if not chunk:
                break
            yield chunk
    finally:
        tmp.close()


# -------------------- Authentication (Dashboard + Nginx ComfyUI Gate) --------------------


def _render_login(
    request: Request,
    next_url: str,
    error: Optional[str] = None,
    status_code: int = 200,
):
    prefix = (request.headers.get("x-auth-prefix") or "").rstrip("/")
    app_label = (request.headers.get("x-auth-app") or "Dashboard").strip() or "Dashboard"
    static_prefix = f"{prefix}/static" if prefix else "/static"
    form_action = f"{prefix}/login" if prefix else "/login"
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        status_code=status_code,
        context={
            "request": request,
            "next_url": sanitize_next_url(next_url),
            "error": error,
            "app_label": app_label,
            "static_prefix": static_prefix,
            "form_action": form_action,
        },
    )


@app.get("/auth/verify")
async def auth_verify(request: Request):
    if is_request_authenticated(request):
        return Response(status_code=200)
    return Response(status_code=401)


@app.get("/login", response_class=HTMLResponse)
@app.get("/auth/login", response_class=HTMLResponse)
async def login_page(request: Request, next: str = Query(default="/")):
    safe_next = sanitize_next_url(next)
    if not is_auth_enabled() or is_request_authenticated(request):
        return RedirectResponse(url=safe_next, status_code=302)
    return _render_login(request, next_url=safe_next)


@app.post("/login")
@app.post("/auth/login")
async def login_submit(request: Request):
    raw_body = (await request.body()).decode("utf-8", errors="ignore")
    form = parse_qs(raw_body, keep_blank_values=True)
    password = (form.get("password") or [""])[0]
    next_url = sanitize_next_url((form.get("next") or ["/"])[0])

    if not verify_password(password):
        return _render_login(
            request,
            next_url=next_url,
            error="รหัสผ่านไม่ถูกต้อง กรุณาลองใหม่อีกครั้ง",
            status_code=401,
        )

    resp = RedirectResponse(url=next_url, status_code=303)
    resp.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=create_session_token(),
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=is_https_request(request),
        path="/",
    )
    return resp


@app.get("/logout")
@app.post("/logout")
@app.get("/auth/logout")
@app.post("/auth/logout")
async def logout(request: Request):
    prefix = (request.headers.get("x-auth-prefix") or "").rstrip("/")
    login_target = f"{prefix}/login" if prefix else "/login"
    resp = RedirectResponse(url=login_target, status_code=303)
    resp.delete_cookie(key=AUTH_COOKIE_NAME, path="/")
    return resp


# -------------------- WebSocket --------------------


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    if is_auth_enabled() and not verify_session_token(websocket.cookies.get(AUTH_COOKIE_NAME)):
        await websocket.close(code=4401, reason="Unauthorized")
        return
    await ws_hub.connect(websocket)
    try:
        telemetry = await asyncio.to_thread(get_realtime_telemetry)
        await websocket.send_text(
            json.dumps(
                {
                    "type": "init",
                    "data": {
                        "comfyui": comfyui_manager.get_status(),
                        "telemetry": telemetry,
                        "downloads": download_manager.list_jobs(),
                        "nodeInstalls": registry_service.list_jobs(),
                        "logs": log_service.get_recent(300),
                    },
                },
                ensure_ascii=False,
            )
        )
        while True:
            # Keep alive; ignore client pings
            await websocket.receive_text()
    except WebSocketDisconnect:
        ws_hub.disconnect(websocket)
    except Exception:
        ws_hub.disconnect(websocket)


# -------------------- Health & System --------------------


@app.get("/api/health")
async def api_health():
    return {"ok": True, "version": "2.0"}


@app.get("/api/system")
async def api_system(request: Request):
    telemetry = await asyncio.to_thread(get_realtime_telemetry)
    urls = resolve_service_urls(request)
    jobs = download_manager.list_jobs()
    active_downloads = sum(1 for j in jobs if j["status"] in ("queued", "downloading"))
    return {
        "comfyui": comfyui_manager.get_status(),
        "cpu": telemetry["cpu"],
        "ram": telemetry["ram"],
        "gpu": telemetry["gpu"],
        "disk": telemetry["disk"],
        "urls": urls,
        "env": get_env_status(),
        "activeDownloads": active_downloads,
        "wsConnections": ws_hub.connection_count,
    }


# -------------------- ComfyUI Lifecycle --------------------


@app.get("/api/comfyui/status")
async def api_comfyui_status():
    return comfyui_manager.get_status()


@app.post("/api/comfyui/start")
async def api_comfyui_start(body: Optional[ComfyActionRequest] = Body(default=None)):
    sage = body.use_sage_attention if body else None
    return await comfyui_manager.start(use_sage_attention=sage)


@app.post("/api/comfyui/stop")
async def api_comfyui_stop():
    return await comfyui_manager.stop()


@app.post("/api/comfyui/restart")
async def api_comfyui_restart(body: Optional[ComfyActionRequest] = Body(default=None)):
    sage = body.use_sage_attention if body else None
    return await comfyui_manager.restart(use_sage_attention=sage)


# -------------------- Official Workflow Templates --------------------


@app.get("/api/templates")
async def api_templates(refresh: bool = Query(default=False)):
    return await template_catalog.get_catalog(force_refresh=refresh)


@app.post("/api/templates/resolve")
async def api_templates_resolve(body: TemplateResolveRequest):
    return await template_catalog.resolve_templates(body.names)


@app.post("/api/workflows/save")
async def api_workflows_save(body: SaveWorkflowRequest):
    try:
        result = await asyncio.to_thread(save_user_workflow, body.filename, body.workflow)
        log_service.append_log(f"Saved workflow to ComfyUI: {result['filename']}", prefix="Template")
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


# -------------------- Civitai & Hugging Face Inspectors --------------------


@app.post("/api/civitai/inspect")
async def api_civitai_inspect(body: InspectRequest):
    try:
        return await inspect_civitai(body.input, body.api_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Civitai lookup failed: {exc}")


@app.post("/api/huggingface/inspect")
async def api_huggingface_inspect(body: InspectRequest):
    try:
        return await inspect_huggingface(body.input, body.api_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Hugging Face lookup failed: {exc}")


# -------------------- Download Queue --------------------


@app.get("/api/downloads")
async def api_downloads_list():
    return {"jobs": download_manager.list_jobs()}


@app.post("/api/downloads")
async def api_downloads_enqueue(body: EnqueueDownloadsRequest):
    if not body.items:
        raise HTTPException(status_code=400, detail="At least one download item is required")
    items = [item.model_dump() for item in body.items]
    try:
        jobs = await download_manager.enqueue_items(items)
        return {"jobs": jobs}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/downloads/{job_id}/cancel")
async def api_downloads_cancel(job_id: str):
    job = await download_manager.cancel_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Download job not found")
    return job


@app.post("/api/downloads/{job_id}/retry")
async def api_downloads_retry(job_id: str):
    job = await download_manager.retry_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Download job not found")
    return job


@app.delete("/api/downloads/finished")
async def api_downloads_clear_finished():
    removed = download_manager.clear_finished()
    return {"removed": removed, "jobs": download_manager.list_jobs()}


# -------------------- Installed Models, Custom Nodes & Logs --------------------


@app.get("/api/models")
async def api_models():
    return await asyncio.to_thread(scan_installed_models)


@app.delete("/api/models")
async def api_models_delete(body: DeleteModelRequest):
    try:
        result = await asyncio.to_thread(delete_installed_model, body.relative_path)
        log_service.append_log(f"Deleted model: {body.relative_path}", prefix="Library")
        await ws_hub.broadcast("models_changed", {"deleted": body.relative_path})
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.get("/api/custom-nodes")
async def api_custom_nodes():
    return {"nodes": await asyncio.to_thread(scan_installed_custom_nodes)}


# -------------------- Comfy Registry Custom Node Installer --------------------


@app.get("/api/registry/search")
async def api_registry_search(
    q: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=24, ge=1, le=50),
    sort: str = Query(default="downloads"),
    mode: str = Query(default="pack"),
):
    try:
        return await registry_service.search_nodes(
            query=q,
            page=page,
            limit=limit,
            sort=sort,
            search_mode=mode,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Comfy Registry lookup failed: {exc}")


@app.get("/api/registry/jobs")
async def api_registry_jobs():
    return {"jobs": registry_service.list_jobs()}


@app.post("/api/registry/install")
async def api_registry_install(body: RegistryInstallRequest):
    try:
        job = await registry_service.install_node(
            node_id=body.node_id,
            repository=body.repository,
            name=body.name,
            force=body.force,
        )
        return {"job": job}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.delete("/api/registry/nodes/{folder_name}")
async def api_registry_uninstall(folder_name: str):
    try:
        result = await asyncio.to_thread(registry_service.uninstall_node, folder_name)
        log_service.append_log(f"Removed custom node: {folder_name}", prefix="Registry")
        await ws_hub.broadcast("nodes_changed", {"removed": folder_name})
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.get("/api/logs")
async def api_logs(limit: int = Query(default=500, ge=1, le=1500)):
    return {"logs": log_service.get_recent(limit)}


@app.get("/api/outputs")
async def api_outputs_list():
    return await asyncio.to_thread(scan_outputs)


@app.get("/api/outputs/file/{file_path:path}")
async def api_outputs_file(file_path: str, download: int = Query(default=0)):
    try:
        target = resolve_safe_output_path(file_path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Output file not found")
    if download:
        return FileResponse(path=str(target), filename=target.name)
    return FileResponse(path=str(target))


@app.delete("/api/outputs")
async def api_outputs_delete(body: OutputPathsRequest):
    if not body.relative_paths:
        raise HTTPException(status_code=400, detail="No output files specified")
    try:
        result = await asyncio.to_thread(delete_output_files, body.relative_paths)
        log_service.append_log(f"Deleted {result['deletedCount']} output file(s)", prefix="Outputs")
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/outputs/download-zip")
async def api_outputs_download_selected_zip(body: OutputPathsRequest):
    if not body.relative_paths:
        raise HTTPException(status_code=400, detail="Select at least one output file")
    resolved_files = []
    for rel in body.relative_paths:
        try:
            target = resolve_safe_output_path(rel)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if target.is_file():
            resolved_files.append((target, target.relative_to(OUTPUT_DIR).as_posix()))
    if not resolved_files:
        raise HTTPException(status_code=404, detail="Selected output files not found")

    def _stream_selected() -> Iterator[bytes]:
        tmp = tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024)
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            for file_path, arcname in resolved_files:
                zf.write(str(file_path), arcname)
        tmp.seek(0)
        try:
            while True:
                chunk = tmp.read(1024 * 512)
                if not chunk:
                    break
                yield chunk
        finally:
            tmp.close()

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return StreamingResponse(
        _stream_selected(),
        media_type="application/zip",
        headers={
            "Content-Disposition": f"attachment; filename=comfyui_selected_outputs_{timestamp}.zip"
        },
    )


@app.get("/download/outputs")
async def download_outputs():
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return StreamingResponse(
        _stream_output_zip(),
        media_type="application/zip",
        headers={
            "Content-Disposition": f"attachment; filename=comfyui_outputs_{timestamp}.zip"
        },
    )


# -------------------- Dashboard UI Entry --------------------


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    urls = resolve_service_urls(request)
    return templates.TemplateResponse(
        request=request,
        name="web.html",
        context={
            "request": request,
            "proxy_url": urls["comfyUrl"],
            "jupyter_url": urls["jupyterUrl"],
            "is_runpod": urls["isRunpod"],
            "auth_enabled": is_auth_enabled(),
            "model_directories_json": json.dumps(MODEL_DIRECTORIES),
            "env_status_json": json.dumps(get_env_status()),
        },
    )


if __name__ == "__main__":
    print(f"Starting ComfyUI Studio Dashboard v2.0 on port {DASHBOARD_PORT}...")
    uvicorn.run(app, host="0.0.0.0", port=DASHBOARD_PORT, log_level="info")

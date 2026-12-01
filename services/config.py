import os
from pathlib import Path
from typing import Dict, List, Optional

WORKSPACE_DIR = Path(os.getenv("WORKSPACE_DIR", "/workspace"))
COMFYUI_DIR = Path(os.getenv("COMFYUI_DIR", str(WORKSPACE_DIR / "ComfyUI")))
MODELS_DIR = COMFYUI_DIR / "models"
CUSTOM_NODES_DIR = COMFYUI_DIR / "custom_nodes"
OUTPUT_DIR = COMFYUI_DIR / "output"
LOGS_DIR = Path(os.getenv("LOGS_DIR", str(WORKSPACE_DIR / "logs")))
COMFY_LOG_FILE = Path(os.getenv("COMFY_LOG_FILE", str(LOGS_DIR / "comfyui.log")))
SETUP_STATE_FILE = LOGS_DIR / ".setup_state"
CACHE_DIR = Path(os.getenv("DASHBOARD_CACHE_DIR", str(WORKSPACE_DIR / ".cache" / "dashboard")))

COMFYUI_PORT = int(os.getenv("COMFYUI_PORT", "8188"))
COMFYUI_AUTH_PROXY = (os.getenv("COMFYUI_AUTH_PROXY", "false") or "").strip().lower() in ("true", "1", "yes")
COMFYUI_INTERNAL_PORT = int(
    os.getenv("COMFYUI_INTERNAL_PORT", "8187" if COMFYUI_AUTH_PROXY else str(COMFYUI_PORT))
)
JUPYTER_PORT = int(os.getenv("JUPYTER_PORT", "8888"))
DASHBOARD_PORT = int(os.getenv("DASHBOARD_PORT", "8189"))

MODEL_DIRECTORIES: List[Dict[str, str]] = [
    {"id": "checkpoints", "label": "Checkpoints"},
    {"id": "diffusion_models", "label": "Diffusion Models"},
    {"id": "unet", "label": "UNet"},
    {"id": "text_encoders", "label": "Text Encoders"},
    {"id": "clip", "label": "CLIP"},
    {"id": "clip_vision", "label": "CLIP Vision"},
    {"id": "vae", "label": "VAE"},
    {"id": "loras", "label": "LoRAs"},
    {"id": "controlnet", "label": "ControlNet"},
    {"id": "upscale_models", "label": "Upscale Models"},
    {"id": "latent_upscale_models", "label": "Latent Upscale Models"},
    {"id": "audio_encoders", "label": "Audio Encoders"},
    {"id": "embeddings", "label": "Embeddings"},
    {"id": "ipadapter", "label": "IP-Adapter"},
    {"id": "style_models", "label": "Style Models"},
    {"id": "model_patches", "label": "Model Patches"},
]

VALID_MODEL_DIRS = {item["id"] for item in MODEL_DIRECTORIES}

# Directory aliases that map cleanly to ComfyUI's standard model subdirectories
_DIR_ALIASES = {
    "checkpoint": "checkpoints",
    "lora": "loras",
    "locon": "loras",
    "dora": "loras",
    "lycoris": "loras",
    "textualinversion": "embeddings",
    "textual_inversion": "embeddings",
    "upscaler": "upscale_models",
    "upscalers": "upscale_models",
    "hypernetwork": "loras",
    "controlnets": "controlnet",
    "diffusion": "diffusion_models",
    "text_encoder": "text_encoders",
    "audio_encoder": "audio_encoders",
}

# Sibling folders where ComfyUI often looks interchangeably
SIBLING_MODEL_DIRS = {
    "diffusion_models": ["unet"],
    "unet": ["diffusion_models"],
    "text_encoders": ["clip"],
    "clip": ["text_encoders"],
}


def normalize_model_directory(directory: Optional[str]) -> str:
    """Normalize a model directory string (strip 'models/', map aliases, guard traversal)."""
    if not directory:
        return "loras"
    cleaned = directory.strip().replace("\\", "/").strip("/")
    if cleaned.startswith("models/"):
        cleaned = cleaned[len("models/") :]
    # Support nested subpaths like "checkpoints/flux" while blocking traversal
    parts = [p for p in cleaned.split("/") if p and p not in (".", "..")]
    if not parts:
        return "loras"
    first = parts[0].lower()
    parts[0] = _DIR_ALIASES.get(first, parts[0])
    return "/".join(parts)


def suggest_model_directory(path_or_name: str, default: str = "checkpoints") -> str:
    """Infer the most likely ComfyUI models subdirectory from a file path or filename."""
    low = path_or_name.lower().replace("\\", "/")
    checks = [
        ("latent_upscale", "latent_upscale_models"),
        ("audio_encoder", "audio_encoders"),
        ("clip_vision", "clip_vision"),
        ("text_encoder", "text_encoders"),
        ("diffusion_model", "diffusion_models"),
        ("model_patch", "model_patches"),
        ("upscale", "upscale_models"),
        ("esrgan", "upscale_models"),
        ("ultrasharp", "upscale_models"),
        ("controlnet", "controlnet"),
        ("ipadapter", "ipadapter"),
        ("ip-adapter", "ipadapter"),
        ("style_model", "style_models"),
        ("/loras/", "loras"),
        ("lora", "loras"),
        ("/vae/", "vae"),
        ("_vae", "vae"),
        ("-vae", "vae"),
        ("ae.safetensors", "vae"),
        ("t5xxl", "text_encoders"),
        ("umt5", "text_encoders"),
        ("qwen_2.5", "text_encoders"),
        ("qwen_3_", "text_encoders"),
        ("clip_l", "text_encoders"),
        ("clip_g", "text_encoders"),
        ("/clip/", "clip"),
        ("/unet/", "diffusion_models"),
        ("unet", "diffusion_models"),
        ("embedding", "embeddings"),
        ("/checkpoints/", "checkpoints"),
        ("checkpoint", "checkpoints"),
    ]
    for needle, folder in checks:
        if needle in low:
            return folder
    if low.endswith(".gguf"):
        return "diffusion_models"
    return default


def resolve_safe_model_path(directory: str, filename: str) -> Path:
    """Return an absolute Path guaranteed to stay inside MODELS_DIR."""
    norm_dir = normalize_model_directory(directory)
    safe_name = Path(filename.replace("\\", "/")).name
    if not safe_name or safe_name in (".", ".."):
        raise ValueError("Invalid filename")
    base = MODELS_DIR.resolve()
    target = (MODELS_DIR / norm_dir / safe_name).resolve()
    if base != target and base not in target.parents:
        raise ValueError("Path escapes ComfyUI models directory")
    return target


def find_installed_model(directory: str, filename: str) -> Optional[Path]:
    """Check if filename exists in the target model folder (or known ComfyUI sibling folders)."""
    safe_name = Path(filename.replace("\\", "/")).name
    if not safe_name:
        return None
    norm_dir = normalize_model_directory(directory)
    candidates = [MODELS_DIR / norm_dir / safe_name]
    top_dir = norm_dir.split("/")[0]
    for sibling in SIBLING_MODEL_DIRS.get(top_dir, []):
        candidates.append(MODELS_DIR / sibling / safe_name)

    for candidate in candidates:
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    return None

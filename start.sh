#!/bin/bash

# Default environment variables
export UPDATE_ON_START=${UPDATE_ON_START:-"false"}
export LOG_PATH=${LOG_PATH:-"/notebooks/backend.log"}
export USE_SAGE_ATTENTION=${USE_SAGE_ATTENTION:-"false"}
export COMFYUI_PASSWORD=${COMFYUI_PASSWORD-"password"}
export COMFYUI_AUTH_PROXY=${COMFYUI_AUTH_PROXY:-"true"}
export COMFYUI_INTERNAL_PORT=${COMFYUI_INTERNAL_PORT:-"8187"}
export HF_TOKEN=${HF_TOKEN:-""}
export CIVITAI_API_KEY=${CIVITAI_API_KEY:-""}
export COMFYUI_PUBLIC_URL=${COMFYUI_PUBLIC_URL:-""}
export JUPYTER_PUBLIC_URL=${JUPYTER_PUBLIC_URL:-""}

# Hugging Face client. HF_HOME lands on the persistent volume so the Xet chunk
# cache survives restarts.
export USE_HF_XET=${USE_HF_XET:-"true"}
export HF_HOME=${HF_HOME:-"/workspace/.cache/huggingface"}
export HF_XET_CHUNK_CACHE_SIZE_BYTES=${HF_XET_CHUNK_CACHE_SIZE_BYTES:-34359738368}
export HF_XET_HIGH_PERFORMANCE=${HF_XET_HIGH_PERFORMANCE:-"1"}
export HF_HUB_DISABLE_PROGRESS_BARS=${HF_HUB_DISABLE_PROGRESS_BARS:-"1"}

export TORCH_FORCE_WEIGHTS_ONLY_LOAD=1

# Preserve GPU device setting for ComfyUI while keeping Dashboard/Jupyter CPU-only
export COMFYUI_CUDA_VISIBLE_DEVICES=${CUDA_VISIBLE_DEVICES:-"0"}
export PYTORCH_CUDA_ALLOC_CONF=${PYTORCH_CUDA_ALLOC_CONF:-"max_split_size_mb:512"}
export CUDA_LAUNCH_BLOCKING=${CUDA_LAUNCH_BLOCKING:-"1"}

# Set strict error handling
set -e

SETUP_STATE_FILE="/workspace/logs/.setup_state"
COMFY_LOG_FILE="/workspace/logs/comfyui.log"

set_setup_state() {
    mkdir -p /workspace/logs
    echo "$1" > "$SETUP_STATE_FILE"
}

check_gpu() {
    local timeout=30
    local interval=2
    local elapsed=0

    while [ $elapsed -lt $timeout ]; do
        if nvidia-smi >/dev/null 2>&1; then
            echo "GPU detected and ready" | tee -a "$COMFY_LOG_FILE"
            return 0
        fi
        sleep $interval
        elapsed=$((elapsed + interval))
        echo "Waiting for GPU... ($elapsed/$timeout seconds)" | tee -a "$COMFY_LOG_FILE"
    done

    echo "WARNING: GPU not detected after $timeout seconds" | tee -a "$COMFY_LOG_FILE"
    return 1
}

reset_gpu() {
    echo "Resetting GPU state..." | tee -a "$COMFY_LOG_FILE"
    nvidia-smi --gpu-reset 2>/dev/null || true
    sleep 2
}

install_uv() {
    if ! command -v uv &>/dev/null; then
        echo "Installing uv package installer..." | tee -a "$COMFY_LOG_FILE"
        curl -LsSf https://astral.sh/uv/install.sh | sh
        export PATH="$HOME/.cargo/bin:$PATH"
    else
        echo "uv already installed, skipping..." | tee -a "$COMFY_LOG_FILE"
    fi
}

# Custom node requirements are installed one file at a time, so nothing checks
# that they agree with each other. rs-nodes caps transformers below 5, and
# transformers 4.x needs huggingface-hub below 1.0. Nodes that only ask for
# diffusers>=0.33 get the newest diffusers, and diffusers 0.40+ needs
# huggingface-hub 1.x. That mix breaks `import diffusers`, which takes down
# WanVideoWrapper, SeedVR2 and the MoMo model in Frame-Interpolation. So this
# installs one consistent set last.
reconcile_python_deps() {
    echo "Reconciling diffusers/transformers versions..." | tee -a "$COMFY_LOG_FILE"
    uv pip install --no-cache "diffusers==0.39.0" "transformers>=4.57.0,<5" 2>&1 | tee -a "$COMFY_LOG_FILE"
}

# Create necessary directories and initial log file
mkdir -p /workspace/logs
mkdir -p /workspace/ComfyUI
touch "$COMFY_LOG_FILE"
set_setup_state "installing"

# Clean up the log file to remove duplicate lines on restart
clean_log_file() {
    if [ -f "$COMFY_LOG_FILE" ] && [ -s "$COMFY_LOG_FILE" ]; then
        awk '!seen[$0]++' "$COMFY_LOG_FILE" > "${COMFY_LOG_FILE}.tmp"
        mv "${COMFY_LOG_FILE}.tmp" "$COMFY_LOG_FILE"
    fi
}
clean_log_file

# Start Dashboard early on port 8189 to monitor installation in real time
cd /notebooks
CUDA_VISIBLE_DEVICES="" python /notebooks/log_viewer.py > "$LOG_PATH" 2>&1 &
DASHBOARD_PID=$!
echo "Started ComfyUI v2.0 Dashboard on port 8189 (PID: $DASHBOARD_PID)" | tee -a "$COMFY_LOG_FILE"
cd /

# Start Nginx Auth Proxy on port 8188 -> internal ComfyUI on 127.0.0.1:8187
if [ "$COMFYUI_AUTH_PROXY" = "true" ] && command -v nginx >/dev/null 2>&1; then
    nginx -t >> "$COMFY_LOG_FILE" 2>&1 && nginx >> "$COMFY_LOG_FILE" 2>&1
    echo "Started Nginx Auth Proxy on port 8188 -> 127.0.0.1:$COMFYUI_INTERNAL_PORT" | tee -a "$COMFY_LOG_FILE"
fi

# Start JupyterLab early (CPU-only)
CUDA_VISIBLE_DEVICES="" jupyter lab --allow-root --no-browser --ip=0.0.0.0 --port=8888 --NotebookApp.token="" --NotebookApp.password="" --notebook-dir=/workspace >/workspace/logs/jupyter.log 2>&1 &
JUPYTER_PID=$!
echo "Started JupyterLab on port 8888 (PID: $JUPYTER_PID)" | tee -a "$COMFY_LOG_FILE"

install_uv

# Install ComfyUI and core custom nodes if not already present
if [ ! -e "/workspace/ComfyUI/main.py" ]; then
    echo "ComfyUI not found or incomplete, installing..." | tee -a "$COMFY_LOG_FILE"
    rm -rf /workspace/ComfyUI
    mkdir -p /workspace/logs
    touch "$COMFY_LOG_FILE"

    echo "Cloning ComfyUI..." | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/Comfy-Org/ComfyUI /workspace/ComfyUI 2>&1 | tee -a "$COMFY_LOG_FILE"

    cd /workspace/ComfyUI
    echo "Installing PyTorch dependencies..." | tee -a "$COMFY_LOG_FILE"
    uv pip install --no-cache torch==2.9.1 torchvision==0.24.1 torchaudio==2.9.1 --index-url https://download.pytorch.org/whl/cu130 2>&1 | tee -a "$COMFY_LOG_FILE"
    echo "Installing ComfyUI requirements..." | tee -a "$COMFY_LOG_FILE"
    uv pip install --no-cache -r requirements.txt 2>&1 | tee -a "$COMFY_LOG_FILE"

    echo "Pinning transformers to 5.3.0..." | tee -a "$COMFY_LOG_FILE"
    uv pip install --no-cache transformers==5.3.0 2>&1 | tee -a "$COMFY_LOG_FILE"

    # Install SageAttention 2.2.0 from prebuilt wheel (no compilation needed)
    echo "Installing SageAttention 2.2.0 from prebuilt wheel..." | tee -a "$COMFY_LOG_FILE"
    uv pip install https://huggingface.co/vjump21848/sageattention-pre-compiled-wheel/resolve/main/sageattention-2.2.0%2Bcu130-cp312-cp312-linux_x86_64.whl 2>&1 | tee -a "$COMFY_LOG_FILE"
    echo "SageAttention 2.2.0 installation complete" | tee -a "$COMFY_LOG_FILE"

    cd /workspace/ComfyUI

    # Create model directories (v2.0 starts clean — models are downloaded on-demand via Dashboard)
    mkdir -p /workspace/ComfyUI/models/{checkpoints,vae,unet,diffusion_models,text_encoders,loras,upscale_models,clip,controlnet,clip_vision,ipadapter,style_models,embeddings,audio_encoders,latent_upscale_models,model_patches}
    mkdir -p /workspace/ComfyUI/custom_nodes
    mkdir -p /workspace/ComfyUI/input
    mkdir -p /workspace/ComfyUI/output

    cd /workspace/ComfyUI/custom_nodes

    echo "Cloning custom nodes..." | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/ltdrdata/ComfyUI-Manager.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh ComfyUI-Manager | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/cubiq/ComfyUI_essentials.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh ComfyUI_essentials | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/Kosinkadink/ComfyUI-VideoHelperSuite.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh ComfyUI-VideoHelperSuite | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/Acly/comfyui-inpaint-nodes.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh comfyui-inpaint-nodes | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/kijai/ComfyUI-KJNodes.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh ComfyUI-KJNodes | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/city96/ComfyUI-GGUF.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh ComfyUI-GGUF | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/rgthree/rgthree-comfy.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh rgthree-comfy | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/justUmen/Bjornulf_custom_nodes.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh Bjornulf_custom_nodes | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/pythongosssss/ComfyUI-Custom-Scripts.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh ComfyUI-Custom-Scripts | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/Fannovel16/ComfyUI-Frame-Interpolation.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh ComfyUI-Frame-Interpolation | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/numz/ComfyUI-SeedVR2_VideoUpscaler.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh ComfyUI-SeedVR2_VideoUpscaler | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/kijai/ComfyUI-WanVideoWrapper.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh ComfyUI-WanVideoWrapper | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/chflame163/ComfyUI_LayerStyle.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh ComfyUI_LayerStyle | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/kijai/ComfyUI-MelBandRoFormer.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh ComfyUI-MelBandRoFormer | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/kijai/ComfyUI-segment-anything-2.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh ComfyUI-segment-anything-2 | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/theUpsider/ComfyUI-Logic.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh ComfyUI-Logic | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/ltdrdata/was-node-suite-comfyui.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh was-node-suite-comfyui | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/ClownsharkBatwing/RES4LYF.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh RES4LYF | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/MadiatorLabs/ComfyUI-RunpodDirect.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh ComfyUI-RunpodDirect | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/evanspearman/ComfyMath.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh ComfyMath | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/richservo/rs-nodes.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh rs-nodes | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/xmarre/ComfyUI-Spectrum-MiniMax-H3.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh ComfyUI-Spectrum-MiniMax-H3 | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/thaakeno/ComfyUI-MiniMax-H3-Studio.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh ComfyUI-MiniMax-H3-Studio | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/LBH-123-AI/Comfyui_Minimax_h3_latent_Upscaler.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh Comfyui_Minimax_h3_latent_Upscaler | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/Adudeguyman/ComfyUI-H3-AudioRefine.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh ComfyUI-H3-AudioRefine | tee -a "$COMFY_LOG_FILE"
    git clone --depth=1 https://github.com/Ltamann/ComfyUI-H3-Motion-Context-Auto-Chain-addon.git 2>&1 | tee -a "$COMFY_LOG_FILE" && du -sh ComfyUI-H3-Motion-Context-Auto-Chain-addon | tee -a "$COMFY_LOG_FILE"

    echo "Total size of custom nodes:" | tee -a "$COMFY_LOG_FILE" && du -sh . | tee -a "$COMFY_LOG_FILE"

    echo "Installing custom node requirements..." | tee -a "$COMFY_LOG_FILE"
    find . -name "requirements.txt" -exec uv pip install --no-cache -r {} \; 2>&1 | tee -a "$COMFY_LOG_FILE"
    reconcile_python_deps

    mkdir -p /workspace/ComfyUI/user/default/ComfyUI-Manager
    wget https://gist.githubusercontent.com/vjumpkung/b2993de3524b786673552f7de7490b08/raw/b7ae0b4fe0dad5c930ee290f600202f5a6c70fa8/uv_enabled_config.ini -O /workspace/ComfyUI/user/default/ComfyUI-Manager/config.ini 2>&1 | tee -a "$COMFY_LOG_FILE"

    cd /workspace
else
    echo "ComfyUI already exists, skipping clone" | tee -a "$COMFY_LOG_FILE"
    mkdir -p /workspace/ComfyUI/models/{checkpoints,vae,unet,diffusion_models,text_encoders,loras,upscale_models,clip,controlnet,clip_vision,ipadapter,style_models,embeddings,audio_encoders,latent_upscale_models,model_patches}
    mkdir -p /workspace/ComfyUI/custom_nodes
    mkdir -p /workspace/ComfyUI/input
    mkdir -p /workspace/ComfyUI/output

    cd /workspace/ComfyUI
    echo "Installing PyTorch dependencies..." | tee -a "$COMFY_LOG_FILE"
    uv pip install --no-cache torch==2.9.1 torchvision==0.24.1 torchaudio==2.9.1 --index-url https://download.pytorch.org/whl/cu130 2>&1 | tee -a "$COMFY_LOG_FILE"
    echo "Installing ComfyUI requirements..." | tee -a "$COMFY_LOG_FILE"
    uv pip install --no-cache -r requirements.txt 2>&1 | tee -a "$COMFY_LOG_FILE"

    echo "Ensuring transformers is pinned to 5.3.0..." | tee -a "$COMFY_LOG_FILE"
    uv pip install --no-cache transformers==5.3.0 2>&1 | tee -a "$COMFY_LOG_FILE"

    echo "Installing SageAttention 2.2.0 from prebuilt wheel..." | tee -a "$COMFY_LOG_FILE"
    uv pip install https://huggingface.co/vjump21848/sageattention-pre-compiled-wheel/resolve/main/sageattention-2.2.0%2Bcu130-cp312-cp312-linux_x86_64.whl 2>&1 | tee -a "$COMFY_LOG_FILE"
    echo "SageAttention 2.2.0 installation complete" | tee -a "$COMFY_LOG_FILE"

    cd /workspace/ComfyUI/custom_nodes
    echo "Installing custom node requirements..." | tee -a "$COMFY_LOG_FILE"
    find . -name "requirements.txt" -exec uv pip install --no-cache -r {} \; 2>&1 | tee -a "$COMFY_LOG_FILE"
    reconcile_python_deps
fi

# Initialize GPU
echo "Initializing GPU..." | tee -a "$COMFY_LOG_FILE"
if ! check_gpu; then
    echo "WARNING: GPU initialization failed. Services may not function properly." | tee -a "$COMFY_LOG_FILE"
else
    reset_gpu
fi

# Mark setup complete and hand off ComfyUI startup to Dashboard process supervisor
set_setup_state "ready"
echo "Setup complete. Starting ComfyUI via Dashboard supervisor..." | tee -a "$COMFY_LOG_FILE"

# Wait briefly for Dashboard API to be ready, then trigger ComfyUI start
for i in $(seq 1 30); do
    if curl -sf http://127.0.0.1:8189/api/health >/dev/null 2>&1; then
        curl -sf -X POST http://127.0.0.1:8189/api/comfyui/start >/dev/null 2>&1 || true
        break
    fi
    sleep 1
done

# Keep container alive as long as Dashboard or Jupyter is running
wait $DASHBOARD_PID $JUPYTER_PID

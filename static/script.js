const BOOT = window.__APP_BOOT__ || {
  proxyUrl: "http://localhost:8188",
  jupyterUrl: "http://localhost:8888",
  isRunpod: false,
  modelDirectories: [],
  envStatus: {},
};

const state = {
  view: "templates",
  // Templates
  templates: [],
  customPacks: [],
  editingPackId: null,
  categories: [],
  activeCategory: "all",
  searchQuery: "",
  sortBy: "popular",
  visibleLimit: 48,
  selectedTemplates: new Set(),
  resolvedPlan: null,
  selectedFileIds: new Set(),
  dockDrawerOpen: false,
  modalTemplate: null,
  modalResolved: null,
  warnTemplateName: null,
  warnMissingFiles: [],
  // Downloaders
  civitaiData: null,
  hfData: null,
  hfSelectedPaths: new Set(),
  hfFolderOverrides: {},
  // Comfy Registry
  registryNodes: [],
  registryQuery: "",
  registryMode: "pack",
  registrySort: "downloads",
  registryPage: 1,
  registryTotalPages: 1,
  registryTotal: 0,
  registryLoaded: false,
  nodeJobs: [],
  // Queue
  jobs: [],
  // Library
  libraryModels: null,
  libraryNodes: [],
  librarySearch: "",
  // Logs
  logs: [],
  logLevel: "all",
  logSearch: "",
  autoScroll: true,
  // System
  comfyStatus: null,
  envStatus: BOOT.envStatus || {},
  ws: null,
  wsReconnectAttempt: 0,
};

const $ = (id) => document.getElementById(id);

/* ==================== FORMATTERS & HELPERS ==================== */
function formatBytes(bytes) {
  if (!bytes || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  let val = bytes;
  while (val >= 1024 && i < units.length - 1) {
    val /= 1024;
    i++;
  }
  return `${val >= 100 || i === 0 ? val.toFixed(0) : val.toFixed(val >= 10 ? 1 : 2)} ${units[i]}`;
}

function formatSpeed(bps) {
  if (!bps || bps <= 0) return "";
  return `${formatBytes(bps)}/s`;
}

function formatEta(seconds) {
  if (seconds === null || seconds === undefined || seconds < 0) return "";
  if (seconds < 60) return `${seconds}s`;
  const m = Math.floor(seconds / 60);
  const s = seconds % 60;
  if (m < 60) return `${m}m ${String(s).padStart(2, "0")}s`;
  const h = Math.floor(m / 60);
  return `${h}h ${m % 60}m`;
}

function formatCompactNum(num) {
  if (!num || num <= 0) return "0";
  if (num >= 1_000_000) return `${(num / 1_000_000).toFixed(1)}M`;
  if (num >= 1_000) return `${(num / 1_000).toFixed(1)}K`;
  return String(num);
}

function buildComfyTemplateUrl(templateName) {
  const base = (BOOT.proxyUrl || "http://localhost:8188").replace(/\/+$/, "");
  const tpl = state.templates.find((t) => t.name === templateName);
  if (tpl?.isPreset) {
    return base;
  }
  return `${base}/?template=${encodeURIComponent(templateName)}`;
}

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function populateDirectorySelect(selectEl, selectedValue = "loras") {
  const dirs = BOOT.modelDirectories || [];
  selectEl.innerHTML = dirs
    .map(
      (d) =>
        `<option value="${escapeHtml(d.id)}" ${d.id === selectedValue ? "selected" : ""}>models/${escapeHtml(d.id)} (${escapeHtml(d.label)})</option>`
    )
    .join("");
  if (selectedValue && !dirs.some((d) => d.id === selectedValue)) {
    const opt = document.createElement("option");
    opt.value = selectedValue;
    opt.textContent = `models/${selectedValue}`;
    opt.selected = true;
    selectEl.prepend(opt);
  }
}

function toast(message, variant = "default") {
  const stack = $("toast-stack");
  const el = document.createElement("div");
  el.className = `toast ${variant}`;
  el.textContent = message;
  stack.appendChild(el);
  setTimeout(() => {
    el.style.opacity = "0";
    el.style.transition = "opacity 0.2s ease";
    setTimeout(() => el.remove(), 220);
  }, 3800);
}

async function apiFetch(url, options = {}) {
  const resp = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const text = await resp.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = { detail: text };
  }
  if (!resp.ok) {
    throw new Error(data?.detail || `Request failed (${resp.status})`);
  }
  return data;
}

/* ==================== NAVIGATION ==================== */
function switchView(viewName) {
  state.view = viewName;
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === viewName);
  });
  document.querySelectorAll(".view").forEach((sec) => {
    sec.classList.toggle("active", sec.id === `view-${viewName}`);
  });

  // Only show the template multi-select dock on the Templates view
  const dock = $("selection-dock");
  if (dock) {
    dock.hidden = viewName !== "templates" || state.selectedTemplates.size === 0;
  }

  if (viewName === "library") {
    loadLibrary();
  } else if (viewName === "registry" && !state.registryLoaded) {
    loadRegistryNodes();
  } else if (viewName === "logs" && state.autoScroll) {
    scrollTerminalToBottom();
  }
}

/* ==================== SYSTEM TELEMETRY & COMFYUI CONTROL ==================== */
function renderComfyStatus(status) {
  if (!status) return;
  state.comfyStatus = status;

  const pill = $("comfy-status-pill");
  const text = $("comfy-status-text");
  const sageToggle = $("toggle-sage-attention");

  pill.className = "status-pill";
  let label = "ComfyUI Stopped";

  switch (status.state) {
    case "running":
      pill.classList.add("is-running");
      label = `ComfyUI Running :${status.port || 8188}`;
      break;
    case "starting":
      pill.classList.add("is-starting");
      label = "ComfyUI Starting...";
      break;
    case "restarting":
      pill.classList.add("is-restarting");
      label = "Restarting ComfyUI...";
      break;
    case "installing":
      pill.classList.add("is-installing");
      label = "Installing Environment...";
      break;
    case "error":
      pill.classList.add("is-error");
      label = "ComfyUI Error";
      break;
    default:
      label = "ComfyUI Stopped";
  }

  text.textContent = label;
  pill.title = status.lastError || label;
  if (sageToggle) {
    sageToggle.checked = Boolean(status.useSageAttention);
  }
}

function hasCivitaiAuth() {
  return Boolean(($("civitai-key")?.value || "").trim() || state.envStatus?.hasCivitaiKey);
}

function updateCivitaiDownloadGuards() {
  const ready = hasCivitaiAuth();
  const directBtn = $("btn-civitai-direct");
  if (directBtn) {
    directBtn.disabled = !ready;
    directBtn.title = ready ? "" : "กรุณาใส่ Civitai API Key ก่อนดาวน์โหลด";
  }
  const noteEl = $("civitai-key-note");
  if (noteEl) {
    if (state.envStatus?.hasCivitaiKey && !($("civitai-key")?.value || "").trim()) {
      noteEl.textContent = "(ENV SET)";
      noteEl.className = "label-note success";
    } else {
      noteEl.textContent = "(จำเป็น)";
      noteEl.className = "label-note accent";
    }
  }
  document.querySelectorAll("[data-civitai-dl]").forEach((btn) => {
    btn.disabled = !ready;
    btn.title = ready ? "" : "กรุณาใส่ Civitai API Key ก่อนดาวน์โหลด";
    if (!ready) {
      btn.textContent = "ต้องใส่ API Key";
    } else {
      btn.textContent = btn.dataset.installed === "1" ? "Re-download" : "Download";
    }
  });
}

function renderEnvStatus(env) {
  if (!env) return;
  state.envStatus = env;
  const hfEl = $("env-hf-status");
  const civEl = $("env-civitai-status");
  const xetEl = $("env-xet-status");

  if (hfEl) {
    hfEl.textContent = env.hasHfToken ? "ENV SET" : "NONE";
    hfEl.className = `mono ${env.hasHfToken ? "success" : "muted"}`;
  }
  if (civEl) {
    civEl.textContent = env.hasCivitaiKey ? "ENV SET" : "NONE";
    civEl.className = `mono ${env.hasCivitaiKey ? "success" : "muted"}`;
  }
  if (xetEl) {
    xetEl.textContent = env.useHfXet ? "ON" : "OFF";
    xetEl.className = `mono ${env.useHfXet ? "accent" : "muted"}`;
  }
  updateCivitaiDownloadGuards();
}

function meterLevelClass(percent, warnAt = 75, critAt = 90) {
  if (percent >= critAt) return "crit";
  if (percent >= warnAt) return "warn";
  return "";
}

function renderTelemetry(data) {
  if (!data) return;

  // CPU
  if (data.cpu) {
    const cpuPct = Number(data.cpu.percent || 0);
    const cpuCls = meterLevelClass(cpuPct);
    const topCpu = $("cpu-text");
    const topCpuBar = $("cpu-bar");
    if (topCpu) topCpu.textContent = `${Math.round(cpuPct)}%`;
    if (topCpuBar) {
      topCpuBar.style.width = `${Math.min(100, cpuPct)}%`;
      topCpuBar.className = `micro-bar-fill ${cpuCls}`;
    }
  }

  // RAM
  if (data.ram && data.ram.totalBytes > 0) {
    const usedGb = data.ram.usedBytes / 1024 ** 3;
    const totalGb = data.ram.totalBytes / 1024 ** 3;
    const ramPct = Number(data.ram.percent || 0);
    const ramCls = meterLevelClass(ramPct, 80, 92);

    const topRam = $("ram-text");
    const topRamBar = $("ram-bar");
    if (topRam) topRam.textContent = `${usedGb.toFixed(1)}/${totalGb.toFixed(0)}G`;
    if (topRamBar) {
      topRamBar.style.width = `${Math.min(100, ramPct)}%`;
      topRamBar.className = `micro-bar-fill ${ramCls}`;
    }
  }

  // GPU & VRAM
  const gpuText = $("gpu-text");
  const gpuBar = $("gpu-bar");
  if (data.gpu) {
    const usedGb = data.gpu.memoryUsedMb / 1024;
    const totalGb = data.gpu.memoryTotalMb / 1024;
    const vramPct = Number(data.gpu.memoryPercent || 0);
    const gpuUtil = Number(data.gpu.utilization || 0);
    const temp = data.gpu.temperature;
    const vramCls = meterLevelClass(vramPct, 80, 92);

    if (gpuText) {
      gpuText.textContent = `${gpuUtil}% · ${usedGb.toFixed(1)}/${totalGb.toFixed(0)}G`;
      gpuText.title = `${data.gpu.name}${temp ? ` · ${temp}°C` : ""}`;
    }
    if (gpuBar) {
      gpuBar.style.width = `${Math.min(100, vramPct)}%`;
      gpuBar.className = `micro-bar-fill ${vramCls}`;
    }
  } else {
    if (gpuText) gpuText.textContent = "N/A";
    if (gpuBar) gpuBar.style.width = "0%";
  }

  // DISK
  if (data.disk && data.disk.totalBytes > 0) {
    const freeGb = data.disk.freeBytes / 1024 ** 3;
    const diskPct = Number(data.disk.percent || 0);
    const diskCls = freeGb < 10 ? "crit" : freeGb < 30 ? "warn" : "";

    const diskText = $("disk-text");
    const diskBar = $("disk-bar");
    if (diskText) diskText.textContent = `${formatBytes(data.disk.freeBytes)}`;
    if (diskBar) {
      diskBar.style.width = `${Math.min(100, diskPct)}%`;
      diskBar.className = `micro-bar-fill ${diskCls}`;
    }
  }
}

async function pollSystem() {
  try {
    const data = await apiFetch("/api/system");
    renderComfyStatus(data.comfyui);
    renderEnvStatus(data.env);
    renderTelemetry(data);
  } catch (err) {
    console.warn("Telemetry poll failed:", err);
  }
}

async function runComfyAction(action) {
  const useSage = $("toggle-sage-attention")?.checked;
  const restartBtn = $("btn-restart-comfyui");
  restartBtn.disabled = true;
  $("comfy-popover").hidden = true;
  try {
    const body = action === "stop" ? undefined : JSON.stringify({ use_sage_attention: useSage });
    const status = await apiFetch(`/api/comfyui/${action}`, { method: "POST", body });
    renderComfyStatus(status);
    const msgs = {
      restart: "กำลัง Restart ComfyUI...",
      start: "กำลัง Start ComfyUI...",
      stop: "หยุด ComfyUI เรียบร้อยแล้ว",
    };
    toast(msgs[action] || "อัปเดตสถานะ ComfyUI แล้ว", "accent");
  } catch (err) {
    toast(`ComfyUI ${action} ล้มเหลว: ${err.message}`, "error");
  } finally {
    restartBtn.disabled = false;
  }
}

const CUSTOM_PACKS_STORAGE_KEY = "comfy_custom_model_packs_v1";

function loadCustomPacksFromStorage() {
  try {
    const raw = localStorage.getItem(CUSTOM_PACKS_STORAGE_KEY);
    const parsed = raw ? JSON.parse(raw) : [];
    if (Array.isArray(parsed)) {
      state.customPacks = parsed.filter((p) => p && p.id && p.title && Array.isArray(p.files));
      return;
    }
  } catch (err) {
    console.warn("Failed reading custom packs from localStorage:", err);
  }
  state.customPacks = [];
}

function saveCustomPacksToStorage() {
  try {
    localStorage.setItem(CUSTOM_PACKS_STORAGE_KEY, JSON.stringify(state.customPacks));
  } catch (err) {
    toast("ไม่สามารถบันทึกลงเบราว์เซอร์ได้ (พื้นที่ localStorage เต็ม)", "error");
  }
}

function normalizeHfUrlClient(rawUrl) {
  const cleaned = (rawUrl || "").trim();
  if (!cleaned) return "";
  try {
    const u = new URL(cleaned);
    const host = (u.hostname || "").toLowerCase();
    if (host === "huggingface.co" || host === "hf.co") {
      u.pathname = u.pathname.replace(/\/blob\//, "/resolve/");
      u.search = "";
      return u.toString();
    }
    return cleaned;
  } catch {
    return cleaned;
  }
}

function extractFilenameFromUrl(url) {
  try {
    const u = new URL(url);
    const parts = u.pathname.split("/").filter(Boolean);
    return decodeURIComponent(parts[parts.length - 1] || "");
  } catch {
    const parts = String(url || "").split("/").filter(Boolean);
    return parts[parts.length - 1] || "";
  }
}

function suggestModelDirectoryClient(pathOrUrl, fallback = "checkpoints") {
  const low = String(pathOrUrl || "").toLowerCase();
  const checks = [
    ["latent_upscale", "latent_upscale_models"],
    ["audio_encoder", "audio_encoders"],
    ["clip_vision", "clip_vision"],
    ["text_encoder", "text_encoders"],
    ["diffusion_model", "diffusion_models"],
    ["model_patch", "model_patches"],
    ["upscale", "upscale_models"],
    ["esrgan", "upscale_models"],
    ["ultrasharp", "upscale_models"],
    ["controlnet", "controlnet"],
    ["ipadapter", "ipadapter"],
    ["ip-adapter", "ipadapter"],
    ["style_model", "style_models"],
    ["/loras/", "loras"],
    ["lora", "loras"],
    ["/vae/", "vae"],
    ["_vae", "vae"],
    ["-vae", "vae"],
    ["ae.safetensors", "vae"],
    ["t5xxl", "text_encoders"],
    ["umt5", "text_encoders"],
    ["qwen_2.5", "text_encoders"],
    ["qwen_3_", "text_encoders"],
    ["clip_l", "text_encoders"],
    ["clip_g", "text_encoders"],
    ["/clip/", "clip"],
    ["/unet/", "diffusion_models"],
    ["unet", "diffusion_models"],
    ["embedding", "embeddings"],
    ["/checkpoints/", "checkpoints"],
    ["checkpoint", "checkpoints"],
  ];
  for (const [needle, folder] of checks) {
    if (low.includes(needle)) return folder;
  }
  if (low.endsWith(".gguf")) return "diffusion_models";
  return fallback;
}

function isCustomPackName(name) {
  return String(name || "").startsWith("custom:");
}

function getCustomPackByName(name) {
  const id = String(name || "").replace(/^custom:/, "");
  return state.customPacks.find((p) => p.id === id) || null;
}

function isModelInstalledOnDisk(directory, filename) {
  const cats = state.libraryModels?.categories || {};
  const targetName = String(filename || "").toLowerCase();
  if (!targetName) return false;

  const siblings = {
    diffusion_models: ["diffusion_models", "unet"],
    unet: ["unet", "diffusion_models"],
    text_encoders: ["text_encoders", "clip"],
    clip: ["clip", "text_encoders"],
  };
  const topDir = String(directory || "").split("/")[0];
  const dirsToCheck = siblings[topDir] || [topDir];
  for (const d of dirsToCheck) {
    const items = cats[d] || [];
    if (items.some((m) => (m.name || "").toLowerCase() === targetName)) {
      return true;
    }
  }
  return false;
}

function customPackToTemplateObj(pack) {
  const uniqueFolders = Array.from(new Set((pack.files || []).map((f) => f.directory).filter(Boolean)));
  return {
    name: `custom:${pack.id}`,
    customPackId: pack.id,
    isCustom: true,
    title: pack.title,
    description: pack.description || `ชุดโมเดลส่วนตัว (${pack.files.length} ไฟล์จาก Hugging Face)`,
    categoryId: "custom-packs",
    categoryTitle: "My Pack",
    categoryGroup: "Custom",
    type: "custom",
    tags: uniqueFolders,
    models: uniqueFolders.map((f) => `models/${f}`),
    sizeBytes: 0,
    usage: 999999,
    date: pack.updatedAt || pack.createdAt || "",
    files: pack.files || [],
  };
}

function createCustomPackRowEl(url = "", directory = "checkpoints") {
  const row = document.createElement("div");
  row.className = "cp-row";
  const dirs = BOOT.modelDirectories || [];
  const optionsHtml = dirs
    .map(
      (d) =>
        `<option value="${escapeHtml(d.id)}" ${d.id === directory ? "selected" : ""}>models/${escapeHtml(d.id)} (${escapeHtml(d.label)})</option>`
    )
    .join("");

  row.innerHTML = `
    <input type="url" class="cp-url-input" value="${escapeHtml(url)}" placeholder="https://huggingface.co/org/repo/resolve/main/model.safetensors" required />
    <select class="cp-dir-select" aria-label="Destination folder">${optionsHtml}</select>
    <button type="button" class="cp-row-remove" title="ลบแถวนี้">✕</button>
  `;

  const urlInput = row.querySelector(".cp-url-input");
  const dirSelect = row.querySelector(".cp-dir-select");
  let userChangedDir = Boolean(url);
  dirSelect.addEventListener("change", () => {
    userChangedDir = true;
  });
  urlInput.addEventListener("input", () => {
    if (!userChangedDir && urlInput.value.trim()) {
      const suggested = suggestModelDirectoryClient(urlInput.value.trim(), dirSelect.value);
      if (Array.from(dirSelect.options).some((o) => o.value === suggested)) {
        dirSelect.value = suggested;
      }
    }
  });
  row.querySelector(".cp-row-remove").addEventListener("click", () => {
    const list = $("cp-rows-list");
    if (list.children.length > 1) {
      row.remove();
    } else {
      urlInput.value = "";
    }
  });
  return row;
}

function openCustomPackModal(packId = null) {
  const existing = packId ? state.customPacks.find((p) => p.id === packId) : null;
  state.editingPackId = existing ? existing.id : null;

  $("custom-pack-modal-title").textContent = existing
    ? "แก้ไขชุดโมเดลของตัวเอง"
    : "สร้างชุดโมเดลของตัวเอง";
  $("cp-title").value = existing ? existing.title : "";
  $("cp-desc").value = existing ? existing.description || "" : "";
  $("cp-error").hidden = true;
  $("btn-cp-delete").hidden = !existing;
  $("btn-cp-save").textContent = existing ? "บันทึกการแก้ไข" : "บันทึกชุดโมเดล";

  const rowsWrap = $("cp-rows-list");
  rowsWrap.innerHTML = "";
  if (existing && existing.files?.length) {
    for (const f of existing.files) {
      rowsWrap.appendChild(createCustomPackRowEl(f.url, f.directory));
    }
  } else {
    rowsWrap.appendChild(createCustomPackRowEl("", "diffusion_models"));
  }

  $("custom-pack-modal").hidden = false;
  setTimeout(() => $("cp-title").focus(), 40);
}

function handleSaveCustomPack(e) {
  e.preventDefault();
  const title = $("cp-title").value.trim();
  const description = $("cp-desc").value.trim();
  const errEl = $("cp-error");
  errEl.hidden = true;

  if (!title) {
    errEl.textContent = "กรุณาตั้งชื่อชุดโมเดลครับ";
    errEl.hidden = false;
    return;
  }

  const rows = Array.from($("cp-rows-list").querySelectorAll(".cp-row"));
  const files = [];
  const seen = new Set();

  for (const row of rows) {
    const rawUrl = row.querySelector(".cp-url-input").value.trim();
    const dir = row.querySelector(".cp-dir-select").value;
    if (!rawUrl) continue;

    let parsed;
    try {
      parsed = new URL(rawUrl);
    } catch {
      errEl.textContent = `ลิงก์ไม่ถูกต้อง: ${rawUrl}`;
      errEl.hidden = false;
      return;
    }

    const host = (parsed.hostname || "").toLowerCase();
    if (host !== "huggingface.co" && host !== "hf.co") {
      errEl.textContent = `กรุณาใส่ลิงก์จาก huggingface.co หรือ hf.co เท่านั้น (${rawUrl})`;
      errEl.hidden = false;
      return;
    }

    const normalizedUrl = normalizeHfUrlClient(rawUrl);
    const filename = extractFilenameFromUrl(normalizedUrl);
    if (!filename || !filename.includes(".")) {
      errEl.textContent = `ลิงก์ต้องชี้ไปที่ไฟล์โมเดลโดยตรง เช่น .../resolve/main/model.safetensors (${rawUrl})`;
      errEl.hidden = false;
      return;
    }

    const key = `${dir}/${filename.toLowerCase()}`;
    if (seen.has(key)) continue;
    seen.add(key);

    files.push({
      name: filename,
      url: normalizedUrl,
      directory: dir,
    });
  }

  if (!files.length) {
    errEl.textContent = "กรุณาเพิ่มลิงก์โมเดลจาก Hugging Face อย่างน้อย 1 ไฟล์ครับ";
    errEl.hidden = false;
    return;
  }

  const now = new Date().toISOString().slice(0, 10);
  if (state.editingPackId) {
    const idx = state.customPacks.findIndex((p) => p.id === state.editingPackId);
    if (idx >= 0) {
      state.customPacks[idx] = {
        ...state.customPacks[idx],
        title,
        description,
        files,
        updatedAt: now,
      };
    }
    toast(`อัปเดตชุดโมเดล "${title}" แล้ว (${files.length} ไฟล์)`, "success");
  } else {
    const id = `pack_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;
    state.customPacks.unshift({
      id,
      title,
      description,
      files,
      createdAt: now,
      updatedAt: now,
    });
    toast(`สร้างชุดโมเดล "${title}" แล้ว (${files.length} ไฟล์) — บันทึกในเบราว์เซอร์เรียบร้อย`, "success");
  }

  saveCustomPacksToStorage();
  $("custom-pack-modal").hidden = true;
  renderCategories();
  renderTemplateGrid();
  if (state.selectedTemplates.size > 0) {
    updateSelectionDock();
  }
}

/* ==================== WORKFLOW TEMPLATES ==================== */
async function loadTemplates(forceRefresh = false) {
  const grid = $("template-grid");
  grid.innerHTML = Array.from({ length: 8 }, () => `<div class="skeleton-card"></div>`).join("");

  try {
    const data = await apiFetch(`/api/templates${forceRefresh ? "?refresh=true" : ""}`);
    state.templates = data.templates || [];
    state.categories = data.categories || [];
    $("nav-count-templates").textContent = String(state.templates.length);
    renderCategories();
    renderTemplateGrid();
    if (forceRefresh) {
      toast(`ซิงก์ Official Templates สำเร็จ (${state.templates.length} รายการ)`, "success");
    }
  } catch (err) {
    grid.innerHTML = `<div class="empty-state"><strong>โหลดรายการ Official Templates ไม่สำเร็จ</strong><span>${escapeHtml(err.message)}</span></div>`;
  }
}

function renderCategories() {
  const wrap = $("template-categories");
  const customCount = state.customPacks.length;
  const totalAll = state.templates.length + customCount;
  const allBtn = `<button type="button" class="cat-pill ${state.activeCategory === "all" ? "active" : ""}" data-cat="all">All <span class="count mono">${totalAll}</span></button>`;
  const customBtn =
    customCount > 0
      ? `<button type="button" class="cat-pill ${state.activeCategory === "custom-packs" ? "active" : ""}" data-cat="custom-packs">My Packs <span class="count mono">${customCount}</span></button>`
      : "";
  const catBtns = state.categories
    .map(
      (c) =>
        `<button type="button" class="cat-pill ${state.activeCategory === c.id ? "active" : ""}" data-cat="${escapeHtml(c.id)}">${escapeHtml(c.title)} <span class="count mono">${c.count}</span></button>`
    )
    .join("");
  wrap.innerHTML = allBtn + customBtn + catBtns;
  $("nav-count-templates").textContent = String(totalAll);
}

function getFilteredTemplates() {
  const q = state.searchQuery.trim().toLowerCase();
  const customAsTemplates = state.customPacks.map(customPackToTemplateObj);

  const filterList = (sourceList) =>
    sourceList.filter((t) => {
      if (state.activeCategory !== "all" && t.categoryId !== state.activeCategory) {
        return false;
      }
      if (!q) return true;
      const fileNames = (t.files || []).map((f) => `${f.name} ${f.directory}`).join(" ");
      const hay = `${t.title} ${t.name} ${t.description} ${(t.tags || []).join(" ")} ${(t.models || []).join(" ")} ${fileNames}`.toLowerCase();
      return hay.includes(q);
    });

  const filteredCustom = filterList(customAsTemplates);
  const pinnedOfficial = filterList(state.templates.filter((t) => t.pinned));
  const regularOfficial = filterList(state.templates.filter((t) => !t.pinned));

  switch (state.sortBy) {
    case "newest":
      regularOfficial.sort((a, b) => (b.date || "").localeCompare(a.date || ""));
      break;
    case "size_asc":
      regularOfficial.sort((a, b) => (a.sizeBytes || 0) - (b.sizeBytes || 0));
      break;
    case "size_desc":
      regularOfficial.sort((a, b) => (b.sizeBytes || 0) - (a.sizeBytes || 0));
      break;
    case "name":
      regularOfficial.sort((a, b) => a.title.localeCompare(b.title));
      break;
    default:
      regularOfficial.sort((a, b) => (b.usage || 0) - (a.usage || 0));
  }
  return [...pinnedOfficial, ...filteredCustom, ...regularOfficial];
}

function renderTemplateGrid() {
  const grid = $("template-grid");
  const filtered = getFilteredTemplates();
  $("template-result-count").textContent = `${filtered.length} workflows`;

  const createCardHtml = `
    <article class="tpl-card tpl-card-create" id="card-create-custom-pack" role="button" tabindex="0" title="สร้างชุดโมเดลจากลิงก์ Hugging Face เก็บไว้ในเบราว์เซอร์">
      <div class="create-plus-circle" aria-hidden="true">
        <svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><path d="M12 5v14" /><path d="M5 12h14" /></svg>
      </div>
      <h3 class="create-card-title">สร้างชุดโมเดลเอง</h3>
      <p class="create-card-desc">รวมลิงก์ Hugging Face ไว้กดโหลดซ้ำ</p>
    </article>
  `;

  if (!filtered.length) {
    grid.innerHTML =
      createCardHtml +
      `<div class="empty-state" style="grid-column: 2/-1;"><strong>ไม่พบ Workflow ที่ตรงกับคำค้นหา</strong><span>ลองค้นหาด้วยชื่อโมเดล เช่น Flux, Wan, LTX, Qwen, Z-Image หรือสร้างชุดโมเดลของตัวเอง</span></div>`;
    $("template-load-more-wrap").hidden = true;
    return;
  }

  const slice = filtered.slice(0, state.visibleLimit);
  const cardsHtml = slice
    .map((tpl) => {
      const isSelected = state.selectedTemplates.has(tpl.name);

      if (tpl.isCustom) {
        const fileCount = (tpl.files || []).length;
        const folderPills = (tpl.tags || [])
          .slice(0, 3)
          .map((f) => `<span class="tag-pill mono">${escapeHtml(f)}</span>`)
          .join("");
        return `
          <article class="tpl-card is-custom-pack ${isSelected ? "selected" : ""}" data-tpl="${escapeHtml(tpl.name)}">
            <div class="tpl-thumb">
              <div class="tpl-custom-cover">
                <div class="tpl-custom-cover-count mono">${fileCount}</div>
                <div class="tpl-custom-cover-label mono">HF MODEL${fileCount > 1 ? "S" : ""}</div>
                <div class="tpl-custom-cover-folders">${folderPills}</div>
              </div>
              <span class="tpl-cat-badge" style="border-color: var(--accent-border); color: var(--accent-bright);">My Pack</span>
              <span class="tpl-check" aria-hidden="true">
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12" /></svg>
              </span>
              <span class="tpl-size-badge mono">${fileCount} file${fileCount > 1 ? "s" : ""}</span>
            </div>
            <div class="tpl-body">
              <h3 class="tpl-title" title="${escapeHtml(tpl.title)}">${escapeHtml(tpl.title)}</h3>
              <p class="tpl-desc">${escapeHtml(tpl.description)}</p>
              <div class="tpl-foot">
                <div class="tpl-tags"><span class="tag-pill accent">Browser Saved</span></div>
                <div class="tpl-card-actions">
                  <button type="button" class="tpl-inspect-btn" data-edit-pack="${escapeHtml(tpl.customPackId)}" title="แก้ไขชุดโมเดลนี้">Edit</button>
                  <button type="button" class="tpl-inspect-btn" data-inspect-tpl="${escapeHtml(tpl.name)}" title="ดูรายชื่อไฟล์และดาวน์โหลด">Files</button>
                  <button type="button" class="tpl-delete-btn" data-delete-pack="${escapeHtml(tpl.customPackId)}" title="ลบชุดโมเดลนี้">Delete</button>
                </div>
              </div>
            </div>
          </article>
        `;
      }

      const modelChips = (tpl.models?.length ? tpl.models : tpl.tags || [])
        .slice(0, 2)
        .map((m) => `<span class="tag-pill">${escapeHtml(m)}</span>`)
        .join("");

      const sizeText = tpl.isPreset ? "10 models" : tpl.sizeBytes > 0 ? `~${formatBytes(tpl.sizeBytes)}` : "Auto";
      const thumbHtml = tpl.videoUrl
        ? `<video src="${escapeHtml(tpl.videoUrl)}" poster="${escapeHtml(tpl.thumbnailUrl || "")}" autoplay loop muted playsinline preload="metadata"></video>`
        : tpl.thumbnailUrl
          ? `<img src="${escapeHtml(tpl.thumbnailUrl)}" alt="${escapeHtml(tpl.title)}" loading="lazy" data-fallback-cat="${escapeHtml(tpl.categoryTitle)}" data-fallback-model="${escapeHtml((tpl.models || [])[0] || tpl.title)}" />`
          : `<div class="tpl-thumb-fallback"><span class="fallback-type mono">${escapeHtml(tpl.categoryTitle)}</span><span class="fallback-model">${escapeHtml((tpl.models || [])[0] || tpl.title)}</span></div>`;

      return `
        <article class="tpl-card ${tpl.pinned ? "is-pinned" : ""} ${isSelected ? "selected" : ""}" data-tpl="${escapeHtml(tpl.name)}">
          <div class="tpl-thumb">
            ${thumbHtml}
            <span class="tpl-cat-badge ${tpl.pinned ? "tpl-star-badge" : ""}">${tpl.pinned ? "★ " : ""}${escapeHtml(tpl.categoryTitle)}</span>
            <span class="tpl-check" aria-hidden="true">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12" /></svg>
            </span>
            <span class="tpl-size-badge mono">${escapeHtml(sizeText)}</span>
          </div>
          <div class="tpl-body">
            <h3 class="tpl-title" title="${escapeHtml(tpl.title)}">${escapeHtml(tpl.title)}</h3>
            <p class="tpl-desc">${escapeHtml(tpl.description || "Official ComfyUI workflow template")}</p>
            <div class="tpl-foot">
              <div class="tpl-tags">${modelChips}</div>
              <div class="tpl-card-actions">
                <button type="button" class="tpl-inspect-btn" data-inspect-tpl="${escapeHtml(tpl.name)}" title="ดูรายชื่อไฟล์โมเดลที่ต้องใช้">Files</button>
                <a href="${escapeHtml(buildComfyTemplateUrl(tpl.name))}" target="_blank" rel="noopener" class="tpl-open-btn" data-open-tpl="${escapeHtml(tpl.name)}" title="เปิด ComfyUI">Open ↗</a>
              </div>
            </div>
          </div>
        </article>
      `;
    })
    .join("");

  grid.innerHTML = createCardHtml + cardsHtml;

  // Attach graceful image error fallback
  grid.querySelectorAll(".tpl-thumb img").forEach((img) => {
    img.addEventListener("error", () => {
      const cat = img.dataset.fallbackCat || "Template";
      const model = img.dataset.fallbackModel || "";
      const fallback = document.createElement("div");
      fallback.className = "tpl-thumb-fallback";
      fallback.innerHTML = `<span class="fallback-type mono">${escapeHtml(cat)}</span><span class="fallback-model">${escapeHtml(model)}</span>`;
      img.replaceWith(fallback);
    });
  });

  const moreWrap = $("template-load-more-wrap");
  if (filtered.length > state.visibleLimit) {
    moreWrap.hidden = false;
    $("btn-load-more-templates").textContent = `แสดงเพิ่มอีก (${slice.length} / ${filtered.length})`;
  } else {
    moreWrap.hidden = true;
  }
}

let resolveTimer = null;
function toggleTemplateSelection(name) {
  if (state.selectedTemplates.has(name)) {
    state.selectedTemplates.delete(name);
  } else {
    state.selectedTemplates.add(name);
  }

  // Update card highlight immediately without full re-render
  const card = document.querySelector(`.tpl-card[data-tpl="${CSS.escape(name)}"]`);
  if (card) {
    card.classList.toggle("selected", state.selectedTemplates.has(name));
  }

  updateSelectionDock();
}

function updateSelectionDock() {
  const dock = $("selection-dock");
  const names = Array.from(state.selectedTemplates);
  if (!names.length) {
    dock.hidden = true;
    state.resolvedPlan = null;
    state.selectedFileIds.clear();
    state.dockDrawerOpen = false;
    $("dock-drawer").hidden = true;
    return;
  }

  dock.hidden = state.view !== "templates";
  const chipsWrap = $("dock-workflow-chips");
  const tplMap = new Map(state.templates.map((t) => [t.name, t]));
  for (const cp of state.customPacks) {
    tplMap.set(`custom:${cp.id}`, customPackToTemplateObj(cp));
  }
  chipsWrap.innerHTML = names
    .map((n) => {
      const title = tplMap.get(n)?.title || n;
      return `<span class="dock-chip"><span>${escapeHtml(title)}</span><button type="button" data-remove-tpl="${escapeHtml(n)}" aria-label="Remove">×</button></span>`;
    })
    .join("");

  $("dock-summary").textContent = "กำลังวิเคราะห์ไฟล์โมเดลและตัดไฟล์ซ้ำ...";
  $("btn-dock-download").disabled = true;

  clearTimeout(resolveTimer);
  resolveTimer = setTimeout(() => resolveSelectedTemplates(names), 160);
}

async function resolveSelectedTemplates(names) {
  try {
    const officialNames = names.filter((n) => !isCustomPackName(n));
    const customNames = names.filter((n) => isCustomPackName(n));

    let officialPlan = { workflows: [], files: [], summary: { workflowCount: 0, totalFiles: 0, installedFiles: 0, toDownloadFiles: 0, estimatedBytes: 0 } };
    if (officialNames.length > 0) {
      officialPlan = await apiFetch("/api/templates/resolve", {
        method: "POST",
        body: JSON.stringify({ names: officialNames }),
      });
    }

    // Guard against stale response if user cleared selection mid-flight
    if (state.selectedTemplates.size === 0) return;

    // Merge official resolved files + custom pack files with deduplication
    const dedup = new Map();
    for (const f of officialPlan.files || []) {
      const key = `${f.directory}/${f.name.toLowerCase()}`;
      dedup.set(key, { ...f, usedBy: [...(f.usedBy || [])] });
    }

    const mergedWorkflows = [...(officialPlan.workflows || [])];
    for (const cname of customNames) {
      const pack = getCustomPackByName(cname);
      if (!pack) continue;
      let packInstalled = 0;
      for (const f of pack.files || []) {
        const installed = isModelInstalledOnDisk(f.directory, f.name);
        if (installed) packInstalled++;
        const key = `${f.directory}/${f.name.toLowerCase()}`;
        if (!dedup.has(key)) {
          dedup.set(key, {
            id: `${f.directory}/${f.name}`,
            name: f.name,
            directory: f.directory,
            url: normalizeHfUrlClient(f.url),
            installed,
            installedSizeBytes: 0,
            usedBy: [pack.title],
          });
        } else {
          const entry = dedup.get(key);
          if (!entry.usedBy.includes(pack.title)) {
            entry.usedBy.push(pack.title);
          }
        }
      }
      mergedWorkflows.push({
        name: cname,
        title: pack.title,
        sizeBytes: 0,
        modelCount: (pack.files || []).length,
        installedCount: packInstalled,
        error: null,
      });
    }

    const mergedFiles = Array.from(dedup.values()).sort(
      (a, b) => Number(a.installed) - Number(b.installed) || a.directory.localeCompare(b.directory) || a.name.localeCompare(b.name)
    );
    const installedFiles = mergedFiles.filter((f) => f.installed).length;

    const plan = {
      workflows: mergedWorkflows,
      files: mergedFiles,
      summary: {
        workflowCount: mergedWorkflows.length,
        totalFiles: mergedFiles.length,
        installedFiles,
        toDownloadFiles: mergedFiles.length - installedFiles,
        estimatedBytes: officialPlan.summary?.estimatedBytes || 0,
      },
    };

    state.resolvedPlan = plan;
    state.selectedFileIds = new Set(
      (plan.files || []).filter((f) => !f.installed).map((f) => f.id)
    );
    renderDockPlan();
  } catch (err) {
    $("dock-summary").textContent = `วิเคราะห์โมเดลไม่สำเร็จ: ${err.message}`;
  }
}

function findJobForModel(directory, filename) {
  const dirLow = (directory || "").toLowerCase();
  const nameLow = (filename || "").toLowerCase();
  return state.jobs.find(
    (j) => (j.directory || "").toLowerCase() === dirLow && (j.filename || "").toLowerCase() === nameLow
  );
}

function summarizeFilesTransfer(files) {
  const matched = files.map((f) => ({ file: f, job: findJobForModel(f.directory, f.name) }));
  const activeJobs = matched.filter((m) => m.job && (m.job.status === "downloading" || m.job.status === "queued"));
  const downloadingJobs = matched.filter((m) => m.job && m.job.status === "downloading");
  const failedJobs = matched.filter((m) => m.job && m.job.status === "failed");
  const trackedJobs = matched.filter((m) => m.job);
  const doneCount = matched.filter(
    (m) => m.file.installed || (m.job && (m.job.status === "completed" || m.job.status === "skipped"))
  ).length;

  const total = files.length;
  let overallPct = 0;
  if (total > 0) {
    const sumPct = matched.reduce((acc, m) => {
      if (m.file.installed || (m.job && (m.job.status === "completed" || m.job.status === "skipped"))) {
        return acc + 100;
      }
      if (m.job && m.job.status === "downloading") {
        return acc + Number(m.job.progress || 0);
      }
      return acc;
    }, 0);
    overallPct = sumPct / total;
  }

  return {
    total,
    doneCount,
    activeCount: activeJobs.length,
    downloading: downloadingJobs[0]?.job || null,
    failedCount: failedJobs.length,
    hasTracked: trackedJobs.length > 0,
    allDone: total > 0 && doneCount === total,
    overallPct: Math.round(overallPct),
  };
}

function renderFileStatusBadge(file) {
  const job = findJobForModel(file.directory, file.name);
  if (job) {
    if (job.status === "downloading") {
      const spd = formatSpeed(job.speedBps);
      return `<span class="tag-pill accent mono">Downloading ${Math.round(job.progress)}%${spd ? ` · ${spd}` : ""}</span>`;
    }
    if (job.status === "queued") {
      return `<span class="tag-pill cyan">Queued</span>`;
    }
    if (job.status === "completed" || job.status === "skipped") {
      return `<span class="tag-pill emerald">Installed ✓</span>`;
    }
    if (job.status === "failed") {
      return `<span class="tag-pill danger" title="${escapeHtml(job.error || "Failed")}">Failed</span>`;
    }
  }
  return file.installed
    ? `<span class="tag-pill emerald">Installed ✓</span>`
    : `<span class="tag-pill accent">Missing</span>`;
}

function renderDockPlan() {
  const plan = state.resolvedPlan;
  if (!plan) return;
  const files = plan.files || [];
  const xfer = summarizeFilesTransfer(files);
  const checkedCount = state.selectedFileIds.size;
  const sharedCount = files.filter((f) => (f.usedBy || []).length > 1).length;

  let summary = `${plan.summary.workflowCount} workflows · ${files.length} unique models (${xfer.doneCount} มีแล้ว)`;
  if (sharedCount > 0) {
    summary += ` · ประหยัดไฟล์ซ้ำ ${sharedCount} ไฟล์`;
  }
  $("dock-summary").textContent = summary;

  // Inline progress bar directly inside the Selection Dock
  const progWrap = $("dock-inline-progress");
  const progFill = $("dock-progress-fill");
  const progMeta = $("dock-progress-meta");
  const openComfyBtn = $("btn-dock-open-comfy");
  const dlBtn = $("btn-dock-download");

  const selectedNames = Array.from(state.selectedTemplates);
  if (selectedNames.length === 1 && !isCustomPackName(selectedNames[0])) {
    openComfyBtn.href = buildComfyTemplateUrl(selectedNames[0]);
    openComfyBtn.hidden = false;
  } else {
    openComfyBtn.hidden = true;
  }

  if (xfer.activeCount > 0) {
    progWrap.hidden = false;
    progFill.style.width = `${Math.min(100, xfer.overallPct)}%`;
    progFill.className = "progress-fill";
    const cur = xfer.downloading;
    if (cur) {
      const bits = [
        `${cur.filename} (${Math.round(cur.progress)}%)`,
        formatSpeed(cur.speedBps),
        formatEta(cur.etaSeconds) ? `ETA ${formatEta(cur.etaSeconds)}` : "",
      ].filter(Boolean);
      progMeta.textContent = bits.join(" · ");
    } else {
      progMeta.textContent = `รอคิวดาวน์โหลด ${xfer.activeCount} ไฟล์...`;
    }
    dlBtn.disabled = true;
    dlBtn.textContent = `Downloading ${xfer.doneCount}/${xfer.total} (${xfer.overallPct}%)`;
  } else if (xfer.hasTracked && xfer.failedCount > 0) {
    progWrap.hidden = false;
    progFill.style.width = `${Math.min(100, xfer.overallPct)}%`;
    progFill.className = "progress-fill failed";
    progMeta.textContent = `สำเร็จ ${xfer.doneCount}/${xfer.total} · ล้มเหลว ${xfer.failedCount} ไฟล์ (กด Download เพื่อลองใหม่)`;
    dlBtn.disabled = checkedCount === 0;
    dlBtn.textContent = checkedCount > 0 ? `Retry / Download (${checkedCount})` : "Download Models";
  } else if (xfer.allDone) {
    progWrap.hidden = !xfer.hasTracked;
    if (xfer.hasTracked) {
      progFill.style.width = "100%";
      progFill.className = "progress-fill done";
      progMeta.textContent = `✓ ดาวน์โหลดครบ ${xfer.total}/${xfer.total} ไฟล์แล้ว — พร้อมใช้งานใน ComfyUI`;
    }
    dlBtn.disabled = true;
    dlBtn.textContent = "ติดตั้งครบทุกไฟล์แล้ว ✓";
  } else {
    progWrap.hidden = true;
    if (checkedCount > 0) {
      dlBtn.disabled = false;
      dlBtn.textContent = `Download ${checkedCount} Model${checkedCount > 1 ? "s" : ""}`;
    } else {
      dlBtn.disabled = true;
      dlBtn.textContent = "เลือกไฟล์อย่างน้อย 1 ไฟล์";
    }
  }

  $("dock-drawer-sub").textContent = ` · เลือกไว้ ${checkedCount} / ${files.length} ไฟล์`;
  const listEl = $("dock-files-list");
  if (!files.length) {
    listEl.innerHTML = `<div class="muted" style="padding:10px 0;">Workflow ที่เลือกไม่มีลิงก์ดาวน์โหลดโมเดลใน metadata</div>`;
    return;
  }

  listEl.innerHTML = files
    .map((f) => {
      const checked = state.selectedFileIds.has(f.id);
      const usedText = (f.usedBy || []).join(", ");
      return `
        <label class="dock-file-row">
          <input type="checkbox" data-dock-file="${escapeHtml(f.id)}" ${checked ? "checked" : ""} />
          <div class="dock-file-main">
            <div class="dock-file-name mono">${escapeHtml(f.name)}</div>
            <div class="dock-file-meta">
              <span class="tag-pill mono">models/${escapeHtml(f.directory)}</span>
              ${renderFileStatusBadge(f)}
              <span title="${escapeHtml(usedText)}">ใช้โดย: ${escapeHtml(usedText)}</span>
            </div>
          </div>
        </label>
      `;
    })
    .join("");
}

async function enqueueDockFiles() {
  const plan = state.resolvedPlan;
  if (!plan) return;
  const chosen = (plan.files || []).filter((f) => state.selectedFileIds.has(f.id));
  if (!chosen.length) return;

  const btn = $("btn-dock-download");
  btn.disabled = true;
  btn.textContent = "Starting...";
  try {
    const items = chosen.map((f) => ({
      url: f.url,
      filename: f.name,
      directory: f.directory,
      source: "template",
      workflow_name: (f.usedBy || [])[0] || "Template",
      force: Boolean(f.installed),
    }));
    const res = await apiFetch("/api/downloads", {
      method: "POST",
      body: JSON.stringify({ items }),
    });
    mergeJobs(res.jobs || []);
    toast(`เริ่มดาวน์โหลด ${items.length} ไฟล์แล้ว — ดูสถานะได้ที่แถบด้านล่าง`, "accent");
    renderDockPlan();
  } catch (err) {
    toast(`ส่งเข้าคิวไม่สำเร็จ: ${err.message}`, "error");
    renderDockPlan();
  }
}

async function handleOpenTemplateWithCheck(name, triggerEl = null) {
  const url = buildComfyTemplateUrl(name);
  const tpl = state.templates.find((t) => t.name === name);
  const title = tpl?.title || name;

  const origText = triggerEl ? triggerEl.textContent : null;
  if (triggerEl) {
    triggerEl.textContent = "Checking...";
    triggerEl.style.pointerEvents = "none";
  }

  try {
    const res = await apiFetch("/api/templates/resolve", {
      method: "POST",
      body: JSON.stringify({ names: [name] }),
    });
    const files = res.files || [];
    const missing = files.filter((f) => {
      if (f.installed) return false;
      const job = findJobForModel(f.directory, f.name);
      return !(job && (job.status === "completed" || job.status === "skipped"));
    });

    if (missing.length === 0) {
      const win = window.open(url, "_blank", "noopener");
      if (!win) {
        window.location.href = url;
      }
      return;
    }

    const inProgress = missing.filter((f) => {
      const job = findJobForModel(f.directory, f.name);
      return job && (job.status === "downloading" || job.status === "queued");
    });

    state.warnTemplateName = name;
    state.warnMissingFiles = missing;

    $("warn-modal-title").textContent = inProgress.length > 0
      ? "โมเดลบางไฟล์ยังดาวน์โหลดไม่เสร็จ"
      : "ยังไม่ได้ดาวน์โหลดโมเดลสำหรับ Workflow นี้";

    $("warn-modal-desc").textContent =
      `Workflow "${title}" ยังขาดโมเดลอีก ${missing.length} จาก ${files.length} ไฟล์ หากเปิดใน ComfyUI ตอนนี้จะยังไม่สามารถกดรันได้จนกว่าจะโหลดครบ`;

    $("warn-modal-files").innerHTML = missing
      .map(
        (f) => `
        <div class="file-row">
          <div class="file-row-left">
            <div class="file-row-info">
              <div class="file-row-name mono">${escapeHtml(f.name)}</div>
              <div class="file-row-sub">
                <span class="tag-pill mono">models/${escapeHtml(f.directory)}</span>
                ${renderFileStatusBadge(f)}
              </div>
            </div>
          </div>
        </div>
      `
      )
      .join("");

    $("btn-warn-open-anyway").href = url;
    const dlBtn = $("btn-warn-download-first");
    const needDownload = missing.filter((f) => {
      const job = findJobForModel(f.directory, f.name);
      return !(job && (job.status === "downloading" || job.status === "queued"));
    });
    dlBtn.hidden = needDownload.length === 0;
    dlBtn.textContent = `ดาวน์โหลด ${needDownload.length} ไฟล์ที่ขาด`;

    $("missing-warn-modal").hidden = false;
  } catch (err) {
    // If check fails unexpectedly, still let user open ComfyUI directly
    window.open(url, "_blank", "noopener");
  } finally {
    if (triggerEl && origText !== null) {
      triggerEl.textContent = origText;
      triggerEl.style.pointerEvents = "";
    }
  }
}

/* Single Template Inspect Modal */
function renderModalFilesAndStatus() {
  const res = state.modalResolved;
  if (!res || $("template-modal").hidden) return;
  const files = res.files || [];
  if (!files.length) {
    $("modal-tpl-files").innerHTML = `<div class="file-row"><span class="muted">ไม่พบลิงก์โมเดลในไฟล์ Template นี้</span></div>`;
    $("modal-dl-banner").hidden = true;
    return;
  }

  const xfer = summarizeFilesTransfer(files);
  const missing = files.filter((f) => {
    const job = findJobForModel(f.directory, f.name);
    if (job && (job.status === "completed" || job.status === "skipped" || job.status === "downloading" || job.status === "queued")) {
      return false;
    }
    return !f.installed;
  });

  const banner = $("modal-dl-banner");
  const statusEl = $("modal-dl-status");
  const metaEl = $("modal-dl-meta");
  const fillEl = $("modal-dl-fill");
  const dlBtn = $("btn-modal-download-now");

  if (xfer.activeCount > 0) {
    banner.hidden = false;
    banner.className = "modal-dl-banner";
    fillEl.style.width = `${Math.min(100, xfer.overallPct)}%`;
    fillEl.className = "progress-fill";
    const cur = xfer.downloading;
    statusEl.textContent = cur
      ? `Downloading ${cur.filename} (${Math.round(cur.progress)}%)`
      : `กำลังต่อคิวดาวน์โหลด ${xfer.activeCount} ไฟล์...`;
    metaEl.textContent = cur
      ? [formatSpeed(cur.speedBps), formatEta(cur.etaSeconds) ? `ETA ${formatEta(cur.etaSeconds)}` : ""].filter(Boolean).join(" · ")
      : `${xfer.doneCount}/${xfer.total}`;
    dlBtn.disabled = true;
    dlBtn.textContent = `Downloading ${xfer.doneCount}/${xfer.total} (${xfer.overallPct}%)`;
  } else if (xfer.hasTracked && xfer.failedCount > 0) {
    banner.hidden = false;
    banner.className = "modal-dl-banner failed";
    fillEl.style.width = `${Math.min(100, xfer.overallPct)}%`;
    fillEl.className = "progress-fill failed";
    statusEl.textContent = `ดาวน์โหลดล้มเหลว ${xfer.failedCount} ไฟล์`;
    metaEl.textContent = `${xfer.doneCount}/${xfer.total} done`;
    dlBtn.disabled = missing.length === 0;
    dlBtn.textContent = `Retry Missing (${missing.length})`;
  } else if (xfer.allDone) {
    banner.hidden = !xfer.hasTracked;
    if (xfer.hasTracked) {
      banner.className = "modal-dl-banner done";
      fillEl.style.width = "100%";
      fillEl.className = "progress-fill done";
      statusEl.textContent = `✓ ติดตั้งครบ ${xfer.total}/${xfer.total} ไฟล์แล้ว`;
      metaEl.textContent = "พร้อมเปิดใน ComfyUI";
    }
    dlBtn.disabled = true;
    dlBtn.textContent = "ติดตั้งครบแล้ว ✓";
  } else {
    banner.hidden = true;
    dlBtn.disabled = missing.length === 0;
    dlBtn.textContent = `Download ${missing.length} Missing Model${missing.length > 1 ? "s" : ""}`;
  }

  $("modal-tpl-files").innerHTML = files
    .map(
      (f) => `
      <div class="file-row">
        <div class="file-row-left">
          <div class="file-row-info">
            <div class="file-row-name mono">${escapeHtml(f.name)}</div>
            <div class="file-row-sub">
              <span class="tag-pill mono">models/${escapeHtml(f.directory)}</span>
              ${renderFileStatusBadge(f)}
            </div>
          </div>
        </div>
      </div>
    `
    )
    .join("");
}

async function openTemplateModal(name) {
  const customPack = isCustomPackName(name) ? getCustomPackByName(name) : null;
  const tpl = customPack ? customPackToTemplateObj(customPack) : state.templates.find((t) => t.name === name);
  if (!tpl) return;
  state.modalTemplate = tpl;
  state.modalResolved = null;

  $("modal-tpl-cat").textContent = customPack
    ? "CUSTOM MODEL PACK · SAVED IN BROWSER"
    : `${tpl.categoryGroup} · ${tpl.categoryTitle}`;
  $("modal-tpl-title").textContent = tpl.title;
  $("modal-tpl-desc").textContent = tpl.description || "Official ComfyUI workflow template";
  $("modal-tpl-size").textContent = customPack
    ? `${(customPack.files || []).length} files`
    : tpl.sizeBytes
      ? `Est. ${formatBytes(tpl.sizeBytes)}`
      : "";
  $("modal-tpl-tags").innerHTML = [...(tpl.models || []), ...(tpl.tags || [])]
    .slice(0, 8)
    .map((tag) => `<span class="tag-pill">${escapeHtml(tag)}</span>`)
    .join("");
  $("modal-dl-banner").hidden = true;

  const tutBtn = $("modal-tpl-tutorial");
  if (tpl.tutorialUrl) {
    tutBtn.href = tpl.tutorialUrl;
    tutBtn.hidden = false;
  } else {
    tutBtn.hidden = true;
  }

  const openComfyBtn = $("modal-tpl-open-comfy");
  if (openComfyBtn) {
    if (customPack) {
      openComfyBtn.hidden = true;
    } else {
      openComfyBtn.hidden = false;
      openComfyBtn.href = buildComfyTemplateUrl(name);
    }
  }

  $("btn-modal-toggle-select").textContent = state.selectedTemplates.has(name)
    ? "Remove from Selection"
    : "Add to Selection";
  $("btn-modal-download-now").disabled = true;
  $("modal-tpl-files").innerHTML = `<div class="file-row"><span class="muted">กำลังดึงรายชื่อโมเดล...</span></div>`;
  $("template-modal").hidden = false;

  if (customPack) {
    const files = (customPack.files || []).map((f) => ({
      id: `${f.directory}/${f.name}`,
      name: f.name,
      directory: f.directory,
      url: normalizeHfUrlClient(f.url),
      installed: isModelInstalledOnDisk(f.directory, f.name),
      usedBy: [customPack.title],
    }));
    state.modalResolved = { files };
    renderModalFilesAndStatus();
    return;
  }

  try {
    const res = await apiFetch("/api/templates/resolve", {
      method: "POST",
      body: JSON.stringify({ names: [name] }),
    });
    state.modalResolved = res;
    renderModalFilesAndStatus();
  } catch (err) {
    $("modal-tpl-files").innerHTML = `<div class="file-row"><span class="danger">${escapeHtml(err.message)}</span></div>`;
  }
}

function syncRememberedKey(storageKey, inputId, checkboxId) {
  const val = $(inputId)?.value.trim() || "";
  const remember = Boolean($(checkboxId)?.checked);
  if (remember && val) {
    localStorage.setItem(storageKey, val);
  } else {
    localStorage.removeItem(storageKey);
  }
}

function setupKeyStorageControl(storageKey, inputId, checkboxId, clearBtnId, label) {
  const inputEl = $(inputId);
  const checkEl = $(checkboxId);
  const clearBtn = $(clearBtnId);
  if (!inputEl || !checkEl || !clearBtn) return;

  const saved = localStorage.getItem(storageKey);
  if (saved) {
    inputEl.value = saved;
    checkEl.checked = true;
  }

  checkEl.addEventListener("change", () => {
    syncRememberedKey(storageKey, inputId, checkboxId);
    if (checkEl.checked && inputEl.value.trim()) {
      toast(`บันทึก ${label} ในเบราว์เซอร์นี้แล้ว`, "accent");
    } else if (!checkEl.checked) {
      toast(`ยกเลิกการจำ ${label} ในเบราว์เซอร์นี้แล้ว`);
    }
  });

  inputEl.addEventListener("input", () => {
    if (checkEl.checked) {
      syncRememberedKey(storageKey, inputId, checkboxId);
    }
  });

  clearBtn.addEventListener("click", () => {
    inputEl.value = "";
    checkEl.checked = false;
    localStorage.removeItem(storageKey);
    toast(`ล้าง ${label} เรียบร้อยแล้ว`);
  });
}

/* ==================== CIVITAI & HUGGING FACE DOWNLOADERS ==================== */
async function handleCivitaiInspect(e) {
  e.preventDefault();
  const inputVal = $("civitai-input").value.trim();
  const apiKey = $("civitai-key").value.trim();
  syncRememberedKey("civitai_api_key", "civitai-key", "civitai-remember");

  const feedback = $("civitai-feedback");
  const resultBox = $("civitai-result");
  const btn = $("btn-civitai-inspect");

  feedback.hidden = true;
  resultBox.hidden = true;

  if (!inputVal) {
    feedback.textContent = "กรุณาวางลิงก์โมเดลหรือ ID จาก Civitai ก่อนครับ";
    feedback.className = "inline-feedback error";
    feedback.hidden = false;
    return;
  }

  btn.disabled = true;
  btn.textContent = "Inspecting...";
  try {
    const data = await apiFetch("/api/civitai/inspect", {
      method: "POST",
      body: JSON.stringify({ input: inputVal, api_key: apiKey || null }),
    });
    state.civitaiData = data;
    renderCivitaiPreview(data);
    resultBox.hidden = false;
  } catch (err) {
    feedback.textContent = err.message;
    feedback.className = "inline-feedback error";
    feedback.hidden = false;
  } finally {
    btn.disabled = false;
    btn.textContent = "Inspect Model";
  }
}

function renderCivitaiPreview(data) {
  $("civitai-type-badge").textContent = data.type || "MODEL";
  $("civitai-title").textContent = data.name;
  $("civitai-creator").textContent = `by @${data.creator} · Model #${data.modelId}`;

  const thumb = $("civitai-thumb");
  thumb.onerror = () => {
    thumb.parentElement.hidden = true;
  };
  if (data.thumbnailUrl) {
    thumb.src = data.thumbnailUrl;
    thumb.parentElement.hidden = false;
  } else {
    thumb.removeAttribute("src");
    thumb.parentElement.hidden = true;
  }

  populateDirectorySelect($("civitai-folder-select"), data.suggestedDirectory || "loras");

  const verSelect = $("civitai-version-select");
  verSelect.innerHTML = (data.versions || [])
    .map(
      (v) =>
        `<option value="${escapeHtml(v.id)}" ${v.id === data.selectedVersionId ? "selected" : ""}>${escapeHtml(v.name)}${v.baseModel ? ` (${escapeHtml(v.baseModel)})` : ""}</option>`
    )
    .join("");

  renderCivitaiVersionFiles(data.selectedVersionId || data.versions?.[0]?.id);
}

function renderCivitaiVersionFiles(versionId) {
  const data = state.civitaiData;
  if (!data) return;
  const ver = (data.versions || []).find((v) => v.id === versionId) || data.versions?.[0];
  if (!ver) return;

  $("civitai-base-badge").textContent = ver.baseModel || ver.createdAt || "";
  const thumb = $("civitai-thumb");
  if (ver.thumbnailUrl) {
    thumb.src = ver.thumbnailUrl;
    thumb.parentElement.hidden = false;
  } else if (data.thumbnailUrl) {
    thumb.src = data.thumbnailUrl;
    thumb.parentElement.hidden = false;
  } else {
    thumb.parentElement.hidden = true;
  }

  const list = $("civitai-files-list");
  list.innerHTML = (ver.files || [])
    .map(
      (f, idx) => `
      <div class="file-row">
        <div class="file-row-left">
          <div class="file-row-info">
            <div class="file-row-name mono">${escapeHtml(f.name)}</div>
            <div class="file-row-sub">
              <span class="mono">${formatBytes(f.sizeBytes)}</span>
              ${f.format ? `<span class="tag-pill">${escapeHtml(f.format)}</span>` : ""}
              ${f.fp ? `<span class="tag-pill">${escapeHtml(f.fp)}</span>` : ""}
              ${f.primary ? `<span class="tag-pill accent">Primary</span>` : ""}
              ${f.installed ? `<span class="tag-pill emerald">Installed ✓</span>` : ""}
            </div>
          </div>
        </div>
        <div class="file-row-right">
          <button type="button" class="btn btn-primary sm" data-civitai-dl="${idx}" data-installed="${f.installed ? "1" : "0"}">
            ${f.installed ? "Re-download" : "Download"}
          </button>
        </div>
      </div>
    `
    )
    .join("");

  updateCivitaiDownloadGuards();

  list.querySelectorAll("[data-civitai-dl]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (!hasCivitaiAuth()) {
        toast("กรุณาใส่ Civitai API Key ก่อนดาวน์โหลดครับ", "error");
        $("civitai-key")?.focus();
        return;
      }
      const f = ver.files[Number(btn.dataset.civitaiDl)];
      const folder = $("civitai-folder-select").value;
      const apiKey = $("civitai-key").value.trim() || null;
      btn.disabled = true;
      try {
        const res = await apiFetch("/api/downloads", {
          method: "POST",
          body: JSON.stringify({
            items: [
              {
                url: f.downloadUrl,
                filename: f.name,
                directory: folder,
                source: "civitai",
                api_key: apiKey,
                force: Boolean(f.installed),
              },
            ],
          }),
        });
        mergeJobs(res.jobs || []);
        toast(`เริ่มดาวน์โหลด ${f.name} -> models/${folder}`, "success");
      } catch (err) {
        toast(`ดาวน์โหลดไม่สำเร็จ: ${err.message}`, "error");
      } finally {
        updateCivitaiDownloadGuards();
      }
    });
  });
}

async function handleCivitaiDirectDownload() {
  if (!hasCivitaiAuth()) {
    toast("กรุณาใส่ Civitai API Key ก่อนดาวน์โหลดครับ", "error");
    $("civitai-key")?.focus();
    return;
  }
  const url = $("civitai-input").value.trim();
  const folder = $("civitai-direct-folder").value;
  const filename = $("civitai-direct-filename").value.trim() || null;
  const apiKey = $("civitai-key").value.trim() || null;
  if (!url) {
    toast("กรุณาวาง Civitai Download URL ในช่องด้านบนก่อน", "error");
    return;
  }
  try {
    const res = await apiFetch("/api/downloads", {
      method: "POST",
      body: JSON.stringify({
        items: [{ url, filename, directory: folder, source: "civitai", api_key: apiKey }],
      }),
    });
    mergeJobs(res.jobs || []);
    toast(`ส่งงานดาวน์โหลดเข้าคิวแล้ว (-> models/${folder})`, "success");
    switchView("queue");
  } catch (err) {
    toast(err.message, "error");
  }
}

/* Hugging Face Inspector & Repo Browser */
async function handleHfInspect(e) {
  e.preventDefault();
  const inputVal = $("hf-input").value.trim();
  const token = $("hf-token").value.trim();
  syncRememberedKey("hf_token", "hf-token", "hf-remember");

  const feedback = $("hf-feedback");
  const resultBox = $("hf-result");
  const btn = $("btn-hf-inspect");

  feedback.hidden = true;
  resultBox.hidden = true;

  if (!inputVal) {
    feedback.textContent = "กรุณาวางลิงก์ Hugging Face หรือชื่อ repo เช่น Comfy-Org/z_image_turbo";
    feedback.className = "inline-feedback error";
    feedback.hidden = false;
    return;
  }

  btn.disabled = true;
  btn.textContent = "Scanning...";
  try {
    const data = await apiFetch("/api/huggingface/inspect", {
      method: "POST",
      body: JSON.stringify({ input: inputVal, api_key: token || null }),
    });
    state.hfData = data;
    state.hfSelectedPaths = new Set();
    state.hfFolderOverrides = {};

    if (data.mode === "file" && data.files?.length === 1) {
      state.hfSelectedPaths.add(data.files[0].path);
    }

    $("hf-file-filter").value = "";
    renderHfFiles();
    resultBox.hidden = false;

    if (!data.files?.length) {
      feedback.textContent = "ไม่พบไฟล์โมเดล (.safetensors / .gguf / .ckpt / .pt / .bin) ใน Repository นี้";
      feedback.className = "inline-feedback info";
      feedback.hidden = false;
    }
  } catch (err) {
    feedback.textContent = err.message;
    feedback.className = "inline-feedback error";
    feedback.hidden = false;
  } finally {
    btn.disabled = false;
    btn.textContent = "Inspect / Browse";
  }
}

function renderHfFiles() {
  const data = state.hfData;
  if (!data) return;
  $("hf-mode-badge").textContent = data.mode === "file" ? "DIRECT FILE" : "REPOSITORY";
  $("hf-repo-id").textContent = data.repoId;

  const filter = ($("hf-file-filter").value || "").trim().toLowerCase();
  const files = (data.files || []).filter(
    (f) => !filter || f.path.toLowerCase().includes(filter) || f.name.toLowerCase().includes(filter)
  );
  $("hf-file-count").textContent = `(${files.length} model files)`;

  const list = $("hf-files-list");
  if (!files.length) {
    list.innerHTML = `<div class="file-row"><span class="muted">ไม่พบไฟล์ที่ตรงกับตัวกรอง</span></div>`;
    updateHfBatchButton();
    return;
  }

  const dirs = BOOT.modelDirectories || [];
  list.innerHTML = files
    .map((f) => {
      const checked = state.hfSelectedPaths.has(f.path);
      const chosenDir = state.hfFolderOverrides[f.path] || f.suggestedDirectory || "checkpoints";
      const opts = dirs
        .map(
          (d) =>
            `<option value="${escapeHtml(d.id)}" ${d.id === chosenDir ? "selected" : ""}>models/${escapeHtml(d.id)}</option>`
        )
        .join("");

      return `
        <div class="file-row">
          <div class="file-row-left">
            <input type="checkbox" data-hf-check="${escapeHtml(f.path)}" ${checked ? "checked" : ""} />
            <div class="file-row-info">
              <div class="file-row-name mono">${escapeHtml(f.name)}</div>
              <div class="file-row-sub">
                <span class="mono">${f.sizeBytes > 0 ? formatBytes(f.sizeBytes) : "Size auto"}</span>
                <span class="mono muted">${escapeHtml(f.path)}</span>
                ${f.installed ? `<span class="tag-pill emerald">Installed ✓</span>` : ""}
              </div>
            </div>
          </div>
          <div class="file-row-right">
            <select data-hf-dir="${escapeHtml(f.path)}" aria-label="Destination folder">${opts}</select>
          </div>
        </div>
      `;
    })
    .join("");

  list.querySelectorAll("[data-hf-check]").forEach((cb) => {
    cb.addEventListener("change", () => {
      const p = cb.dataset.hfCheck;
      if (cb.checked) state.hfSelectedPaths.add(p);
      else state.hfSelectedPaths.delete(p);
      updateHfBatchButton();
    });
  });

  list.querySelectorAll("[data-hf-dir]").forEach((sel) => {
    sel.addEventListener("change", () => {
      state.hfFolderOverrides[sel.dataset.hfDir] = sel.value;
    });
  });

  updateHfBatchButton();
}

function updateHfBatchButton() {
  const btn = $("btn-hf-download-selected");
  const files = (state.hfData?.files || []).filter((f) => state.hfSelectedPaths.has(f.path));
  const totalBytes = files.reduce((acc, f) => acc + (f.sizeBytes || 0), 0);
  btn.disabled = files.length === 0;
  btn.textContent =
    files.length > 0
      ? `Download Selected (${files.length}${totalBytes > 0 ? ` · ${formatBytes(totalBytes)}` : ""})`
      : "Download Selected (0)";
}

async function enqueueHfSelected() {
  const files = (state.hfData?.files || []).filter((f) => state.hfSelectedPaths.has(f.path));
  if (!files.length) return;

  const token = $("hf-token").value.trim() || null;
  const btn = $("btn-hf-download-selected");
  btn.disabled = true;
  try {
    const items = files.map((f) => ({
      url: f.url,
      filename: f.name,
      directory: state.hfFolderOverrides[f.path] || f.suggestedDirectory || "checkpoints",
      source: "huggingface",
      api_key: token,
      force: Boolean(f.installed),
    }));
    const res = await apiFetch("/api/downloads", {
      method: "POST",
      body: JSON.stringify({ items }),
    });
    mergeJobs(res.jobs || []);
    toast(`ส่ง ${items.length} ไฟล์จาก Hugging Face เข้าคิวแล้ว`, "success");
    state.hfSelectedPaths.clear();
    renderHfFiles();
    switchView("queue");
  } catch (err) {
    toast(`ส่งเข้าคิวไม่สำเร็จ: ${err.message}`, "error");
    btn.disabled = false;
  }
}

/* ==================== COMFY REGISTRY ==================== */
async function loadRegistryNodes(page = 1) {
  state.registryPage = page;
  state.registryLoaded = true;
  const grid = $("registry-grid");
  grid.innerHTML = Array.from({ length: 6 }, () => `<div class="skeleton-card" style="height:190px;"></div>`).join("");

  const params = new URLSearchParams({
    q: state.registryQuery,
    page: String(page),
    limit: "24",
    sort: state.registrySort,
    mode: state.registryMode,
  });

  try {
    const data = await apiFetch(`/api/registry/search?${params.toString()}`);
    state.registryNodes = data.nodes || [];
    state.registryPage = data.page || 1;
    state.registryTotalPages = data.totalPages || 1;
    state.registryTotal = data.total || state.registryNodes.length;

    const infoEl = $("registry-result-info");
    if (data.mode === "featured") {
      infoEl.textContent = `Featured Popular Packs (${state.registryNodes.length}) · ค้นหาเพื่อดูทั้งหมดใน registry.comfy.org`;
    } else {
      infoEl.textContent = `พบ ${formatCompactNum(state.registryTotal)} packs สำหรับ "${state.registryQuery}" (หน้า ${state.registryPage}/${state.registryTotalPages})`;
    }

    renderRegistryGrid();
  } catch (err) {
    grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1;"><strong>ไม่สามารถเชื่อมต่อ Comfy Registry ได้</strong><span>${escapeHtml(err.message)}</span></div>`;
    $("registry-pagination").hidden = true;
  }
}

function getActiveNodeJob(node) {
  return state.nodeJobs.find(
    (j) =>
      (j.nodeId === node.id || j.folderName.toLowerCase() === (node.folderName || "").toLowerCase()) &&
      (j.status === "queued" || j.status === "installing")
  );
}

function renderRegistryJobs() {
  const active = state.nodeJobs.filter((j) => j.status === "queued" || j.status === "installing");
  const navBadge = $("nav-count-registry");
  if (navBadge) {
    navBadge.hidden = active.length === 0;
    navBadge.textContent = String(active.length);
    navBadge.classList.toggle("is-active", active.length > 0);
  }

  const wrap = $("registry-jobs-wrap");
  if (!wrap) return;
  const recent = state.nodeJobs.slice(0, 4);
  if (!recent.length) {
    wrap.hidden = true;
    return;
  }

  wrap.hidden = false;
  wrap.innerHTML = recent
    .map((j) => {
      const pillCls =
        j.status === "completed" ? "emerald" : j.status === "failed" ? "danger" : "accent";
      return `
        <div class="reg-job-bar status-${escapeHtml(j.status)}">
          <div class="reg-job-left">
            <span class="tag-pill ${pillCls}">${escapeHtml(j.status.toUpperCase())}</span>
            <strong class="mono">${escapeHtml(j.name)}</strong>
            <span class="muted">${escapeHtml(j.step || "")}</span>
            ${j.error ? `<span class="danger mono">${escapeHtml(j.error)}</span>` : ""}
          </div>
          <button type="button" class="btn btn-ghost sm" data-jump-logs="1">View Logs</button>
        </div>
      `;
    })
    .join("");
}

function renderRegistryGrid() {
  const grid = $("registry-grid");
  if (!state.registryNodes.length) {
    grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1;"><strong>ไม่พบ Custom Node ที่ค้นหา</strong><span>ลองเปลี่ยนคำค้นหา หรือวางลิงก์ GitHub ด้านบนเพื่อติดตั้งโดยตรง</span></div>`;
    $("registry-pagination").hidden = true;
    return;
  }

  grid.innerHTML = state.registryNodes
    .map((n) => {
      const activeJob = getActiveNodeJob(n);
      const initials = (n.name || n.id || "CN").replace(/^ComfyUI[-_\s]*/i, "").slice(0, 2).toUpperCase();
      const iconHtml = n.icon
        ? `<img src="${escapeHtml(n.icon)}" alt="" loading="lazy" onerror="this.parentElement.textContent='${escapeHtml(initials)}'" />`
        : escapeHtml(initials);

      let actionHtml = "";
      if (activeJob) {
        actionHtml = `<span class="tag-pill accent">${escapeHtml(activeJob.step || "Installing...")}</span>`;
      } else if (n.installed) {
        actionHtml = `
          <span class="tag-pill emerald">Installed ✓</span>
          <div class="reg-actions">
            <button type="button" class="btn btn-surface sm" data-reg-install="${escapeHtml(n.id)}" data-reg-force="0" title="อัปเดตหรือติดตั้งซ้ำ">Update</button>
            <button type="button" class="btn btn-danger-ghost sm" data-reg-remove="${escapeHtml(n.folderName)}">Remove</button>
          </div>
        `;
      } else {
        actionHtml = `
          <span class="mono muted">${n.updatedAt ? escapeHtml(n.updatedAt) : ""}</span>
          <div class="reg-actions">
            <button type="button" class="btn btn-primary sm" data-reg-install="${escapeHtml(n.id)}" data-reg-force="0">Install</button>
          </div>
        `;
      }

      return `
        <article class="reg-card ${n.installed ? "is-installed" : ""}">
          <div class="reg-head">
            <div class="reg-icon mono">${iconHtml}</div>
            <div class="reg-title-wrap">
              <div class="reg-title-row">
                <h3 class="reg-name">${escapeHtml(n.name)}</h3>
                ${n.version ? `<span class="tag-pill mono">v${escapeHtml(n.version)}</span>` : ""}
              </div>
              <div class="reg-id mono">${escapeHtml(n.id)}</div>
            </div>
          </div>
          <p class="reg-desc">${escapeHtml(n.description || "Comfy Registry custom node pack")}</p>
          <div class="reg-stats mono">
            <span>by ${escapeHtml(n.publisher)}</span>
            <span>↓ ${formatCompactNum(n.downloads)}</span>
            <span>★ ${formatCompactNum(n.stars)}</span>
            ${n.repository ? `<a href="${escapeHtml(n.repository)}" target="_blank" rel="noopener">GitHub ↗</a>` : ""}
          </div>
          <div class="reg-foot">${actionHtml}</div>
        </article>
      `;
    })
    .join("");

  const pag = $("registry-pagination");
  if (state.registryTotalPages > 1) {
    pag.hidden = false;
    $("registry-page-label").textContent = `Page ${state.registryPage} / ${state.registryTotalPages}`;
    $("btn-reg-prev").disabled = state.registryPage <= 1;
    $("btn-reg-next").disabled = state.registryPage >= state.registryTotalPages;
  } else {
    pag.hidden = true;
  }
}

function upsertNodeJob(job) {
  const idx = state.nodeJobs.findIndex((j) => j.id === job.id);
  if (idx >= 0) state.nodeJobs[idx] = job;
  else state.nodeJobs.unshift(job);

  if (job.status === "completed") {
    $("registry-restart-banner").hidden = false;
    toast(`ติดตั้ง ${job.name} เสร็จแล้ว — กด Restart ComfyUI เพื่อใช้งาน`, "success");
  } else if (job.status === "failed") {
    toast(`ติดตั้ง ${job.name} ไม่สำเร็จ: ${job.error || ""}`, "error");
  }

  renderRegistryJobs();
  if (state.registryLoaded) renderRegistryGrid();
}

async function triggerRegistryInstall(node) {
  try {
    const res = await apiFetch("/api/registry/install", {
      method: "POST",
      body: JSON.stringify({
        node_id: node.id,
        repository: node.repository || null,
        name: node.name,
        force: false,
      }),
    });
    if (res.job) upsertNodeJob(res.job);
    toast(`เริ่มติดตั้ง ${node.name} จาก Comfy Registry...`, "accent");
  } catch (err) {
    toast(`ติดตั้งไม่สำเร็จ: ${err.message}`, "error");
  }
}

/* ==================== DOWNLOAD QUEUE ==================== */
function mergeJobs(incomingJobs) {
  const map = new Map(state.jobs.map((j) => [j.id, j]));
  for (const job of incomingJobs) {
    map.set(job.id, job);
  }
  state.jobs = Array.from(map.values()).sort((a, b) =>
    (b.createdAt || "").localeCompare(a.createdAt || "")
  );
  renderQueue();
  if (state.resolvedPlan) renderDockPlan();
  if (state.modalResolved && !$("template-modal").hidden) renderModalFilesAndStatus();
}

function upsertJob(job) {
  const idx = state.jobs.findIndex((j) => j.id === job.id);
  if (idx >= 0) {
    state.jobs[idx] = job;
  } else {
    state.jobs.unshift(job);
  }
  renderQueue();
  if (state.resolvedPlan) renderDockPlan();
  if (state.modalResolved && !$("template-modal").hidden) renderModalFilesAndStatus();
}

function renderQueue() {
  const active = state.jobs.filter((j) => j.status === "downloading");
  const queued = state.jobs.filter((j) => j.status === "queued");
  const done = state.jobs.filter((j) => j.status === "completed" || j.status === "skipped");
  const failed = state.jobs.filter((j) => j.status === "failed" || j.status === "cancelled");

  const activeTotal = active.length + queued.length;
  const navBadge = $("nav-count-queue");
  navBadge.textContent = String(activeTotal || state.jobs.length);
  navBadge.classList.toggle("is-active", activeTotal > 0);

  $("qstat-active").textContent = String(active.length);
  $("qstat-queued").textContent = String(queued.length);
  $("qstat-done").textContent = String(done.length);
  $("qstat-failed").textContent = String(failed.length);

  // Sidebar live transfer widget
  const railWidget = $("rail-active-download");
  if (active.length > 0) {
    const first = active[0];
    railWidget.hidden = false;
    $("rail-dl-pct").textContent = `${Math.round(first.progress)}%`;
    $("rail-dl-name").textContent = first.filename;
    $("rail-dl-bar").style.width = `${Math.min(100, first.progress)}%`;
    const metaParts = [formatSpeed(first.speedBps), formatEta(first.etaSeconds)].filter(Boolean);
    $("rail-dl-meta").textContent = metaParts.join(" · ") || `models/${first.directory}`;
  } else {
    railWidget.hidden = true;
  }

  const container = $("queue-list");
  if (!state.jobs.length) {
    container.innerHTML = `<div class="empty-state"><strong>ยังไม่มีรายการดาวน์โหลด</strong><span>เลือก Workflow จากหน้า Templates หรือวางลิงก์ในหน้า Model Downloaders เพื่อเริ่มดาวน์โหลด</span></div>`;
    return;
  }

  container.innerHTML = state.jobs
    .map((job) => {
      const statusBadgeClass =
        job.status === "completed" || job.status === "skipped"
          ? "emerald"
          : job.status === "downloading"
            ? "accent"
            : job.status === "failed"
              ? "danger"
              : "";
      const fillClass =
        job.status === "completed" || job.status === "skipped"
          ? "done"
          : job.status === "failed"
            ? "failed"
            : "";

      const canCancel = job.status === "queued" || job.status === "downloading";
      const canRetry = job.status === "failed" || job.status === "cancelled";

      const bytesInfo =
        job.totalBytes > 0
          ? `${formatBytes(job.downloadedBytes)} / ${formatBytes(job.totalBytes)}`
          : job.downloadedBytes > 0
            ? formatBytes(job.downloadedBytes)
            : "";
      const speedEta = [formatSpeed(job.speedBps), formatEta(job.etaSeconds) ? `ETA ${formatEta(job.etaSeconds)}` : ""]
        .filter(Boolean)
        .join(" · ");

      return `
        <div class="job-card status-${escapeHtml(job.status)}">
          <div class="job-head">
            <div>
              <div class="job-title mono">${escapeHtml(job.filename)}</div>
              <div class="job-meta">
                <span class="tag-pill ${statusBadgeClass}">${escapeHtml(job.status.toUpperCase())}</span>
                <span class="tag-pill mono">models/${escapeHtml(job.directory)}</span>
                <span class="tag-pill">${escapeHtml(job.source)}</span>
                ${job.engine ? `<span class="tag-pill cyan mono">${escapeHtml(job.engine)}</span>` : ""}
                ${job.workflowName ? `<span class="muted">${escapeHtml(job.workflowName)}</span>` : ""}
              </div>
            </div>
            <div class="job-actions">
              ${canCancel ? `<button type="button" class="btn btn-surface sm" data-job-cancel="${escapeHtml(job.id)}">Cancel</button>` : ""}
              ${canRetry ? `<button type="button" class="btn btn-surface sm" data-job-retry="${escapeHtml(job.id)}">Retry</button>` : ""}
            </div>
          </div>
          <div class="progress-track">
            <div class="progress-fill ${fillClass}" style="width: ${Math.min(100, job.progress)}%"></div>
          </div>
          <div class="job-foot mono">
            <span>${Math.round(job.progress)}% ${bytesInfo ? `· ${bytesInfo}` : ""}</span>
            <span>${escapeHtml(speedEta)}</span>
          </div>
          ${job.error ? `<div class="job-error mono">${escapeHtml(job.error)}</div>` : ""}
        </div>
      `;
    })
    .join("");
}

/* ==================== INSTALLED LIBRARY ==================== */
async function loadLibrary() {
  try {
    const [modelsData, nodesData] = await Promise.all([
      apiFetch("/api/models"),
      apiFetch("/api/custom-nodes"),
    ]);
    state.libraryModels = modelsData;
    state.libraryNodes = nodesData.nodes || [];

    $("nav-count-models").textContent = String(modelsData.totalCount || 0);
    $("lib-models-summary").textContent = `${modelsData.totalCount || 0} files · ${formatBytes(modelsData.totalBytes || 0)}`;
    $("lib-nodes-summary").textContent = `${state.libraryNodes.length} nodes`;

    renderLibraryModels();
    renderLibraryNodes();
  } catch (err) {
    toast(`อ่านข้อมูล Library ไม่สำเร็จ: ${err.message}`, "error");
  }
}

function renderLibraryModels() {
  const wrap = $("library-models-list");
  const cats = state.libraryModels?.categories || {};
  const q = state.librarySearch.trim().toLowerCase();

  const groupsHtml = Object.entries(cats)
    .map(([category, items]) => {
      const filtered = items.filter(
        (m) => !q || m.name.toLowerCase().includes(q) || category.toLowerCase().includes(q)
      );
      if (!filtered.length) return "";
      const catBytes = filtered.reduce((acc, m) => acc + (m.sizeBytes || 0), 0);
      return `
        <div class="lib-group">
          <div class="lib-group-head">
            <span class="mono">models/${escapeHtml(category)}</span>
            <span class="mono muted">${filtered.length} files · ${formatBytes(catBytes)}</span>
          </div>
          <div class="file-rows">
            ${filtered
              .map(
                (m) => `
              <div class="file-row">
                <div class="file-row-left">
                  <div class="file-row-info">
                    <div class="file-row-name mono">${escapeHtml(m.name)}</div>
                    <div class="file-row-sub mono">
                      <span>${formatBytes(m.sizeBytes)}</span>
                      <span>${escapeHtml(m.relativePath)}</span>
                    </div>
                  </div>
                </div>
                <div class="file-row-right">
                  <button type="button" class="btn btn-danger-ghost sm" data-delete-model="${escapeHtml(m.relativePath)}">Delete</button>
                </div>
              </div>
            `
              )
              .join("")}
          </div>
        </div>
      `;
    })
    .filter(Boolean)
    .join("");

  wrap.innerHTML =
    groupsHtml ||
    `<div class="empty-state"><strong>ยังไม่มีไฟล์โมเดลในเครื่อง</strong><span>เริ่มต้นได้ทันทีโดยเลือก Workflow จากหน้า Workflow Templates</span></div>`;
}

function renderLibraryNodes() {
  const wrap = $("library-nodes-list");
  if (!state.libraryNodes.length) {
    wrap.innerHTML = `<div class="empty-state" style="grid-column: 1/-1;"><strong>ไม่พบ Custom Nodes</strong></div>`;
    return;
  }
  wrap.innerHTML = state.libraryNodes
    .map(
      (n) => `
      <div class="node-card">
        <div>
          <div class="node-card-name">${escapeHtml(n.name)}</div>
          <span class="tag-pill ${n.installed ? "emerald" : ""}" style="margin-top:4px;">${n.installed ? "Installed" : "Pending Setup"}</span>
        </div>
        ${n.url ? `<a href="${escapeHtml(n.url)}" target="_blank" rel="noopener" class="mono">GitHub ↗</a>` : ""}
      </div>
    `
    )
    .join("");
}

/* ==================== REALTIME LOGS ==================== */
function matchesLogFilter(entry) {
  if (state.logLevel !== "all" && entry.level !== state.logLevel) return false;
  if (state.logSearch) {
    return (entry.text || "").toLowerCase().includes(state.logSearch);
  }
  return true;
}

function createLogRowElement(entry) {
  const row = document.createElement("div");
  row.className = `log-row level-${entry.level || "info"}`;
  const ts = document.createElement("span");
  ts.className = "log-ts";
  ts.textContent = entry.ts || "";
  const msg = document.createElement("span");
  msg.className = "log-msg";
  msg.textContent = entry.text || "";
  row.append(ts, msg);
  return row;
}

function renderAllLogs() {
  const term = $("log-terminal");
  const frag = document.createDocumentFragment();
  for (const entry of state.logs) {
    if (matchesLogFilter(entry)) {
      frag.appendChild(createLogRowElement(entry));
    }
  }
  term.replaceChildren(frag);
  if (state.autoScroll) scrollTerminalToBottom();
}

function appendLogEntry(entry) {
  state.logs.push(entry);
  if (state.logs.length > 1500) {
    state.logs.shift();
  }
  if (!matchesLogFilter(entry)) return;
  const term = $("log-terminal");
  term.appendChild(createLogRowElement(entry));
  while (term.childNodes.length > 1000) {
    term.removeChild(term.firstChild);
  }
  if (state.autoScroll) {
    scrollTerminalToBottom();
  }
}

function scrollTerminalToBottom() {
  const term = $("log-terminal");
  if (term) term.scrollTop = term.scrollHeight;
}

/* ==================== WEBSOCKET ==================== */
function connectWebSocket() {
  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  const url = `${protocol}//${window.location.host}/ws`;
  const dot = $("ws-live-dot");

  try {
    const ws = new WebSocket(url);
    state.ws = ws;

    ws.onopen = () => {
      state.wsReconnectAttempt = 0;
      dot?.classList.add("online");
    };

    ws.onmessage = (event) => {
      let msg;
      try {
        msg = JSON.parse(event.data);
      } catch {
        return;
      }

      switch (msg.type) {
        case "init":
          if (msg.data.comfyui) renderComfyStatus(msg.data.comfyui);
          if (msg.data.telemetry) renderTelemetry(msg.data.telemetry);
          if (msg.data.downloads) mergeJobs(msg.data.downloads);
          if (msg.data.nodeInstalls) {
            state.nodeJobs = msg.data.nodeInstalls;
            renderRegistryJobs();
          }
          if (msg.data.logs) {
            state.logs = msg.data.logs;
            renderAllLogs();
          }
          break;
        case "telemetry":
          renderTelemetry(msg.data);
          break;
        case "log_line":
          appendLogEntry(msg.data);
          break;
        case "download_update":
          upsertJob(msg.data);
          break;
        case "node_install_update":
          upsertNodeJob(msg.data);
          break;
        case "nodes_changed":
          loadLibrary();
          if (state.registryLoaded) loadRegistryNodes(state.registryPage);
          break;
        case "comfyui_status":
          renderComfyStatus(msg.data);
          break;
        case "models_changed":
          loadLibrary();
          if (state.selectedTemplates.size > 0) {
            resolveSelectedTemplates(Array.from(state.selectedTemplates));
          }
          break;
      }
    };

    ws.onclose = () => {
      dot?.classList.remove("online");
      state.wsReconnectAttempt++;
      const delay = Math.min(12000, 1500 * state.wsReconnectAttempt);
      setTimeout(connectWebSocket, delay);
    };

    ws.onerror = () => {
      dot?.classList.remove("online");
    };
  } catch (err) {
    console.error("WebSocket error:", err);
  }
}

/* ==================== EVENT BINDINGS & INIT ==================== */
function bindEvents() {
  // Navigation
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.dataset.view));
  });
  $("rail-active-download").addEventListener("click", () => switchView("queue"));

  // Promo banner dismiss (hides for current view only; reappears on refresh)
  localStorage.removeItem("dismiss_promo_ads2");
  $("btn-dismiss-promo").addEventListener("click", () => {
    $("promo-banner").hidden = true;
  });

  // ComfyUI controls
  $("btn-restart-comfyui").addEventListener("click", () => runComfyAction("restart"));
  $("btn-comfy-menu").addEventListener("click", (e) => {
    e.stopPropagation();
    const pop = $("comfy-popover");
    const isHidden = pop.hidden;
    pop.hidden = !isHidden;
    $("btn-comfy-menu").setAttribute("aria-expanded", String(isHidden));
  });
  $("menu-comfy-restart").addEventListener("click", () => runComfyAction("restart"));
  $("menu-comfy-start").addEventListener("click", () => runComfyAction("start"));
  $("menu-comfy-stop").addEventListener("click", () => runComfyAction("stop"));
  document.addEventListener("click", (e) => {
    if (!$("restart-split").contains(e.target)) {
      $("comfy-popover").hidden = true;
    }
  });

  // Templates controls
  $("btn-refresh-templates").addEventListener("click", () => loadTemplates(true));
  $("template-search").addEventListener("input", (e) => {
    state.searchQuery = e.target.value;
    state.visibleLimit = 48;
    renderTemplateGrid();
  });
  $("template-sort").addEventListener("change", (e) => {
    state.sortBy = e.target.value;
    renderTemplateGrid();
  });
  $("template-categories").addEventListener("click", (e) => {
    const btn = e.target.closest(".cat-pill");
    if (!btn) return;
    state.activeCategory = btn.dataset.cat;
    state.visibleLimit = 48;
    renderCategories();
    renderTemplateGrid();
  });
  $("template-grid").addEventListener("click", (e) => {
    if (e.target.closest("#card-create-custom-pack")) {
      openCustomPackModal(null);
      return;
    }
    const editPackBtn = e.target.closest("[data-edit-pack]");
    if (editPackBtn) {
      e.stopPropagation();
      openCustomPackModal(editPackBtn.dataset.editPack);
      return;
    }
    const delPackBtn = e.target.closest("[data-delete-pack]");
    if (delPackBtn) {
      e.stopPropagation();
      if (!delPackBtn.classList.contains("confirming")) {
        delPackBtn.classList.add("confirming");
        delPackBtn.textContent = "Confirm?";
        setTimeout(() => {
          if (delPackBtn.isConnected) {
            delPackBtn.classList.remove("confirming");
            delPackBtn.textContent = "Delete";
          }
        }, 3500);
        return;
      }
      const packId = delPackBtn.dataset.deletePack;
      const pack = state.customPacks.find((p) => p.id === packId);
      state.customPacks = state.customPacks.filter((p) => p.id !== packId);
      state.selectedTemplates.delete(`custom:${packId}`);
      if (state.activeCategory === "custom-packs" && state.customPacks.length === 0) {
        state.activeCategory = "all";
      }
      saveCustomPacksToStorage();
      renderCategories();
      renderTemplateGrid();
      updateSelectionDock();
      toast(`ลบชุดโมเดล "${pack?.title || ""}" แล้ว`);
      return;
    }
    const openLink = e.target.closest("[data-open-tpl]");
    if (openLink) {
      e.preventDefault();
      e.stopPropagation();
      handleOpenTemplateWithCheck(openLink.dataset.openTpl, openLink);
      return;
    }
    const inspectBtn = e.target.closest("[data-inspect-tpl]");
    if (inspectBtn) {
      e.stopPropagation();
      openTemplateModal(inspectBtn.dataset.inspectTpl);
      return;
    }
    const card = e.target.closest(".tpl-card[data-tpl]");
    if (card) {
      toggleTemplateSelection(card.dataset.tpl);
    }
  });
  $("template-grid").addEventListener("keydown", (e) => {
    if ((e.key === "Enter" || e.key === " ") && e.target.closest("#card-create-custom-pack")) {
      e.preventDefault();
      openCustomPackModal(null);
    }
  });

  // Custom Model Pack Modal bindings
  $("btn-close-custom-pack-modal").addEventListener("click", () => ($("custom-pack-modal").hidden = true));
  $("btn-cp-cancel").addEventListener("click", () => ($("custom-pack-modal").hidden = true));
  $("custom-pack-modal").addEventListener("click", (e) => {
    if (e.target === $("custom-pack-modal")) $("custom-pack-modal").hidden = true;
  });
  $("btn-cp-add-row").addEventListener("click", () => {
    const list = $("cp-rows-list");
    const row = createCustomPackRowEl("", "diffusion_models");
    list.appendChild(row);
    row.querySelector(".cp-url-input")?.focus();
  });
  $("custom-pack-form").addEventListener("submit", handleSaveCustomPack);
  $("btn-cp-delete").addEventListener("click", () => {
    if (!state.editingPackId) return;
    const btn = $("btn-cp-delete");
    if (!btn.classList.contains("confirming")) {
      btn.classList.add("confirming");
      btn.textContent = "ยืนยันการลบ?";
      setTimeout(() => {
        btn.classList.remove("confirming");
        btn.textContent = "Delete Pack";
      }, 3500);
      return;
    }
    const delKey = `custom:${state.editingPackId}`;
    state.customPacks = state.customPacks.filter((p) => p.id !== state.editingPackId);
    state.selectedTemplates.delete(delKey);
    saveCustomPacksToStorage();
    btn.classList.remove("confirming");
    btn.textContent = "Delete Pack";
    $("custom-pack-modal").hidden = true;
    renderCategories();
    renderTemplateGrid();
    updateSelectionDock();
    toast("ลบชุดโมเดลออกจากเบราว์เซอร์แล้ว");
  });
  $("btn-cp-export").addEventListener("click", () => {
    const blob = new Blob([JSON.stringify(state.customPacks, null, 2)], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "comfyui_custom_model_packs.json";
    a.click();
    URL.revokeObjectURL(a.href);
    toast(`ส่งออกชุดโมเดล ${state.customPacks.length} รายการเป็น JSON แล้ว`, "success");
  });
  $("cp-import-file").addEventListener("change", async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    try {
      const text = await file.text();
      const imported = JSON.parse(text);
      const list = Array.isArray(imported) ? imported : [imported];
      let added = 0;
      for (const item of list) {
        if (!item || !item.title || !Array.isArray(item.files) || !item.files.length) continue;
        const cleanFiles = item.files
          .filter((f) => f && f.url)
          .map((f) => {
            const url = normalizeHfUrlClient(f.url);
            const name = f.name || extractFilenameFromUrl(url);
            return { name, url, directory: f.directory || suggestModelDirectoryClient(url, "checkpoints") };
          })
          .filter((f) => f.name);
        if (!cleanFiles.length) continue;
        state.customPacks.unshift({
          id: `pack_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`,
          title: String(item.title).trim(),
          description: String(item.description || "").trim(),
          files: cleanFiles,
          createdAt: new Date().toISOString().slice(0, 10),
          updatedAt: new Date().toISOString().slice(0, 10),
        });
        added++;
      }
      if (added > 0) {
        saveCustomPacksToStorage();
        $("custom-pack-modal").hidden = true;
        renderCategories();
        renderTemplateGrid();
        toast(`นำเข้าชุดโมเดลสำเร็จ ${added} รายการ`, "success");
      } else {
        toast("ไม่พบข้อมูลชุดโมเดลที่ถูกต้องในไฟล์ JSON", "error");
      }
    } catch (err) {
      toast(`อ่านไฟล์ JSON ไม่สำเร็จ: ${err.message}`, "error");
    } finally {
      e.target.value = "";
    }
  });
  $("btn-load-more-templates").addEventListener("click", () => {
    state.visibleLimit += 48;
    renderTemplateGrid();
  });

  // Keyboard "/" focuses search on Templates view
  document.addEventListener("keydown", (e) => {
    if (e.key === "/" && state.view === "templates" && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) {
      e.preventDefault();
      $("template-search").focus();
    } else if (e.key === "Escape") {
      if (!$("custom-pack-modal").hidden) $("custom-pack-modal").hidden = true;
      else if (!$("missing-warn-modal").hidden) $("missing-warn-modal").hidden = true;
      else if (!$("template-modal").hidden) $("template-modal").hidden = true;
    }
  });

  // Missing Models Warning Modal bindings
  $("btn-close-warn-modal").addEventListener("click", () => ($("missing-warn-modal").hidden = true));
  $("btn-warn-cancel").addEventListener("click", () => ($("missing-warn-modal").hidden = true));
  $("missing-warn-modal").addEventListener("click", (e) => {
    if (e.target === $("missing-warn-modal")) $("missing-warn-modal").hidden = true;
  });
  $("btn-warn-open-anyway").addEventListener("click", () => {
    $("missing-warn-modal").hidden = true;
  });
  $("btn-warn-download-first").addEventListener("click", async () => {
    const name = state.warnTemplateName;
    const files = (state.warnMissingFiles || []).filter((f) => {
      const job = findJobForModel(f.directory, f.name);
      return !(job && (job.status === "downloading" || job.status === "queued"));
    });
    if (!name || !files.length) {
      $("missing-warn-modal").hidden = true;
      return;
    }
    const tpl = state.templates.find((t) => t.name === name);
    $("missing-warn-modal").hidden = true;
    try {
      const res = await apiFetch("/api/downloads", {
        method: "POST",
        body: JSON.stringify({
          items: files.map((f) => ({
            url: f.url,
            filename: f.name,
            directory: f.directory,
            source: "template",
            workflow_name: tpl?.title || name,
          })),
        }),
      });
      mergeJobs(res.jobs || []);
      // Select this template so the inline progress dock immediately tracks the download
      if (!state.selectedTemplates.has(name)) {
        toggleTemplateSelection(name);
      } else {
        renderDockPlan();
      }
      toast(`เริ่มดาวน์โหลด ${files.length} ไฟล์สำหรับ ${tpl?.title || name} แล้ว`, "accent");
    } catch (err) {
      toast(`เริ่มดาวน์โหลดไม่สำเร็จ: ${err.message}`, "error");
    }
  });

  // Selection Dock
  $("dock-workflow-chips").addEventListener("click", (e) => {
    const rm = e.target.closest("[data-remove-tpl]");
    if (rm) toggleTemplateSelection(rm.dataset.removeTpl);
  });
  $("btn-dock-clear").addEventListener("click", () => {
    state.selectedTemplates.clear();
    renderTemplateGrid();
    updateSelectionDock();
  });
  $("btn-dock-review").addEventListener("click", () => {
    state.dockDrawerOpen = !state.dockDrawerOpen;
    $("dock-drawer").hidden = !state.dockDrawerOpen;
  });
  $("btn-dock-close-drawer").addEventListener("click", () => {
    state.dockDrawerOpen = false;
    $("dock-drawer").hidden = true;
  });
  $("btn-dock-select-missing").addEventListener("click", () => {
    if (!state.resolvedPlan) return;
    state.selectedFileIds = new Set(
      (state.resolvedPlan.files || []).filter((f) => !f.installed).map((f) => f.id)
    );
    renderDockPlan();
  });
  $("dock-files-list").addEventListener("change", (e) => {
    const cb = e.target.closest("[data-dock-file]");
    if (!cb) return;
    if (cb.checked) state.selectedFileIds.add(cb.dataset.dockFile);
    else state.selectedFileIds.delete(cb.dataset.dockFile);
    renderDockPlan();
  });
  $("btn-dock-download").addEventListener("click", enqueueDockFiles);

  // Single Template Modal
  $("btn-close-modal").addEventListener("click", () => ($("template-modal").hidden = true));
  $("template-modal").addEventListener("click", (e) => {
    if (e.target === $("template-modal")) $("template-modal").hidden = true;
  });
  $("btn-modal-toggle-select").addEventListener("click", () => {
    if (!state.modalTemplate) return;
    toggleTemplateSelection(state.modalTemplate.name);
    $("btn-modal-toggle-select").textContent = state.selectedTemplates.has(state.modalTemplate.name)
      ? "Remove from Selection"
      : "Add to Selection";
  });
  $("btn-modal-download-now").addEventListener("click", async () => {
    const files = (state.modalResolved?.files || []).filter((f) => {
      const job = findJobForModel(f.directory, f.name);
      if (job && (job.status === "completed" || job.status === "skipped" || job.status === "downloading" || job.status === "queued")) {
        return false;
      }
      return !f.installed;
    });
    if (!files.length) return;
    const btn = $("btn-modal-download-now");
    btn.disabled = true;
    btn.textContent = "Starting...";
    try {
      const res = await apiFetch("/api/downloads", {
        method: "POST",
        body: JSON.stringify({
          items: files.map((f) => ({
            url: f.url,
            filename: f.name,
            directory: f.directory,
            source: "template",
            workflow_name: state.modalTemplate?.title,
          })),
        }),
      });
      mergeJobs(res.jobs || []);
      toast(`เริ่มดาวน์โหลด ${files.length} ไฟล์สำหรับ ${state.modalTemplate?.title}`, "accent");
      renderModalFilesAndStatus();
    } catch (err) {
      toast(err.message, "error");
      renderModalFilesAndStatus();
    }
  });

  // Downloaders tabs
  document.querySelectorAll("[data-dl-tab]").forEach((tab) => {
    tab.addEventListener("click", () => {
      const target = tab.dataset.dlTab;
      document.querySelectorAll("[data-dl-tab]").forEach((t) => t.classList.toggle("active", t === tab));
      document.querySelectorAll(".downloader-panel").forEach((p) => {
        p.classList.toggle("active", p.id === `panel-${target}`);
      });
    });
  });

  // Password reveal toggles
  document.querySelectorAll("[data-toggle-pw]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const inp = $(btn.dataset.togglePw);
      inp.type = inp.type === "password" ? "text" : "password";
    });
  });

  // Civitai & HF forms
  $("civitai-inspect-form").addEventListener("submit", handleCivitaiInspect);
  $("civitai-key").addEventListener("input", updateCivitaiDownloadGuards);
  $("btn-civitai-clear-key").addEventListener("click", updateCivitaiDownloadGuards);
  $("civitai-version-select").addEventListener("change", (e) => renderCivitaiVersionFiles(e.target.value));
  $("btn-civitai-direct").addEventListener("click", handleCivitaiDirectDownload);

  $("hf-inspect-form").addEventListener("submit", handleHfInspect);
  $("hf-file-filter").addEventListener("input", renderHfFiles);
  $("btn-hf-download-selected").addEventListener("click", enqueueHfSelected);

  // Comfy Registry bindings
  $("registry-search-form").addEventListener("submit", (e) => {
    e.preventDefault();
    state.registryQuery = $("registry-search-input").value.trim();
    state.registryMode = $("registry-search-mode").value;
    state.registrySort = $("registry-sort").value;
    document.querySelectorAll("[data-reg-q]").forEach((b) => {
      b.classList.toggle("active", b.dataset.regQ === state.registryQuery);
    });
    loadRegistryNodes(1);
  });
  $("registry-sort").addEventListener("change", (e) => {
    state.registrySort = e.target.value;
    loadRegistryNodes(1);
  });
  $("registry-search-mode").addEventListener("change", (e) => {
    state.registryMode = e.target.value;
    if (state.registryQuery) loadRegistryNodes(1);
  });
  $("registry-quick-chips").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-reg-q]");
    if (!btn) return;
    const q = btn.dataset.regQ || "";
    state.registryQuery = q;
    $("registry-search-input").value = q;
    document.querySelectorAll("[data-reg-q]").forEach((b) => b.classList.toggle("active", b === btn));
    loadRegistryNodes(1);
  });
  $("btn-reg-prev").addEventListener("click", () => {
    if (state.registryPage > 1) loadRegistryNodes(state.registryPage - 1);
  });
  $("btn-reg-next").addEventListener("click", () => {
    if (state.registryPage < state.registryTotalPages) loadRegistryNodes(state.registryPage + 1);
  });
  $("registry-github-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const url = $("registry-github-url").value.trim();
    if (!url) return;
    const btn = $("btn-registry-git-install");
    btn.disabled = true;
    try {
      const res = await apiFetch("/api/registry/install", {
        method: "POST",
        body: JSON.stringify({ repository: url }),
      });
      if (res.job) upsertNodeJob(res.job);
      $("registry-github-url").value = "";
      toast("เริ่ม clone & install custom node จาก GitHub แล้ว", "accent");
    } catch (err) {
      toast(err.message, "error");
    } finally {
      btn.disabled = false;
    }
  });
  $("registry-jobs-wrap").addEventListener("click", (e) => {
    if (e.target.closest("[data-jump-logs]")) switchView("logs");
  });
  $("btn-registry-restart-comfy").addEventListener("click", () => {
    $("registry-restart-banner").hidden = true;
    runComfyAction("restart");
  });
  $("btn-registry-dismiss-banner").addEventListener("click", () => {
    $("registry-restart-banner").hidden = true;
  });
  $("registry-grid").addEventListener("click", async (e) => {
    const installBtn = e.target.closest("[data-reg-install]");
    if (installBtn) {
      const node = state.registryNodes.find((n) => n.id === installBtn.dataset.regInstall);
      if (node) triggerRegistryInstall(node);
      return;
    }
    const removeBtn = e.target.closest("[data-reg-remove]");
    if (removeBtn) {
      if (!removeBtn.classList.contains("confirming")) {
        removeBtn.classList.add("confirming");
        removeBtn.textContent = "Confirm?";
        setTimeout(() => {
          if (removeBtn.isConnected) {
            removeBtn.classList.remove("confirming");
            removeBtn.textContent = "Remove";
          }
        }, 3500);
        return;
      }
      removeBtn.disabled = true;
      try {
        await apiFetch(`/api/registry/nodes/${encodeURIComponent(removeBtn.dataset.regRemove)}`, {
          method: "DELETE",
        });
        toast(`ลบ ${removeBtn.dataset.regRemove} แล้ว`, "success");
        loadRegistryNodes(state.registryPage);
        loadLibrary();
      } catch (err) {
        toast(err.message, "error");
        removeBtn.disabled = false;
      }
    }
  });

  // Queue actions
  $("btn-clear-finished").addEventListener("click", async () => {
    try {
      const res = await apiFetch("/api/downloads/finished", { method: "DELETE" });
      state.jobs = res.jobs || [];
      renderQueue();
      toast(`ล้างรายการที่เสร็จแล้ว ${res.removed || 0} รายการ`);
    } catch (err) {
      toast(err.message, "error");
    }
  });

  $("queue-list").addEventListener("click", async (e) => {
    const cancelBtn = e.target.closest("[data-job-cancel]");
    if (cancelBtn) {
      cancelBtn.disabled = true;
      try {
        const job = await apiFetch(`/api/downloads/${cancelBtn.dataset.jobCancel}/cancel`, { method: "POST" });
        upsertJob(job);
      } catch (err) {
        toast(err.message, "error");
      }
      return;
    }
    const retryBtn = e.target.closest("[data-job-retry]");
    if (retryBtn) {
      retryBtn.disabled = true;
      try {
        const job = await apiFetch(`/api/downloads/${retryBtn.dataset.jobRetry}/retry`, { method: "POST" });
        upsertJob(job);
      } catch (err) {
        toast(err.message, "error");
      }
    }
  });

  // Library tabs & actions
  document.querySelectorAll("[data-lib-tab]").forEach((tab) => {
    tab.addEventListener("click", () => {
      const target = tab.dataset.libTab;
      document.querySelectorAll("[data-lib-tab]").forEach((t) => t.classList.toggle("active", t === tab));
      document.querySelectorAll(".library-panel").forEach((p) => {
        p.classList.toggle("active", p.id === `panel-lib-${target}`);
      });
    });
  });
  $("btn-refresh-library").addEventListener("click", () => loadLibrary());
  $("library-search").addEventListener("input", (e) => {
    state.librarySearch = e.target.value;
    renderLibraryModels();
  });

  // Safe 2-click inline delete for installed models
  $("library-models-list").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-delete-model]");
    if (!btn) return;
    if (!btn.classList.contains("confirming")) {
      btn.classList.add("confirming");
      btn.textContent = "Confirm?";
      setTimeout(() => {
        if (btn.isConnected) {
          btn.classList.remove("confirming");
          btn.textContent = "Delete";
        }
      }, 3500);
      return;
    }

    btn.disabled = true;
    try {
      const res = await apiFetch("/api/models", {
        method: "DELETE",
        body: JSON.stringify({ relative_path: btn.dataset.deleteModel }),
      });
      toast(`ลบ ${res.deleted} แล้ว (คืนพื้นที่ ${formatBytes(res.freedBytes)})`, "success");
      loadLibrary();
      pollSystem();
    } catch (err) {
      toast(err.message, "error");
      btn.disabled = false;
    }
  });

  // Realtime Logs controls
  $("log-level-filters").addEventListener("click", (e) => {
    const btn = e.target.closest(".pill-btn");
    if (!btn) return;
    state.logLevel = btn.dataset.level;
    $("log-level-filters").querySelectorAll(".pill-btn").forEach((b) => b.classList.toggle("active", b === btn));
    renderAllLogs();
  });
  $("log-search").addEventListener("input", (e) => {
    state.logSearch = e.target.value.trim().toLowerCase();
    renderAllLogs();
  });
  $("log-autoscroll").addEventListener("change", (e) => {
    state.autoScroll = e.target.checked;
    if (state.autoScroll) scrollTerminalToBottom();
  });
  $("btn-clear-logs").addEventListener("click", () => {
    state.logs = [];
    $("log-terminal").replaceChildren();
  });
  $("btn-copy-logs").addEventListener("click", async () => {
    const text = state.logs.map((l) => `[${l.ts}] ${l.text}`).join("\n");
    try {
      await navigator.clipboard.writeText(text);
      toast("คัดลอก Log ไปยังคลิปบอร์ดแล้ว", "success");
    } catch {
      toast("ไม่สามารถคัดลอก Log ได้", "error");
    }
  });
}

function init() {
  // Load user-created Custom Model Packs from browser storage
  loadCustomPacksFromStorage();

  // Opt-in key storage with Clear button (unchecked by default)
  setupKeyStorageControl("civitai_api_key", "civitai-key", "civitai-remember", "btn-civitai-clear-key", "Civitai API Key");
  setupKeyStorageControl("hf_token", "hf-token", "hf-remember", "btn-hf-clear-key", "HF Access Token");

  populateDirectorySelect($("civitai-direct-folder"), "loras");
  renderEnvStatus(BOOT.envStatus);
  bindEvents();
  connectWebSocket();
  pollSystem();
  loadTemplates();
  loadLibrary();

  setInterval(pollSystem, 8000);
}

document.addEventListener("DOMContentLoaded", init);

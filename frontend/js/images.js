// ── Image Generation (OpenRouter or local GPU: real images, generate or edit) ──

let imagegenSourceB64 = '';  // data URL of a dropped/selected source image to alter, '' = pure generation
let imagegenSource = 'openrouter';  // 'openrouter' | 'local'
let imagegenLocalReady = false;     // true once /api/image-local/status says installed+gpu_active (or installed at all)

function setImagegenSource(src) {
  imagegenSource = src;
  document.getElementById('imagegen-src-openrouter').className = 'btn btn-sm ' + (src === 'openrouter' ? 'btn-accent' : 'btn-secondary');
  document.getElementById('imagegen-src-local').className = 'btn btn-sm ' + (src === 'local' ? 'btn-accent' : 'btn-secondary');
  document.getElementById('imagegen-local-setup').style.display = src === 'local' ? 'block' : 'none';
  if (src === 'local') checkImagegenLocalStatus();
}

async function checkImagegenLocalStatus() {
  const status = document.getElementById('imagegen-local-status');
  status.textContent = 'Checking hardware...';
  try {
    const r = await fetch(`${API}/api/image-local/status`);
    const d = await r.json();
    const gpuLine = d.gpu_name
      ? `${escHtml(d.gpu_name)} (${d.detected_backend}${d.vram_gb ? `, ${d.vram_gb} GB VRAM` : ''})`
      : 'No dedicated GPU detected — CPU only';
    if (d.installed && d.gpu_active) {
      imagegenLocalReady = true;
      status.innerHTML = `✓ Ready — ${gpuLine}, GPU acceleration confirmed.`;
    } else if (d.installed && d.cpu_only_fallback) {
      imagegenLocalReady = true;
      status.innerHTML = `⚠ Installed, but running on CPU only (no ${d.detected_backend} wheel available for this Python version) — generation will be slow. ${gpuLine}`;
    } else {
      imagegenLocalReady = false;
      status.innerHTML = `${gpuLine}<br><button class="btn btn-accent btn-sm" style="margin-top:6px" onclick="installImagegenLocal()" id="imagegen-install-btn">⬇ Install local image generation (~2-7 GB download)</button>`;
    }
  } catch (err) {
    status.textContent = 'Error checking status: ' + err.message;
  }
}

async function installImagegenLocal() {
  const btn = document.getElementById('imagegen-install-btn');
  const log = document.getElementById('imagegen-local-log');
  if (btn) { btn.disabled = true; btn.textContent = 'Installing...'; }
  log.style.display = 'block';
  log.textContent = '';
  try {
    const res = await fetch(`${API}/api/image-local/install`, { method: 'POST' });
    for await (const data of readNdjson(res)) {
      log.textContent += (data.text || '') + (data.text?.endsWith('\n') ? '' : '\n');
      log.scrollTop = log.scrollHeight;
    }
  } catch (err) {
    log.textContent += 'Error: ' + err.message + '\n';
  } finally {
    await checkImagegenLocalStatus();
  }
}

function handleImageGenDrop(event) {
  event.preventDefault();
  event.currentTarget.classList.remove('drag-over');
  const file = event.dataTransfer.files[0];
  if (file) loadImageGenSource(file);
}

function handleImageGenFileSelect(event) {
  const file = event.target.files[0];
  if (file) loadImageGenSource(file);
  event.target.value = ''; // allow re-selecting the same file later
}

function loadImageGenSource(file) {
  if (!file.type.startsWith('image/')) { alert('Not an image file.'); return; }
  const reader = new FileReader();
  reader.onload = () => {
    imagegenSourceB64 = reader.result; // data:image/...;base64,...
    document.getElementById('imagegen-source-preview').style.display = 'block';
    document.getElementById('imagegen-source-preview').innerHTML = `
      <div style="display:flex;align-items:center;gap:8px;margin:6px 0">
        <img src="${imagegenSourceB64}" style="max-height:80px;border-radius:6px;border:1px solid var(--border)">
        <span style="font-size:12px;color:var(--muted)">${escHtml(file.name)}</span>
        <button class="btn btn-secondary btn-sm" onclick="clearImageGenSource()">✕ Remove</button>
      </div>`;
    document.getElementById('imagegen-dropzone-text').textContent = '🖼️ Image loaded — drop another to replace it';
  };
  reader.readAsDataURL(file);
}

function clearImageGenSource() {
  imagegenSourceB64 = '';
  document.getElementById('imagegen-source-preview').style.display = 'none';
  document.getElementById('imagegen-source-preview').innerHTML = '';
  document.getElementById('imagegen-dropzone-text').textContent = '🖼️ Drop an image here to alter it, or click to browse (optional)';
}

async function doImageGen() {
  const prompt = document.getElementById('imagegen-prompt').value.trim();
  if (!prompt) return;
  if (imagegenSource === 'local' && !imagegenLocalReady) {
    alert('Local image generation isn\'t installed yet — click "Install local image generation" above first.');
    return;
  }
  const output = document.getElementById('imagegen-output');
  const btn = document.getElementById('imagegen-btn');
  const altering = !!imagegenSourceB64;
  const endpoint = imagegenSource === 'local' ? '/api/generate-image/local' : '/api/generate-image/openrouter';
  btn.disabled = true; btn.textContent = altering ? 'Altering...' : 'Generating...';
  output.innerHTML = `<div style="color:var(--muted)"><div class="thinking"><span></span><span></span><span></span></div> ${altering ? 'Altering image...' : 'Generating image...'}${imagegenSource === 'local' ? ' (first run also downloads the model — can take a few minutes)' : ''}</div>`;
  try {
    const res = await fetch(`${API}${endpoint}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ prompt, image_b64: imagegenSourceB64 })
    });
    const data = await res.json();
    if (!res.ok) {
      output.innerHTML = `<span class="stderr">Error: ${escHtml(data.detail || JSON.stringify(data))}</span>`;
      return;
    }
    output.dataset.b64 = data.b64_json;
    output.dataset.mediaType = data.media_type;
    const costLine = data.cost ? `<div style="font-size:11px;color:var(--muted)">Cost: $${data.cost.toFixed(4)}</div>` : '';
    output.innerHTML = `
      <div style="display:flex;flex-direction:column;gap:10px;align-items:flex-start">
        <img src="data:${data.media_type};base64,${data.b64_json}" style="max-width:100%;border-radius:8px;border:1px solid var(--border)">
        <div style="display:flex;gap:8px;align-items:center">
          <input type="text" id="imagegen-save-name" placeholder="filename (optional)" style="width:200px">
          <button class="btn btn-accent btn-sm" onclick="saveGeneratedImage()">💾 Save</button>
          <span id="imagegen-save-status" style="font-size:12px;color:var(--muted)"></span>
        </div>
        ${costLine}
      </div>`;
  } catch (err) {
    output.innerHTML = `<span class="stderr">Error: ${escHtml(err.message)}</span>`;
  } finally {
    // The !res.ok early return above (e.g. "No OpenRouter API key configured")
    // used to skip right past this, leaving the button stuck disabled on
    // "Generating..." forever even though the real error was already shown.
    btn.disabled = false; btn.textContent = 'Generate';
  }
}

async function saveGeneratedImage() {
  const output = document.getElementById('imagegen-output');
  const b64 = output.dataset.b64;
  if (!b64) return;
  const status = document.getElementById('imagegen-save-status');
  const filename = document.getElementById('imagegen-save-name').value.trim();
  status.textContent = 'Saving...';
  try {
    const r = await fetch(`${API}/api/generate-image/save`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ b64_json: b64, filename, media_type: output.dataset.mediaType || 'image/png' })
    });
    const data = await r.json();
    if (!r.ok) { status.textContent = 'Error: ' + (data.detail || 'unknown'); return; }
    status.textContent = `✓ Saved to ${data.path}`;
  } catch (err) {
    status.textContent = 'Error: ' + err.message;
  }
}

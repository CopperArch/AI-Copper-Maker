// ── Models Tab ─────────────────────────────────────────────────────────────────

async function loadCatalog() {
  try {
    const r = await fetch(`${API}/api/models/catalog`);
    const d = await r.json();
    catalog = d.catalog || [];
    renderModelsTab();
    checkModelFit(document.getElementById('model-select').value);
  } catch { catalog = []; }
  try {
    const r = await fetch(`${API}/api/models/cloud/details`);
    cloudModelDetails = (await r.json()).models || [];
    renderModelsTab();
  } catch { cloudModelDetails = []; }
  await loadModelRankings();
  renderModelsTab();
  loadLspStatus();
  try {
    const ram = await getRAMInfo();
    const note = document.getElementById('models-ram-note');
    if (note && ram.total_gb) note.textContent = `This machine has ${ram.total_gb} GB RAM (${ram.available_gb} GB free).`;
  } catch {}
  renderCloudProviders();
}

// Which upstream Local/Uncensored search live for install candidates — same
// three values the "Search Online" provider picker uses, kept in sync with
// it (see setModelSourceFilter). 'all' searches Ollama + Hugging Face +
// ModelScope together.
let modelSourceFilter = 'all';
// Cache of the last live search fired from the Local/Uncensored tabs, so
// renderModelsTab() (called on every 15s status poll, pull progress tick,
// etc.) can repaint the results it already has instead of re-fetching.
let inlineSearchResults = [];
let inlineSearchQuery = '';
let inlineSearchTimer = null;

function setCatalogFilter(filter, btn) {
  catalogFilter = filter;
  document.querySelectorAll('.filter-btn').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  renderModelsTab();
  triggerInlineSearch();
}

function setModelSourceFilter(v) {
  modelSourceFilter = v;
  triggerInlineSearch();
}

function onCatalogSearchInput() {
  renderModelsTab();
  // Debounced — the search box fires this on every keystroke, but each
  // keystroke firing a live HTTP round-trip to ollama.com/huggingface.co/
  // modelscope.cn would hammer all three on every character typed.
  clearTimeout(inlineSearchTimer);
  inlineSearchTimer = setTimeout(triggerInlineSearch, 400);
}

// Populates inlineSearchResults for the Local/Uncensored tabs' "Available to
// install" section — same /api/models/search endpoint the standalone
// "Search Online" panel uses, just rendered inline instead of requiring a
// scroll down the page. Local has no useful default query (there's nothing
// sensible to search for until the user types something); Uncensored
// defaults to "abliterated uncensored" so the tab shows live results
// immediately instead of starting empty.
async function triggerInlineSearch() {
  if (catalogFilter !== 'local' && catalogFilter !== 'uncensored') return;
  const typed = (document.getElementById('catalog-search')?.value || '').trim();
  const q = typed || (catalogFilter === 'uncensored' ? 'abliterated uncensored' : '');
  if (!q) { inlineSearchResults = []; inlineSearchQuery = ''; renderModelsTab(); return; }
  inlineSearchQuery = q;
  try {
    const r = await fetch(`${API}/api/models/search?q=${encodeURIComponent(q)}&provider=${modelSourceFilter}`);
    const d = await r.json();
    let results = d.results || [];
    if (catalogFilter === 'uncensored') results = results.filter(m => UNCENSORED_RE.test(m.name) || UNCENSORED_RE.test(m.desc || ''));
    if (inlineSearchQuery === q) { inlineSearchResults = results; renderModelsTab(); }
  } catch { inlineSearchResults = []; renderModelsTab(); }
}

// Results of a manual /api/models/scan-disk run (Local tab) — a full home-
// directory walk is real work, so this only fires on a button click, never
// on the routine 15s status poll/re-render.
let diskScanResults = [];
let diskScanning = false;

async function scanDiskForModels() {
  diskScanning = true;
  renderModelsTab();
  try {
    const r = await fetch(`${API}/api/models/scan-disk`);
    const d = await r.json();
    diskScanResults = d.results || [];
  } catch { diskScanResults = []; }
  diskScanning = false;
  renderModelsTab();
}

async function linkLocalModel(path, btn) {
  if (btn) { btn.disabled = true; btn.textContent = 'Linking…'; }
  try {
    const r = await fetch(`${API}/api/models/link-local`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path }),
    });
    const d = await r.json();
    if (!d.success) { alert('Could not link that model in — see the backend log.'); if (btn) { btn.disabled = false; btn.textContent = 'Link into LM Studio'; } return; }
    diskScanResults = diskScanResults.filter(m => m.path !== path);
    await loadModels();
    await loadModelRankings();
  } catch (err) {
    alert(`Could not link: ${err.message}`);
    if (btn) { btn.disabled = false; btn.textContent = 'Link into LM Studio'; }
  }
}

function diskScanSectionHtml() {
  let html = `<h3 class="models-section-title">🔍 Found on disk <span>GGUF files anywhere in your home directory or a mounted drive, not just Ollama/LM Studio's own stores</span></h3>`;
  html += `<button class="btn btn-secondary btn-sm" onclick="scanDiskForModels()" ${diskScanning ? 'disabled' : ''} style="margin-bottom:8px">${diskScanning ? 'Scanning…' : '🔍 Scan disk for models'}</button>`;
  if (diskScanResults.length) {
    html += diskScanResults.map(m => `
      <div class="model-card" id="disk-${escHtml(m.path.replace(/[^a-zA-Z0-9]/g, '_'))}">
        <div class="model-info">
          <div class="model-name">${escHtml(m.name)} <span class="model-badge">On disk</span></div>
          <div class="model-desc">${escHtml(m.path)}</div>
          ${m.size_gb ? `<div class="model-size">${m.size_gb} GB</div>` : ''}
        </div>
        <div style="display:flex;flex-direction:column;gap:6px;align-items:flex-end">
          <button class="btn btn-accent btn-sm" onclick="linkLocalModel(${jsArg(m.path)}, this)">Link into LM Studio</button>
        </div>
      </div>`).join('');
  }
  return html;
}

// Shared row renderer for any live /api/models/search result — used by the
// standalone "Search Online" panel and by the Local/Uncensored tabs' inline
// "Available to install" section, so both stay visually and behaviorally
// identical instead of drifting apart as two hand-maintained templates.
function onlineResultCardHtml(m, idPrefix) {
  const installed = (m.provider === 'lmstudio' ? installedModelsLmstudio : installedModels)
    .some(im => im === m.name || im.startsWith(m.name.split(':')[0] + ':'));
  // Card-wrapper id is prefixed (idPrefix) so the same model can render in
  // both the standalone "Search Online" panel and the inline Local/
  // Uncensored section without a duplicate DOM id. The pull-tracking id
  // below deliberately is NOT prefixed — it has to match pullModel()'s own
  // internal `modelName.replace(/[:.\/]/g, '_')` exactly, character-class
  // and all, or activePulls[pullId] here and the entry pullModel() actually
  // writes are two different keys and this card can never see its own
  // download's progress (confirmed live: that mismatch, combined with this
  // function never reading activePulls at all, is why the progress bar
  // vanished on the next 15s status-poll re-render — the poll rebuilds this
  // card from scratch with nothing keeping the bar alive).
  const wrapperId = idPrefix + m.name.replace(/[^a-zA-Z0-9]/g, '_');
  const pullId = m.name.replace(/[:.\/]/g, '_');
  const sourceLabel = m.provider === 'ollama' ? 'Ollama' : m.source === 'modelscope' ? 'ModelScope' : 'Hugging Face';
  const providerBadge = `<span class="model-badge">${sourceLabel}</span>`;
  // escHtml on the name covers both the visible text AND the onclick args —
  // browsers HTML-decode an attribute's value before handing it to the JS
  // parser, so an unescaped quote in a model id could otherwise break out of
  // the single-quoted argument and inject script (model ids come from three
  // external, untrusted search APIs).
  const safeName = escHtml(m.name);
  const pull = activePulls[pullId];
  const pullHtml = !pull ? '' : pull.error
    ? `<span style="color:var(--danger)">${pull.cancelled ? 'Cancelled' : `Error: ${escHtml(pull.error)}`}</span>`
    : `<progress max="100" value="${pull.pct || 0}" id="pb-${pullId}"></progress><div id="pstatus-${pullId}">${escHtml(pull.status || 'Starting download...')}</div>
       <button class="btn btn-secondary btn-sm" onclick="cancelPull('${pullId}')" style="margin-top:4px">✕ Cancel</button>`;
  return `
    <div class="model-card" id="card-${wrapperId}">
      <div class="model-info">
        <div class="model-name">${safeName} ${providerBadge}</div>
        <div class="model-desc">${escHtml(m.desc)}${m.size_label ? ' · ' + escHtml(m.size_label) : ''}</div>
        <div class="pull-progress" id="progress-${pullId}">${pullHtml}</div>
      </div>
      <div style="display:flex;flex-direction:column;gap:6px;align-items:flex-end">
        ${installed
          ? `<span class="model-status">Installed</span>`
          : `<button class="btn btn-accent btn-sm" onclick="pullModel(${jsArg(m.name)}, document.getElementById('progress-${pullId}'), '${m.provider}', '${m.source || ''}')">Install</button>`
        }
      </div>
    </div>`;
}

// Renders the live inlineSearchResults (see triggerInlineSearch) as an
// "Available to install" section under the Local/Uncensored tabs — same
// results/markup as the standalone "Search Online" panel further down the
// page, just surfaced where the source dropdown next to it actually is.
function onlineResultsSectionHtml() {
  const sub = catalogFilter === 'uncensored'
    ? 'live Ollama/Hugging Face/ModelScope results, filtered to uncensored/abliterated'
    : 'live results from the source picker above — type in the search box to narrow';
  let html = `<h3 class="models-section-title">🌐 Available to install <span>${sub}</span></h3>`;
  if (!inlineSearchQuery) {
    html += emptyNoteHtml('Type in the search box above to find more models to install.');
  } else if (!inlineSearchResults.length) {
    html += emptyNoteHtml(`Searching or no results for "${escHtml(inlineSearchQuery)}"…`);
  } else {
    html += inlineSearchResults.map(m => onlineResultCardHtml(m, 'inline_')).join('');
  }
  return html;
}
function emptyNoteHtml(msg) { return `<p style="font-size:13px;color:var(--muted)">${msg}</p>`; }

// opencode-style sectioned model browser: Local / Uncensored / Free / Paid.
const UNCENSORED_RE = /abliterat|uncensor|dolphin|unaligned|euryale|mythomax|noromaid|huihui/i;

function renderModelsTab() {
  const el = document.getElementById('catalog-list');
  if (!el) return;
  // A periodic rebuild (15s status poll, pull-progress ticks, etc.)
  // replaces this whole list's innerHTML — including any <select> a Paid-
  // tier "choose a model" picker (gateway-model-select-*) renders inline.
  // Tearing that DOM node out and rebuilding a new one while its dropdown
  // is actually open force-closes it with nothing chosen (reported as a
  // "submenu... closes without me choosing" while scrolling — scrolling
  // was just the coincidence of when the 15s tick landed, not the cause).
  // Skip this rebuild entirely while focus is on a <select> in here; the
  // next tick (after the user picks something and focus moves on) repaints
  // normally.
  if (document.activeElement?.tagName === 'SELECT' && el.contains(document.activeElement)) return;
  const search = (document.getElementById('catalog-search')?.value || '').toLowerCase();
  const matchesSearch = (name, desc = '') =>
    !search || name.toLowerCase().includes(search) || (desc || '').toLowerCase().includes(search);
  const isInstalled = (name, provider = 'ollama') => {
    const list = provider === 'lmstudio' ? installedModelsLmstudio
                 : provider === 'llama-cpp' ? installedModelsLlamaCpp
                 : provider === 'airllm' ? installedModelsAirllm
                 : installedModels;
    return list.some(im => im === name || im.startsWith(name.split(':')[0] + ':'));
  };

  const sectionTitle = (icon, title, sub) =>
    `<h3 class="models-section-title">${icon} ${title}<span>${sub}</span></h3>`;

  const card = (m) => {
    const rank = modelRankMap[m.name] || 0;
    const provider = m.provider || 'ollama';
    // OpenRouter (and any other cloud-only source) has no local install step —
    // there's nothing to "Pull", it's always just callable via API key. Only
    // Ollama/LM Studio models go through isInstalled()'s local-disk check.
    const isCloudOnly = provider === 'openrouter';
    const installed = !isCloudOnly && isInstalled(m.name, provider);
    const id = m.name.replace(/[:.\/]/g, '_');
    const sizeLabel = m.size_gb == null ? '' : m.size_gb >= 20 ? `${m.size_gb} GB — needs CPU offload` : `${m.size_gb} GB`;
    const providerBadge = `<span class="model-badge">${provider === 'lmstudio' ? 'LM Studio' : provider === 'llama-cpp' ? 'llama.cpp' : provider === 'airllm' ? 'AirLLM' : provider === 'openrouter' ? 'OpenRouter' : 'Ollama'}</span>`;
    const rankBadge = rank !== 0 ? `<span class="model-badge" style="background:var(--accent);color:#fff;padding:2px 6px;border-radius:4px;font-size:10px;margin-left:4px">#${rank}</span>` : '';
    const updatable = provider === 'ollama' && modelUpdates[m.name];
    const ctx = provider === 'ollama' && modelContextLengths[m.name]
      ? `<div class="model-size">${(modelContextLengths[m.name] / 1024).toFixed(0)}k context</div>` : '';
    const pull = activePulls[id];
    const pullHtml = !pull ? '' : pull.error
      ? `<span style="color:var(--danger)">${pull.cancelled ? 'Cancelled' : `Error: ${escHtml(pull.error)}`}</span>`
      : `<progress max="100" value="${pull.pct || 0}" id="pb-${id}"></progress><div id="pstatus-${id}">${escHtml(pull.status || 'Starting download...')}</div>
         <button class="btn btn-secondary btn-sm" onclick="cancelPull('${id}')" style="margin-top:4px">✕ Cancel</button>`;
    let statusAndAction;
    if (isCloudOnly) {
      statusAndAction = `
        <span class="model-status">Free${m.context ? ` · ${Math.round(m.context / 1000)}k context` : ''}</span>
        <button class="btn btn-accent btn-sm" onclick="pickCloudModel(${jsArg(m.name)})">Use</button>`;
    } else if (installed) {
      statusAndAction = `
        <span class="model-status">Installed</span>
        ${provider === 'ollama'
          ? `${updatable ? `<button class="btn btn-accent btn-sm" onclick="pullModel(${jsArg(m.name)}, document.getElementById('progress-${escHtml(id)}'))">⬆ Update</button>
             <button class="btn btn-secondary btn-sm" onclick="dismissModelUpdate(${jsArg(m.name)})" title="Skip this build">✕</button>` : ''}
             <button class="btn ${updatable ? 'btn-secondary' : 'btn-accent'} btn-sm" onclick="useModel(${jsArg(m.name)})">Use</button>
             <button class="btn btn-secondary btn-sm" onclick="deleteModel(${jsArg(m.name)})">Remove</button>`
          : provider === 'airllm'
          ? `<button class="btn btn-accent btn-sm" onclick="useModel(${jsArg(m.name)}, 'airllm')">Use</button>
             <button class="btn btn-secondary btn-sm" onclick="unloadAirllmModel()" title="Frees the model from the AirLLM server (VRAM/RAM)">Unload</button>`
          : `<button class="btn btn-accent btn-sm" onclick="useModel(${jsArg(m.name)}, 'lmstudio')">Use</button>
             <button class="btn btn-secondary btn-sm" onclick="deleteModel(${jsArg(m.name)}, 'lmstudio')">Remove</button>`}`;
    } else {
      statusAndAction = `
        <span class="model-status not-installed">Not installed</span>
        <button class="btn btn-accent btn-sm" onclick="pullModel(${jsArg(m.name)}, document.getElementById('progress-${escHtml(id)}'), '${provider}')">Pull</button>`;
    }
    return `
      <div class="model-card" id="card-${id}">
        <div class="model-info">
          <div class="model-name">${isCloudOnly ? `<button class="link-btn" onclick="pickCloudModel(${jsArg(m.name)})">${escHtml(m.label)}</button>` : escHtml(m.name)} ${providerBadge}${rankBadge}</div>
          <div class="model-desc">${escHtml(m.desc)}</div>
          ${sizeLabel ? `<div class="model-size">${escHtml(sizeLabel)}</div>` : ''}
          ${ctx}
          <div class="pull-progress" id="progress-${id}">${pullHtml}</div>
        </div>
        <div style="display:flex;flex-direction:column;gap:6px;align-items:flex-end">
          ${updatable ? '<span class="update-badge">⬆ Update available</span>' : ''}
          ${statusAndAction}
        </div>
      </div>`;
  };

  const emptyNote = (msg) =>
    `<p style="font-size:13px;color:var(--muted)">${msg}</p>`;
  // Rank badges (#1, #2, ...) are only meaningful if the list is actually
  // sorted by rank — otherwise a lower-numbered badge can render below a
  // higher-numbered one. Unranked models (rank 0) sort last.
  const byRank = (a, b) => (modelRankMap[a.name] || Infinity) - (modelRankMap[b.name] || Infinity);
  let html = '';

  if (catalogFilter === 'local') {
    const catalogByName = new Map(catalog.map(c => [c.name, c]));
    const rows = [];
    for (const n of installedModels) {
      const c = catalogByName.get(n) || catalog.find(c => n.startsWith(c.name.split(':')[0] + ':')) || {};
      rows.push({ name: n, desc: c.desc || 'Custom / unlisted model', size_gb: c.size_gb ?? null, category: c.category || 'general', provider: 'ollama' });
    }
    for (const n of installedModelsLmstudio) {
      rows.push({ name: n, desc: 'LM Studio model (local, on this machine)', size_gb: null, category: 'general', provider: 'lmstudio' });
    }
    for (const n of installedModelsLlamaCpp) {
      rows.push({ name: n, desc: 'llama.cpp model (local, on this machine)', size_gb: null, category: 'general', provider: 'llama-cpp' });
    }
    for (const n of installedModelsAirllm) {
      rows.push({ name: n, desc: 'AirLLM model (big models streamed layer-by-layer onto the GPU — small VRAM, long context, slow)', size_gb: null, category: 'general', provider: 'airllm' });
    }
    const filtered = rows.filter(r => matchesSearch(r.name, r.desc)).sort(byRank);
    html += sectionTitle('💾', 'Local', 'installed on this machine — private, no per-token cost');
    html += airllmPanelHtml();
    html += filtered.length
      ? filtered.map(card).join('')
      : emptyNote('No local models installed yet — pull one from Free or Uncensored.');
    html += diskScanSectionHtml();
    html += onlineResultsSectionHtml();
  }

  else if (catalogFilter === 'uncensored') {
    const rows = [];
    for (const n of installedModels) {
      if (UNCENSORED_RE.test(n)) {
        const c = catalog.find(c => c.name === n) || {};
        rows.push({ name: n, desc: c.desc || 'Uncensored model (installed)', size_gb: c.size_gb ?? null, category: 'uncensored', provider: 'ollama' });
      }
    }
    for (const n of installedModelsLmstudio) {
      if (UNCENSORED_RE.test(n)) rows.push({ name: n, desc: 'LM Studio model (local, on this machine)', size_gb: null, category: 'uncensored', provider: 'lmstudio' });
    }
    for (const n of installedModelsLlamaCpp) {
      if (UNCENSORED_RE.test(n)) rows.push({ name: n, desc: 'llama.cpp model (local, on this machine)', size_gb: null, category: 'uncensored', provider: 'llama-cpp' });
    }
    for (const n of installedModelsAirllm) {
      if (UNCENSORED_RE.test(n)) rows.push({ name: n, desc: 'AirLLM model (local, streamed layer-by-layer)', size_gb: null, category: 'uncensored', provider: 'airllm' });
    }
    for (const c of catalog) {
      if (c.category === 'uncensored' && !rows.some(r => r.name === c.name))
        rows.push({ ...c });
    }
    const filtered = rows.filter(r => matchesSearch(r.name, r.desc));
    html += sectionTitle('🔓', 'Uncensored', 'abliterated / no-refusal models — installed ones and pull-able picks');
    html += filtered.length
      ? filtered.map(card).join('')
      : emptyNote('No uncensored models match — try "huihui-ai" or "abliterated" below.');
    html += onlineResultsSectionHtml();
  }

else if (catalogFilter === 'free') {
     const rows = catalog.filter(c => c.category !== 'uncensored');
     const filtered = rows.filter(r => matchesSearch(r.name, r.desc));
     const localRows = filtered.sort(byRank);
     const onlineRows = freeModels.filter(m => matchesSearch(`${m.name} ${m.label}`, m.desc)).map(m => ({ ...m, provider: 'openrouter' }));
     html += sectionTitle('🆓', 'Free', 'open-weight models — free to download, free to run, yours forever');
     if (onlineRows.length) {
       html += `<h3 class="models-section-title">☁️ Online Free <span>nothing to download — ${providers.openrouter?.configured ? 'pick one and go' : 'sign in to OpenRouter once, then pick one and go'}; OpenRouter limits how much you can send a day</span></h3>`;
       html += onlineRows.map(card).join('');
     }
     if (localRows.length) {
       html += `<h3 class="models-section-title">📥 Local Install <span>free to download, run locally on Ollama — no API key needed</span></h3>`;
       html += localRows.map(card).join('');
     }
     if (!localRows.length && !onlineRows.length) {
       html += emptyNote('No free models match your search.');
     }
   }

  else if (catalogFilter === 'paid') {
    html += sectionTitle('💳', 'Paid', 'cloud providers, budget-capped — "in" is what you send it (your message + history), "out" is what it writes back; out usually costs several times more per token than in');
    const rows = cloudModelDetails.filter(r => matchesSearch(`${r.provider} ${r.model}`));
    html += rows.length
      ? rows.map(r => {
        // OpenRouter/NanoGPT/haimaker.ai/Perplexity each proxy multiple
        // models behind one key, unlike Claude/ChatGPT/Gemini which have
        // exactly one fixed model — give them a picker instead of a static
        // name, defaulting to whatever's currently selected (persisted
        // server-side via setGatewayModel()).
        const isGateway = Array.isArray(r.models);
        const selectId = `gateway-model-select-${r.provider}`;
        // <option> can't hold rich markup, so price/Free goes straight into
        // the label text — live pricing where the provider has an endpoint
        // for it (see GATEWAY_LIVE_PRICING_FETCHERS on the backend), not a
        // hardcoded guess.
        const optionLabel = (m) => m.is_free
          ? `${m.label} — Free`
          : `${m.label}${m.input_per_mtok != null ? ` — ≈$${m.input_per_mtok.toFixed(2)}/$${m.output_per_mtok.toFixed(2)} per M` : ''}`;
        const modelField = isGateway
          ? `<select id="${selectId}" onchange="setGatewayModel('${r.provider}', this.value)" style="margin-top:4px;font-size:12px;padding:4px 6px">
              ${r.models.map(m => `<option value="${escHtml(m.model)}" ${m.model === r.model ? 'selected' : ''}>${escHtml(optionLabel(m))}</option>`).join('')}
            </select>`
          : `<span class="model-badge">${escHtml(r.model)}</span>`;
        const useOnclick = isGateway
          ? `useCloudModel('${r.provider}/' + document.getElementById('${selectId}').value)`
          : `useCloudModel('${escHtml(r.provider + '/' + r.model)}')`;
        // Once a key is in, show what's actually left this month — this was
        // silently broken before (see /api/cost/summary's fix note): the
        // frontend called it with a GET, the backend only accepted POST, so
        // it 404'd/405'd every time and nothing was ever shown.
        const budgetHtml = r.budget && r.budget.budget > 0
          ? (() => {
              const b = r.budget;
              const blendedPerTok = ((r.input_per_mtok || 0) + (r.output_per_mtok || 0) * 3) / 4 / 1_000_000;
              const estTokens = blendedPerTok > 0 ? Math.floor(b.remaining / blendedPerTok) : null;
              const resetLabel = b.period ? new Date(b.period + '-01T00:00:00').toLocaleString('default', { month: 'short', year: 'numeric' }) : '';
              return `<div style="font-size:11px;color:var(--muted);margin-top:4px">
                ≈$${b.spent.toFixed(2)} spent of $${b.budget.toFixed(2)} this month (${b.percent_left}% left)
                ${estTokens != null ? `· ≈${estTokens.toLocaleString()} tokens left at this rate` : ''}
                ${resetLabel ? ` · resets after ${resetLabel}` : ''}
              </div>`;
            })()
          : '';
        return `
        <div class="model-card">
          <div class="model-info">
            <div class="model-name"><button class="link-btn" onclick="connectProvider('${r.provider}')">${escHtml(r.label)}</button> ${isGateway ? '' : modelField}</div>
            ${isGateway ? modelField : ''}
            <div class="model-desc">${r.input_per_mtok === 0 && r.output_per_mtok === 0 ? 'Free' : `≈$${r.input_per_mtok?.toFixed(2) ?? '—'} in / $${r.output_per_mtok?.toFixed(2) ?? '—'} out per 1M tokens`}</div>
            ${budgetHtml}
          </div>
          <div style="display:flex;flex-direction:column;gap:6px;align-items:flex-end">
            <span class="model-status ${r.configured ? '' : 'not-installed'}">${r.configured ? 'Key configured' : 'No API key'}</span>
            ${r.configured
              ? `<button class="btn btn-accent btn-sm" onclick="${useOnclick}">Use</button>`
              : `<button class="btn btn-accent btn-sm" onclick="connectProvider('${r.provider}')">${providers[r.provider]?.sign_in ? 'Sign in' : 'Get a key'}</button>`}
          </div>
        </div>`;
      }).join('')
      : emptyNote('No cloud models match your search.');
  }

  el.innerHTML = html;
}

function useCloudModel(name) {
  const sel = document.getElementById('model-select');
  // The OpenRouter picker's onchange saves the new choice and refreshes this
  // select's Cloud optgroup, but that's an async round-trip — if Use is
  // clicked before it lands, the option for the just-picked model may not
  // exist here yet. Add it on the fly rather than silently doing nothing.
  if (![...sel.options].some(o => o.value === name)) {
    let group = sel.querySelector('optgroup[label="Cloud"]');
    if (!group) { group = document.createElement('optgroup'); group.label = 'Cloud'; sel.appendChild(group); }
    const opt = document.createElement('option');
    opt.value = name; opt.textContent = name;
    group.appendChild(opt);
  }
  sel.value = name;
  localStorage.setItem('selectedModel', name);
  keepModelLoaded(name);
  switchTab('chat');
}

async function setGatewayModel(provider, model) {
  await fetch(`${API}/api/config`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ [`${provider}_model`]: model })
  }).catch(() => {});
  try {
    const r = await fetch(`${API}/api/models/cloud/details`);
    cloudModelDetails = (await r.json()).models || [];
  } catch {}
  renderModelsTab();
  await loadModels(); // refreshes #model-select's Cloud optgroup to the new choice
}

// The chip must say what the backend actually verified, never a theory:
// "available" = every executable in the server's chain exists in the
// container; "not installed" = part of the chain is missing; "fails to
// start" = present but the last start errored. The "test" button runs a
// live initialize→shutdown handshake so a normal user can see proof.
const LSP_STATE_LABELS = {
  running: "Running", available: "Available",
  missing: "Not installed", error: "Fails to start",
};

async function lspTest(name, btn) {
  btn.disabled = true;
  const old = btn.textContent;
  btn.textContent = "…";
  try {
    const r = await fetch(`${API}/api/lsp/check`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ servers: [name] }),
    });
    const res = ((await r.json()).servers || [])[0] || {};
    btn.textContent = res.ok ? "✓" : "✗";
    btn.title = res.ok
      ? `${name} started and finished an LSP handshake in ${res.ms}ms`
      : `${name}: ${res.error}`;
    btn.classList.toggle("lsp-test-ok", !!res.ok);
    btn.classList.toggle("lsp-test-fail", !!res.error);
  } catch (e) {
    btn.textContent = "✗";
    btn.title = String(e);
    btn.classList.add("lsp-test-fail");
  }
  setTimeout(() => {
    btn.textContent = old; btn.disabled = false; btn.title = "";
    btn.classList.remove("lsp-test-ok", "lsp-test-fail");
  }, 6000);
}

async function installLsp() {
  const btn = document.getElementById('lsp-install');
  const status = document.getElementById('lsp-install-status');
  btn.disabled = true;
  try {
    const res = await fetch(`${API}/api/lsp/install`, { method: 'POST' });
    for await (const data of readNdjson(res)) status.textContent = data.text || data.error;
  } catch (e) {
    status.textContent = `Could not install them: ${e.message}`;
  }
  btn.disabled = false;
  loadLspStatus();
}

async function loadLspStatus() {
  const el = document.getElementById('lsp-status-list');
  if (!el) return;
  if (!el.dataset.lspBound) {
    el.dataset.lspBound = "1";
    el.addEventListener("click", e => {
      const btn = e.target.closest(".lsp-test");
      if (btn) lspTest(btn.dataset.lsp, btn);
    });
  }
  try {
    const [r, rStale] = await Promise.all([
      fetch(`${API}/api/lsp/status`),
      fetch(`${API}/api/lsp/staleness`).catch(() => null),
    ]);
    const d = await r.json();
    if (!d.enabled) {
      el.innerHTML = '<span class="lsp-chip lsp-off">LSP disabled — set "lsp": true in config.json</span>';
      return;
    }
    document.getElementById('lsp-install').style.display = d.servers.some(s => s.state === 'missing') ? '' : 'none';
    let staleByName = {};
    if (rStale) { try { for (const s of (await rStale.json()).servers || []) staleByName[s.name] = s; } catch {} }
    el.innerHTML = d.servers.map(s => {
      const v = staleByName[s.name];
      const versionNote = v?.installed ? ` (${escHtml(v.installed)})` : '';
      const updateBadge = v?.update_available ? ` <span title="Latest: ${escHtml(v.latest)}">⬆</span>` : '';
      const label = LSP_STATE_LABELS[s.state] || s.state;
      const tip = `${escHtml(s.reason)} — runs \`${escHtml(s.command.join(' '))}\`${v?.latest ? ` — latest available: ${escHtml(v.latest)}` : ''}`;
      return `<span class="lsp-group"><span class="lsp-chip lsp-${s.state}" title="${tip}">${escHtml(s.name)} · ${label}${versionNote}${updateBadge}</span>` +
        `<button class="lsp-test" data-lsp="${escHtml(s.name)}" title="Run a live LSP start-up test">test</button></span>`;
    }).join('') || '<span class="lsp-chip">no servers configured</span>';
  } catch {
    el.innerHTML = '<span class="lsp-chip">status unavailable</span>';
  }
}

async function renderCloudProviders() {
  const el = document.getElementById('cloud-providers-list');
  if (!el) return;
  try {
    if (!Object.keys(providers).length) await loadProviders();
    el.innerHTML = Object.entries(providers).map(([id, p]) => `
      <div class="model-card" id="cloud-card-${id}">
        <div class="model-info">
          <div class="model-name">${p.key_url ? `<a href="${escHtml(p.key_url)}" target="_blank" rel="noopener noreferrer" title="Open the page where you get a key">${escHtml(p.label)} ↗</a>` : escHtml(p.label)}</div>
          <div class="model-desc">${p.configured ? '✓ API key configured' : 'No API key set'}</div>
        </div>
        <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;justify-content:flex-end">
          ${p.sign_in ? `<button class="btn btn-accent btn-sm" onclick="connectProvider('${id}')">${p.configured ? 'Account' : 'Sign in'}</button>` : ''}
          ${p.key_url ? `<a class="btn btn-secondary btn-sm" href="${escHtml(p.key_url)}" target="_blank" rel="noopener noreferrer">Get key ↗</a>` : ''}
          <div class="pw-wrap" style="flex:none;width:180px">
            <input type="password" id="cloud-key-${id}" placeholder="${p.configured ? 'Replace key…' : 'Paste API key…'}"
              style="padding:6px 8px;border-radius:6px;border:1px solid var(--border);background:var(--bg,transparent);color:inherit">
            <button type="button" class="pw-toggle-btn" tabindex="-1" onclick="togglePwVisibility('cloud-key-${id}', this)">👁</button>
          </div>
          <button class="btn btn-accent btn-sm" onclick="saveApiKey('${id}')">Save</button>
          ${p.configured ? `<button class="btn btn-secondary btn-sm" onclick="clearApiKey('${id}')">Remove</button>` : ''}
        </div>
      </div>`).join('');
  } catch {
    el.innerHTML = '<p style="font-size:13px;color:var(--muted)">Could not load provider status.</p>';
  }
}

async function saveApiKey(provider) {
  const input = document.getElementById(`cloud-key-${provider}`);
  const key = input.value.trim();
  if (!key) return;
  const card = document.getElementById(`cloud-card-${provider}`);
  const desc = card?.querySelector('.model-desc');
  const original = desc?.textContent;
  if (desc) desc.textContent = 'Checking key…';
  try {
    await storeApiKey(provider, key);
  } catch (err) {
    if (desc) desc.textContent = 'Error: ' + err.message;
    else alert('Error: ' + err.message);
  }
}

async function clearApiKey(provider) {
  if (!confirm(`Remove the saved API key for this provider?`)) return;
  await fetch(`${API}/api/keys`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ provider, key: '' })
  });
  await loadProviders();
  renderCloudProviders();
  await loadModels();
}

async function searchOnlineModels() {
  const q = document.getElementById('online-search-input').value.trim();
  const provider = document.getElementById('online-search-provider').value;
  const el = document.getElementById('online-search-results');
  if (!q) { el.innerHTML = ''; return; }
  el.innerHTML = '<p style="font-size:13px;color:var(--muted)">Searching…</p>';
  try {
    const r = await fetch(`${API}/api/models/search?q=${encodeURIComponent(q)}&provider=${provider}`);
    const d = await r.json();
    const results = d.results || [];
    if (!results.length) { el.innerHTML = '<p style="font-size:13px;color:var(--muted)">No results.</p>'; return; }
    el.innerHTML = results.map(m => {
      return onlineResultCardHtml(m, 'online_');
    }).join('');
  } catch (err) {
    el.innerHTML = `<span style="color:var(--danger)">Error: ${escHtml(err.message)}</span>`;
  }
}

async function cancelPull(id) {
  activePulls[id]?.controller?.abort();
}

async function pullModel(modelName, progressEl, provider = 'ollama', source = '') {
  const id = modelName.replace(/[:.\/]/g, '_');
  // liveEl() re-queries by id on every update instead of trusting the
  // progressEl reference: renderModelsTab() can replace the whole catalog
  // list mid-download (15s status poll, search, update check), which
  // detaches progressEl from the document. activePulls is the source of
  // truth so a re-render always repaints the current state; this direct
  // write is just for a snappier in-place update when no re-render happened.
  const liveEl = () => document.getElementById(`progress-${id}`) || progressEl;
  const controller = new AbortController();
  activePulls[id] = { status: 'Starting download...', pct: 0, controller };
  liveEl().innerHTML = `<progress max="100" value="0" id="pb-${id}"></progress><div id="pstatus-${id}">Starting download...</div>
    <button class="btn btn-secondary btn-sm" onclick="cancelPull('${id}')" style="margin-top:4px">✕ Cancel</button>`;
  try {
    const res = await fetch(`${API}/api/models/pull`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model: modelName, provider, source: source || undefined }),
      signal: controller.signal,
    });
    // Ollama's /api/pull emits {"error": "..."} (no "status" key) on a bad
    // model name or a failure mid-stream; the LM Studio path emits a final
    // {"status": "error"} — neither used to be checked, so a failed pull
    // still fell through to the unconditional "✓ Download complete" below.
    let errorMsg = '';
    for await (const d of readNdjson(res)) {
      if (d.error) errorMsg = d.error;
      if (d.status === 'error') errorMsg = errorMsg || 'Download failed.';
      const status = d.status || d.error || '';
      const pct = (d.total && d.completed) ? Math.round((d.completed / d.total) * 100) : (activePulls[id]?.pct || 0);
      activePulls[id] = { status, pct, controller };
      const st = document.getElementById(`pstatus-${id}`);
      const pb = document.getElementById(`pb-${id}`);
      if (st) st.textContent = status;
      if (pb) pb.value = pct;
    }
    if (errorMsg) {
      activePulls[id] = { error: errorMsg };
      // A bare "manifest does not exist" from Ollama on a name containing
      // "/" is the exact symptom of an HF/ModelScope-style repo id sent to
      // the wrong registry — point at the fix instead of leaving a cryptic
      // registry error as the only feedback.
      const hint = (provider === 'ollama' && /manifest/i.test(errorMsg) && modelName.includes('/'))
        ? ' — this looks like it might be a Hugging Face / ModelScope model id rather than an Ollama one; try Pull Custom Model with that source selected instead.'
        : '';
      liveEl().innerHTML = `<span style="color:var(--danger)">Error: ${escHtml(errorMsg)}${hint}</span>`;
    } else {
      delete activePulls[id];
      liveEl().innerHTML = '<span style="color:var(--accent)">✓ Download complete</span>';
      delete modelUpdates[modelName];   // fresh build pulled — no update pending anymore
      const dismissed = dismissedModelUpdates();
      delete dismissed[modelName];
      localStorage.setItem('dismissedModelUpdates', JSON.stringify(dismissed));
      await loadModelRankings();   // newly-installed model gets assessed/ranked right away, not up to 24h later
    }
    await loadModels();
  } catch (err) {
    const cancelled = err.name === 'AbortError';
    activePulls[id] = { error: cancelled ? 'Cancelled' : err.message, cancelled };
    liveEl().innerHTML = cancelled
      ? `<span style="color:var(--danger)">Cancelled</span>`
      : `<span style="color:var(--danger)">Error: ${escHtml(err.message)}</span>`;
    if (cancelled) await loadModels();
  }
}

function useModel(name, provider = 'ollama') {
  const sel = document.getElementById('model-select');
  const match = provider === 'lmstudio'
    ? (installedModelsLmstudio.includes(name) ? `lmstudio/${name}` : null)
    : provider === 'airllm'
    ? (installedModelsAirllm.includes(name) ? `airllm/${name}` : null)
    : installedModels.find(im => im === name || im.startsWith(name.split(':')[0] + ':'));
  if (match) {
    sel.value = match;
    localStorage.setItem('selectedModel', match);
    keepModelLoaded(match);
    switchTab('chat');
  }
}

async function deleteModel(name, provider = 'ollama') {
  if (!confirm(`Remove model "${name}"?${provider === 'lmstudio' ? ' This deletes the file(s) from disk.' : provider === 'llama-cpp' ? ' This deletes the file(s) from disk.' : ''}`)) return;
  try {
    const r = await fetch(`${API}/api/models/${encodeURIComponent(name)}?provider=${provider}`, { method: 'DELETE' });
    const d = await r.json();
    if (!d.success) alert(`Could not remove "${name}" — it may be busy or already gone.`);
  } catch (err) {
    alert(`Could not remove "${name}": ${err.message}`);
  }
  await loadModels();
  await loadModelRankings();
}

// ── AirLLM (streamed-layer big-model inference, local) ─────────────────────────

let airllmStatus = null;   // last /api/models/airllm/status response
let airllmCatalog = null;  // last /api/models/airllm/catalog response
let airllmPollTimer = null;

// Human label for a dropdown "airllm/<id>" ref — the catalog's display name
// when known, the raw ref otherwise (the optgroup already tags the provider,
// and the value stays the routable ref).
function airllmDisplayLabel(ref) {
  const id = String(ref).replace(/^airllm\//, '');
  const hit = ((airllmCatalog && airllmCatalog.models) || []).find(e => e.id === id);
  return hit ? hit.name : ref;
}

async function loadAirllmCatalog() {
  try {
    const r = await fetch(`${API}/api/models/airllm/catalog`);
    airllmCatalog = await r.json();
  } catch { airllmCatalog = null; }
}

function airllmPanelHtml() {
  const s = airllmStatus || {};
  const state = s.loading
    ? `<span style="color:var(--warn)">${escHtml(s.loading)}…</span>`
    : s.model
    ? `<span style="color:var(--accent)">Loaded: ${escHtml(s.model)}${s.max_seq_len ? ` (prompt ≤ ${s.max_seq_len})` : ''} on ${escHtml(s.device || '?')}</span>`
    : s.ok
    ? `<span style="color:var(--muted)">Running — no model loaded${s.error ? ` (last error: ${escHtml(s.error)})` : ''}</span>`
    : `<span style="color:var(--muted)">Server not running — run <code>setup/airllm-linux.sh</code> (builds the venv and starts the server)</span>`;
  const models = ((airllmCatalog && airllmCatalog.models) || []);
  const rows = models.map(m => {
    const badge = m.loaded
      ? '<span class="model-badge" style="color:var(--accent)">Loaded</span>'
      : m.installed
      ? '<span class="model-badge" style="color:var(--accent2)">Ready</span>'
      : '<span class="model-badge">Not downloaded</span>';
    const size = m.size_gb ? ` · ~${m.size_gb} GB` : '';
    const busy = s.loading && s.loading.includes(m.id);
    const action = m.loaded
      ? '<button class="btn btn-secondary btn-sm" onclick="unloadAirllmModel()">Unload</button>'
      : m.installed
      ? `<button class="btn btn-accent btn-sm" onclick="loadAirllmModel(${jsArg(m.id)})">Load</button>`
      : busy
      ? `<span style="font-size:11px;color:var(--warn)" title="${escHtml(s.loading || '')}">working…</span>`
      : `<button class="btn btn-secondary btn-sm" ${s.ok ? '' : 'disabled title="AirLLM server not running"'} onclick="downloadAirllmModel(${jsArg(m.id)})">Download</button>`;
    return `<div style="display:flex;align-items:center;gap:8px;padding:6px 0;border-bottom:1px solid var(--border)">
      <div style="flex:1;min-width:0">
        <div style="font-size:12px;font-weight:600">${escHtml(m.name)} ${badge}</div>
        <div style="font-size:11px;color:var(--muted)">${escHtml(m.blurb)}${size}</div>
      </div>
      ${action}
    </div>`;
  }).join('');
  return `
    <div class="model-card" id="card-airllm-panel" style="border-color:rgba(210,153,34,.35)">
      <div class="model-info">
        <div class="model-name">AirLLM <span class="model-badge">AirLLM</span></div>
        <div class="model-desc">Run 70B-class models on a small GPU: weights stream layer-by-layer disk → GPU, so VRAM holds one layer, not the model. Trade-off: tokens are slow (every token re-reads the layers).</div>
        <div style="font-size:12px;margin-top:4px">${state}</div>
        ${s.cache_dir ? `<div style="font-size:11px;color:var(--muted);margin-top:2px">Model cache: <code>${escHtml(s.cache_dir)}</code>${airllmCatalog && airllmCatalog.server && airllmCatalog.server.disk_free_gb != null ? ` · ${airllmCatalog.server.disk_free_gb} GB free` : ''}</div>` : ''}
        ${models.length ? `<div style="margin-top:8px">${rows}</div>` : ''}
        <details style="margin-top:8px">
          <summary style="font-size:11px;color:var(--muted);cursor:pointer">Custom Hugging Face model (repo id)</summary>
          <div style="display:flex;gap:6px;margin-top:6px;align-items:center;flex-wrap:wrap">
            <input id="airllm-custom-input" placeholder="org/model — e.g. Qwen/Qwen2.5-7B-Instruct" style="flex:1;min-width:220px;padding:6px 8px;border-radius:6px;border:1px solid var(--border);background:var(--panel);color:var(--text);font-size:12px">
            <button class="btn btn-secondary btn-sm" ${s.ok ? '' : 'disabled'} onclick="downloadAirllmModel(document.getElementById('airllm-custom-input').value)">Download</button>
            <button class="btn btn-accent btn-sm" ${s.ok ? '' : 'disabled'} onclick="loadAirllmModel(document.getElementById('airllm-custom-input').value)">Load</button>
          </div>
        </details>
      </div>
    </div>`;
}

async function refreshAirllmStatus() {
  try {
    const r = await fetch(`${API}/api/models/airllm/status`);
    airllmStatus = await r.json();
  } catch {
    airllmStatus = null;
  }
  // Only repaint the panel itself (renderModelsTab() rebuilds the whole
  // tab, which would also rebuild any focused search input mid-keystroke).
  const panel = document.getElementById('card-airllm-panel');
  if (panel) panel.outerHTML = airllmPanelHtml();
}

// Poll helper shared by download/load: refresh the panel every 5 s while the
// sidecar reports a load/download in flight, then refresh the catalog (so
// the Ready/Loaded badges flip the moment it finishes) and the dropdown.
function startAirllmPoll(onDone) {
  if (airllmPollTimer) clearInterval(airllmPollTimer);
  airllmPollTimer = setInterval(async () => {
    await refreshAirllmStatus();
    if (!airllmStatus || !airllmStatus.loading) {
      clearInterval(airllmPollTimer);
      airllmPollTimer = null;
      await loadAirllmCatalog();
      await loadModels();
      onDone(airllmStatus);
    }
  }, 5000);
}

async function downloadAirllmModel(model) {
  model = String(model || '').trim();
  if (!model) return;
  if (!confirm(`Download ${model} into the AirLLM cache?\n\nThis fetches the full model from Hugging Face and splits it into per-layer shards. Both stay on disk (roughly 1.35x the model size).`)) return;
  try {
    const r = await fetch(`${API}/api/models/airllm/download`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model }),
    });
    const d = await r.json();
    if (!r.ok) { alert(`AirLLM download failed: ${d.detail || JSON.stringify(d)}`); return; }
    if (d.already_installed) {
      showToast(`${model} is already in the AirLLM cache — no download needed.`, 6000);
      await loadAirllmCatalog(); await loadModels();
      return;
    }
    showToast(`Downloading ${model} — first time takes a while.`, 10000);
    await refreshAirllmStatus();
    startAirllmPoll(status => {
      if (status && status.error) alert(`AirLLM download failed: ${status.error}`);
      else if (status) showToast(`${model} is ready — press Load to run it.`, 10000);
    });
  } catch (err) {
    alert(`AirLLM download failed: ${err.message}`);
  }
}

async function loadAirllmModel(model) {
  model = String(model || '').trim();
  if (!model) return;
  try {
    const r = await fetch(`${API}/api/models/airllm/load`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model }),
    });
    const d = await r.json();
    if (!r.ok) { alert(`AirLLM load failed: ${d.detail || JSON.stringify(d)}`); return; }
    showToast(`Loading ${model} into AirLLM…`, 8000);
    await refreshAirllmStatus();
    startAirllmPoll(status => {
      if (status && status.model && !status.error) showToast(`AirLLM model ${status.model} is loaded.`, 8000);
      else if (status && status.error) alert(`AirLLM load failed: ${status.error}`);
    });
  } catch (err) {
    alert(`AirLLM load failed: ${err.message}`);
  }
}

async function unloadAirllmModel() {
  try {
    await fetch(`${API}/api/models/airllm/unload`, { method: 'POST' });
    await refreshAirllmStatus();
    await loadModels();
  } catch (err) {
    alert(`AirLLM unload failed: ${err.message}`);
  }
}

async function pullCustomModel() {
  const input = document.getElementById('custom-model-input');
  const name = input.value.trim();
  if (!name) return;
  const choice = document.getElementById('custom-model-provider').value; // ollama | huggingface | modelscope
  const provider = choice === 'ollama' ? 'ollama' : 'lmstudio';
  const source = choice === 'ollama' ? '' : choice;
  const progressEl = document.getElementById('custom-pull-status');
  await pullModel(name, progressEl, provider, source);
  input.value = '';
}

// ── RAM / Model fit check ──────────────────────────────────────────────────────

async function getRAMInfo() {
  if (ramInfo && Date.now() - ramInfoTime < 60000) return ramInfo;
  try {
    const r = await fetch(`${API}/api/system/ram`);
    ramInfo = await r.json();
    ramInfoTime = Date.now();
  } catch { ramInfo = { available_gb: 0, total_gb: 0 }; }
  return ramInfo;
}

async function checkModelFit(modelName) {
  const warning = document.getElementById('model-warning');
  const text = document.getElementById('model-warning-text');
  const switchBtn = document.getElementById('model-switch-btn');
  if (!modelName || !catalog.length) { warning.style.display = 'none'; return; }

  // Exact match first; fall back to same model family (handles :latest tags)
  const entry = catalog.find(m => m.name === modelName) ||
    catalog.find(m => m.name.split(':')[0] === modelName.split(':')[0]);
  if (!entry || entry.size_gb == null) { warning.style.display = 'none'; return; }

  const ram = await getRAMInfo();
  if (!ram.available_gb) { warning.style.display = 'none'; return; }

  // Warn if model needs more than 80% of available RAM
  if (entry.size_gb <= ram.available_gb * 0.8) { warning.style.display = 'none'; return; }

  // Find best installed alternative: same category first, then any; largest that fits
  const fits = m => m.size_gb != null && m.size_gb <= ram.available_gb * 0.7 &&
    installedModels.some(im => im === m.name || im.startsWith(m.name.split(':')[0] + ':'));
  const alts = catalog.filter(m => m.name !== entry.name && fits(m)).sort((a, b) => {
    if (a.category === entry.category && b.category !== entry.category) return -1;
    if (b.category === entry.category && a.category !== entry.category) return 1;
    return b.size_gb - a.size_gb;
  });

  suggestedModel = alts[0] || null;
  text.textContent = `⚠ ${entry.name} needs ~${entry.size_gb} GB (${ram.available_gb} GB free)`;
  if (suggestedModel) {
    switchBtn.textContent = `Switch to ${suggestedModel.name} (${suggestedModel.size_gb} GB)`;
    switchBtn.style.display = '';
  } else {
    switchBtn.style.display = 'none';
  }
  warning.style.display = '';
}

function switchToSuggestedModel() {
  if (!suggestedModel) return;
  const sel = document.getElementById('model-select');
  const match = installedModels.find(im =>
    im === suggestedModel.name || im.startsWith(suggestedModel.name.split(':')[0] + ':')
  );
  if (match) {
    sel.value = match;
    localStorage.setItem('selectedModel', match);
    keepModelLoaded(match);
    checkModelFit(match);
  }
}

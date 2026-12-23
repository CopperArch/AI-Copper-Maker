// ── Status & Models ────────────────────────────────────────────────────────────

async function checkForUpdate() {
  const banner = document.getElementById('update-banner');
  try {
    const r = await fetch(`${API}/api/update/check`);
    const d = await r.json();
    if (!d.update_available) { banner.style.display = 'none'; return; }
    banner.style.display = 'flex';
    banner.innerHTML = `
      <span>🔔 Update available — ${d.commits_behind} commit${d.commits_behind === 1 ? '' : 's'} behind
        (latest: "${escHtml(d.latest_commit_message || '')}")</span>
      <button class="btn btn-accent btn-sm" onclick="applyUpdate()">Update now</button>
      <span style="margin-left:auto;cursor:pointer;color:var(--muted)" onclick="document.getElementById('update-banner').style.display='none'">✕</span>
    `;
  } catch { banner.style.display = 'none'; }
}

async function applyUpdate() {
  const banner = document.getElementById('update-banner');
  // Also invoked from the About modal's "update now" link, where the banner
  // may still be display:none (it only auto-shows when the periodic check
  // finds something) — force it visible so the result isn't silently hidden.
  banner.style.display = 'flex';
  banner.innerHTML = '<span>Updating…</span>';
  try {
    const r = await fetch(`${API}/api/update/apply`, { method: 'POST' });
    const d = await r.json();
    if (d.ok) {
      banner.innerHTML = '<span>✓ Updated — restart the backend (stop and re-run launch.sh) to load the new version.</span>';
    } else {
      banner.innerHTML = `<span style="color:var(--danger)">Update failed: ${escHtml(d.error || 'unknown error')}</span>`;
    }
  } catch (err) {
    banner.innerHTML = `<span style="color:var(--danger)">Update failed: ${escHtml(err.message)}</span>`;
  }
}

async function checkStatus() {
  try {
    const r = await fetch(`${API}/api/health`);
    const d = await r.json();
    // Update each status item's dot color based on health
    const statusItems = document.querySelectorAll('#status-area .status-item');
    const backends = ['ollama', 'lmstudio', 'llama_cpp', 'airllm'];
    
    statusItems.forEach((item, index) => {
      const dot = item.querySelector('.status-dot');
      if (dot && backends[index]) {
        if (d[backends[index]]) {
          dot.className = 'status-dot active';
        } else {
          dot.className = 'status-dot inactive';
        }
      }
    });
    
    // Always reload models
    await loadModels();
    refreshAirllmStatus();
  } catch (err) {
    // On error, set all dots to inactive
    document.querySelectorAll('#status-area .status-dot').forEach(dot => {
      dot.className = 'status-dot inactive';
    });
  }
}
function togglePwVisibility(inputId, btnEl) {
  const input = document.getElementById(inputId);
  if (!input) return;
  const showing = input.type === 'text';
  input.type = showing ? 'password' : 'text';
  btnEl.textContent = showing ? '👁' : '🙈';
}

function showAboutModal() {
  const overlay = document.createElement('div');
  overlay.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.55);display:flex;align-items:center;justify-content:center;z-index:9999';
  overlay.innerHTML = `
    <div style="background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:24px;max-width:420px;width:90%;box-shadow:0 8px 30px rgba(0,0,0,.4)">
      <div style="display:flex;align-items:center;gap:10px;margin-bottom:14px">
        <svg width="28" height="28" viewBox="0 0 24 24" fill="none">
          <rect width="24" height="24" rx="6" fill="#238636"/>
          <path d="M7 8h10M7 12h6M7 16h8" stroke="white" stroke-width="1.8" stroke-linecap="round"/>
        </svg>
        <div style="font-weight:600;font-size:16px">AI Copper Maker</div>
      </div>
      <p style="font-size:13px;line-height:1.6;color:var(--text);margin-bottom:14px">
        A local-first AI assistant that runs entirely on your own hardware via Ollama (with optional LM Studio
        and cloud-provider models). It chats, writes and runs code, manages files, emails, and calendars,
        and can install software for you — always asking first and explaining why.
      </p>
      <div style="font-size:12px;color:var(--muted);border-top:1px solid var(--border);padding-top:12px;padding-bottom:12px;border-bottom:1px solid var(--border)">
        A local, self-hosted AI coding studio<br>
        <a href="https://www.example.com" target="_blank" rel="noopener" style="color:var(--accent2)">www.example.com</a><br>
        <span id="about-version">Version …</span>
      </div>
      <div style="display:flex;align-items:center;gap:8px;margin-top:12px">
        <button id="about-check-update-btn" class="btn btn-secondary btn-sm">Check for updates</button>
        <span id="about-update-status" style="font-size:12px;color:var(--muted)"></span>
      </div>
      <div style="display:flex;justify-content:flex-end;margin-top:16px">
        <button id="about-close-btn" class="btn" style="padding:6px 14px">Close</button>
      </div>
    </div>`;
  document.body.appendChild(overlay);
  const close = () => overlay.remove();
  overlay.querySelector('#about-close-btn').onclick = close;
  overlay.querySelector('#about-check-update-btn').onclick = checkForUpdateFromAbout;
  overlay.addEventListener('click', (e) => { if (e.target === overlay) close(); });
  document.addEventListener('keydown', function onEsc(e) {
    if (e.key === 'Escape') { close(); document.removeEventListener('keydown', onEsc); }
  });

  fetch(`${API}/api/version`).then(r => r.json()).then(d => {
    const el = document.getElementById('about-version');
    if (el) el.textContent = `Version ${d.version}`;
  }).catch(() => {
    const el = document.getElementById('about-version');
    if (el) el.textContent = '';
  });
}

// Shows the build version right after "by CopperArch" in the header, same
// text/size as the rest of the byline (it's a plain child span, no
// dedicated styling of its own) — same /api/version the About modal already
// used, just also surfaced where it's visible without opening that modal.
function loadHeaderVersion() {
  fetch(`${API}/api/version`).then(r => r.json()).then(d => {
    const el = document.getElementById('header-version');
    if (el && d.version) el.textContent = ` · ${d.version}`;
  }).catch(() => {});
}

// "Update Models" header button — manual trigger for /api/models/refresh
// (re-validates the curated catalog, recomputes every model's coding-ability
// tier, re-checks LSP server versions), then reloads everything on screen
// that reads from those. Green while idle, red while running (CSS
// .updating class — see #update-models-btn), green again once done.
async function updateModelsAndTiers() {
  const btn = document.getElementById('update-models-btn');
  if (btn.classList.contains('updating')) return;
  btn.classList.add('updating');
  btn.disabled = true;
  btn.textContent = 'Updating…';
  try {
    await fetch(`${API}/api/models/refresh`, { method: 'POST' });
  } catch {}
  await Promise.all([loadModels(), loadCatalog(), loadModelRankings(), loadLspStatus()]);
  btn.classList.remove('updating');
  btn.disabled = false;
  btn.textContent = 'Update Models';
}

// Manual "Check for updates" button inside the About modal — separate from
// the automatic banner (checkForUpdate(), polled every 30 min): this always
// shows a result (up to date / update found / error), not just when one's
// available, since a button that silently does nothing looks broken.
async function checkForUpdateFromAbout() {
  const status = document.getElementById('about-update-status');
  const btn = document.getElementById('about-check-update-btn');
  if (!status || !btn) return;
  btn.disabled = true;
  status.textContent = 'Checking…';
  try {
    const r = await fetch(`${API}/api/update/check`);
    const d = await r.json();
    if (d.error) {
      status.textContent = d.error;
    } else if (d.update_available) {
      status.innerHTML = `${d.commits_behind} commit${d.commits_behind === 1 ? '' : 's'} behind — ` +
        `<a href="#" id="about-update-now" style="color:var(--accent2)">update now</a>`;
      document.getElementById('about-update-now').onclick = (e) => { e.preventDefault(); applyUpdate(); };
    } else {
      status.textContent = "You're up to date.";
    }
  } catch (err) {
    status.textContent = 'Could not check: ' + err.message;
  } finally {
    btn.disabled = false;
  }
}

async function loadModels() {
  try {
    const [r, rLmstudio, rLlamaCpp, rAirllm, rAirllmCatalog, rCloud] = await Promise.all([
      fetch(`${API}/api/models`),
      fetch(`${API}/api/models/lmstudio`).catch(() => null),
      fetch(`${API}/api/models/llama-cpp`).catch(() => null),
      fetch(`${API}/api/models/airllm`).catch(() => null),
      fetch(`${API}/api/models/airllm/catalog`).catch(() => null),
      fetch(`${API}/api/models/cloud`).catch(() => null),
    ]);
    const d = await r.json();
    installedModels = d.models || [];
    if (rLmstudio) { try { installedModelsLmstudio = (await rLmstudio.json()).models || []; } catch {} }
    if (rLlamaCpp) { try { installedModelsLlamaCpp = (await rLlamaCpp.json()).models || []; } catch {} }
    if (rAirllm) { try { installedModelsAirllm = (await rAirllm.json()).models || []; } catch {} }
    if (rAirllmCatalog) { try { airllmCatalog = (await rAirllmCatalog.json()); } catch { airllmCatalog = null; } }
    let cloudModels = [];
    if (rCloud) { try { cloudModels = (await rCloud.json()).models || []; } catch {} }
    // "lmstudio/" / "llama-cpp/" / "airllm/" prefixed, same "<namespace>/
    // <rest>" shape cloud model refs already use — _is_lmstudio_model() and
    // friends on the backend strip the prefix back off before talking to the
    // server's own API. Without the prefix a model selected here is
    // indistinguishable from an Ollama name and _agent_turns() sends it
    // straight to Ollama, which 404s on it. (The LM Studio optgroup below
    // used to emit the RAW id — a llama-cpp-era refactor kept the prefix
    // for llama-cpp but dropped it for LM Studio, so selecting one from the
    // dropdown silently hit Ollama; useModel()'s own lmstudio/ construction
    // was the only prefixed path, which is why this stayed hidden.)
    const lmstudioModels = installedModelsLmstudio.map(m => `lmstudio/${m}`);
    const llamaCppModels = installedModelsLlamaCpp.map(m => `llama-cpp/${m}`);
    // AirLLM dropdown = loaded models + downloaded-but-not-loaded ones (from
    // the catalog), so a fresh download is selectable immediately; picking
    // one triggers the load (see the change handler below).
    const airllmModels = [
      ...installedModelsAirllm,
      ...((airllmCatalog && airllmCatalog.models) || [])
        .filter(m => m.installed && !m.loaded)
        .map(m => m.id)
        .filter(id => !installedModelsAirllm.includes(id)),
    ].map(m => `airllm/${m}`);
    const sel = document.getElementById('model-select');
    const prev = sel.value;
    const saved = localStorage.getItem('selectedModel');
    // This runs on every 15s checkStatus() poll, and /api/models/cloud is
    // wrapped in .catch(() => null) above — a single transient fetch hiccup
    // makes cloudModels empty for that one cycle. Previously that silently
    // dropped the user's selection from the freshly-built list, and the
    // <select> fell back to the browser default (first option), which read
    // as "my picked model reverted on its own" mid-conversation. Keep
    // whichever selection was active (saved takes priority, else whatever
    // was already selected) in its correct group even if this cycle's fetch
    // didn't confirm it, instead of letting it silently vanish.
    const keep = saved || prev || '';
    if (keep && !installedModels.includes(keep) && !lmstudioModels.includes(keep)
        && !llamaCppModels.includes(keep) && !airllmModels.includes(keep)
        && !cloudModels.includes(keep)) {
      cloudModels = [keep, ...cloudModels];
    }
    const freeNames = freeModels.map(m => m.name);
    cloudModels = cloudModels.filter(m => !freeNames.includes(m));
    const allModels = [...installedModels, ...lmstudioModels, ...llamaCppModels, ...airllmModels, ...freeNames, ...cloudModels];
    sel.innerHTML = allModels.length
      ? [
          installedModels.length ? `<optgroup label="Local">${installedModels.map(m => `<option value="${m}">${m}</option>`).join('')}</optgroup>` : '',
          lmstudioModels.length ? `<optgroup label="Local (LM Studio)">${lmstudioModels.map(m => `<option value="${m}">${escHtml(m)}</option>`).join('')}</optgroup>` : '',
          llamaCppModels.length ? `<optgroup label="Local (llama.cpp)">${llamaCppModels.map(m => `<option value="${m}">${escHtml(m)}</option>`).join('')}</optgroup>` : '',
          airllmModels.length ? `<optgroup label="Local (AirLLM)">${airllmModels.map(m => {
            const loaded = installedModelsAirllm.includes(m.replace(/^airllm\//, ''));
            return `<option value="${m}">${escHtml(airllmDisplayLabel(m))}${loaded ? '' : ' — not loaded yet'}</option>`;
          }).join('')}</optgroup>` : '',
          freeModels.length ? `<optgroup label="Free online (OpenRouter)">${freeModels.map(m => `<option value="${escHtml(m.name)}">${escHtml(m.label)}</option>`).join('')}</optgroup>` : '',
          cloudModels.length ? `<optgroup label="Cloud">${cloudModels.map(m => `<option value="${m}">${m}</option>`).join('')}</optgroup>` : '',
        ].join('')
      : '<option value="">No models installed</option>';
    if (keep && allModels.includes(keep)) sel.value = keep;
    keepModelLoaded(sel.value);
    renderModelsTab();
    checkModelFit(sel.value);
    checkModelUpdates(sel.value);
  } catch {}
  loadModelContextLengths();
}

// ── Keep the selected model in memory ─────────────────────────────────────────

let keptModel = null; // the choice the server was last told about

// Loads the model now and keeps it loaded until another one is selected.
function keepModelLoaded(model) {
  if (!model || model === keptModel) return;
  keptModel = model;
  fetch(`${API}/api/models/select`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ model })
  }).then(r => { if (!r.ok) keptModel = null; }).catch(() => { keptModel = null; }); // the next status check tries again
}

// ── Local model update checks (registry digest vs installed build) ────────────
// Ollama tags are mutable — publishers can push a newer build under the same
// name:tag. Once per model per session (or when the user switches to it), ask
// the backend to compare the installed digest with the registry's current one;
// if they differ, badge the card in Models → Local and offer a one-click update
// (pulling the same name:tag replaces the old weights in place).

let modelUpdates = {};            // model name → true (newer build in registry)
let updateChecksDone = new Set(); // model names already checked this session

// In-flight model pulls, keyed by the same id `card()` uses for element ids
// (model name with :./ stripped). renderModelsTab() re-renders the whole
// catalog list on every 15s status poll, search keystroke, and update check —
// each re-render used to blank out the pull-progress div and orphan the
// elements pullModel() was writing to, making an active download's progress
// bar silently vanish before it finished. Keeping the live state here lets
// card() repaint it on every re-render instead of resetting to empty.
let activePulls = {}; // id → { status, pct, error, cancelled, controller }

function dismissedModelUpdates() {
  try { return JSON.parse(localStorage.getItem('dismissedModelUpdates') || '{}'); }
  catch { return {}; }
}

async function checkModelUpdates(model) {
  if (!model || model.includes('/')) return;  // cloud models (provider/model) — not registry-backed
  if (updateChecksDone.has(model)) return;
  updateChecksDone.add(model);
  try {
    const r = await fetch(`${API}/api/models/check-update?model=${encodeURIComponent(model)}`);
    if (!r.ok) return;
    const d = await r.json();
    if (d.error || d.unknown) return;
    if (d.update_available) {
      const dismissed = dismissedModelUpdates();
      if (dismissed[model] === d.latest_digest) return;  // user already declined this exact build
      modelUpdates[model] = true;
      renderModelsTab();
      showToast(`Update available for ${model} — a newer build is on the registry.`, 8000);
    }
  } catch {}
}

function dismissModelUpdate(model) {
  fetch(`${API}/api/models/check-update?model=${encodeURIComponent(model)}`)
    .then(r => r.ok ? r.json() : null)
    .then(d => {
      const dismissed = dismissedModelUpdates();
      dismissed[model] = d?.latest_digest || 'unknown';
      localStorage.setItem('dismissedModelUpdates', JSON.stringify(dismissed));
      delete modelUpdates[model];
      renderModelsTab();
    })
    .catch(() => { delete modelUpdates[model]; renderModelsTab(); });
}

// ── Token / context usage (sidebar, always visible) ──────────────────────────

let modelContextLengths = {};

async function loadModelContextLengths() {
  try {
    const r = await fetch(`${API}/api/models/details`);
    const d = await r.json();
    modelContextLengths = {};
    (d.models || []).forEach(m => { if (m.name) modelContextLengths[m.name] = m.context_length; });
  } catch {}
}

// Pure UI — updates the header's per-conversation context-usage readout only.
// Callers are responsible for also calling addToWeeklyTokenUsage() themselves
// (kept separate so a call site that shouldn't touch this display, like a
// background conversation, can still record real usage into the running
// weekly/period total without double-counting one that does both).
// ── Paid-model cost display ───────────────────────────────────────────────────
// Cloud usage events carry an estimated USD cost (computed server-side from
// the provider's cached/uncached token rates) plus a monthly ledger. This
// renders: per-turn cost appended right after the token count, and a running
// "$X of $Y budget · N% left" line. Local models cost nothing — the line
// hides itself.
let costSummaryCache = null;

async function refreshCostSummary() {
  try {
    const r = await fetch(`${API}/api/cost/summary`);
    if (r.ok) costSummaryCache = await r.json();
  } catch {}
  return costSummaryCache;
}

function formatCost(usd) {
  if (usd >= 1) return `$${usd.toFixed(2)}`;
  if (usd >= 0.01) return `$${usd.toFixed(3)}`;
  return `$${usd.toFixed(4)}`;
}

async function updateCostDisplay(usage, { showTurn = true } = {}) {
  const costEl = document.getElementById('cost-count');
  const turnEl = showTurn ? document.getElementById('turn-token-count') : null;
  const cost = usage && typeof usage.cost === 'number' ? usage.cost : null;

  if (cost === null || cost <= 0) {
    if (costEl) costEl.style.display = 'none';
    return;
  }

  // Per-turn cost, appended directly after the turn's token count.
  if (turnEl) {
    const base = (turnEl.textContent.split('·')[0] || '').trim();
    const cached = usage.cached_tokens > 0 ? ` (${usage.cached_tokens.toLocaleString()} cached)` : '';
    turnEl.textContent = `${base} · ≈${formatCost(cost)} this turn${cached}`;
  }

  // Budget line: spent so far this month vs. the configured ceiling.
  const s = (await refreshCostSummary()) || {};
  if (costEl && s.budget > 0) {
    costEl.style.display = '';
    const pct = s.percent_left != null ? s.percent_left : 100;
    costEl.textContent = `💳 ${formatCost(s.spent)} of ${formatCost(s.budget)} used · ${pct}% left`;
    costEl.style.color = pct <= 10 ? 'var(--danger)' : pct <= 35 ? 'var(--warn)' : 'var(--muted)';
  } else if (costEl && s.spent > 0) {
    costEl.style.display = '';
    costEl.textContent = `💳 ${formatCost(s.spent)} used this month · no budget set`;
  }
}

function updateTokenUsageDisplay(totalTokens, modelName) {
  const textEl = document.getElementById('token-usage-text');
  const barEl = document.getElementById('token-usage-bar');
  const fillEl = document.getElementById('token-usage-fill');
  const ctxLen = modelContextLengths[modelName];
  if (ctxLen) {
    const pct = Math.min(100, Math.round((totalTokens / ctxLen) * 100));
    textEl.textContent = `${totalTokens.toLocaleString()} / ${ctxLen.toLocaleString()} tokens (${pct}%)`;
    barEl.style.display = 'block';
    fillEl.style.width = `${pct}%`;
    fillEl.style.background = pct >= 90 ? 'var(--danger)' : pct >= 70 ? 'var(--warn)' : 'var(--accent2)';
  } else {
    // Unknown/unlimited context length — just show the raw count, per spec.
    textEl.textContent = `${totalTokens.toLocaleString()} tokens`;
    barEl.style.display = 'none';
  }
}

// ── Configurable-period token usage total ───────────────────────────────────
// Separate from the context-usage meter above (which shows one conversation's
// current context size) — this is a running sum across every turn, in every
// conversation, for a period the user picks via the ⋮ menu (12h/24h/7d/1
// month/1 year), reset back to 0 once that period elapses (an odometer, not
// a rolling/sliding sum). Changing the interval restarts the current period
// immediately rather than trying to re-anchor the existing total to a new
// window length.

const TOKEN_USAGE_INTERVALS = {
  '12h': 'every 12 hours',
  '24h': 'every 24 hours',
  '7d':  'every 7 days',
  '1m':  'every month',
  '1y':  'every year',
};

function getTokenUsageInterval() {
  return localStorage.getItem('tokenUsageResetInterval') || '7d';
}

function getResetDueDate(startMs, interval) {
  const d = new Date(startMs);
  if (interval === '12h') return new Date(startMs + 12 * 60 * 60 * 1000);
  if (interval === '24h') return new Date(startMs + 24 * 60 * 60 * 1000);
  if (interval === '1m') { d.setMonth(d.getMonth() + 1); return d; }
  if (interval === '1y') { d.setFullYear(d.getFullYear() + 1); return d; }
  return new Date(startMs + 7 * 24 * 60 * 60 * 1000); // '7d' and fallback
}

function setTokenUsageInterval(interval) {
  localStorage.setItem('tokenUsageResetInterval', interval);
  // Restart the current period now rather than re-anchoring the old total to
  // a differently-sized window — simplest to reason about, and this is an
  // approximate personal-use stat, not something needing perfect continuity.
  localStorage.setItem('weeklyTokenUsageStart', String(Date.now()));
  localStorage.setItem('weeklyTokenUsageTotal', '0');
  renderWeeklyTokenUsage();
}

function checkWeeklyTokenReset() {
  const startStr = localStorage.getItem('weeklyTokenUsageStart');
  const now = Date.now();
  if (!startStr) {
    localStorage.setItem('weeklyTokenUsageStart', String(now));
    localStorage.setItem('weeklyTokenUsageTotal', '0');
    return;
  }
  if (now >= getResetDueDate(parseInt(startStr, 10), getTokenUsageInterval()).getTime()) {
    localStorage.setItem('weeklyTokenUsageStart', String(now));
    localStorage.setItem('weeklyTokenUsageTotal', '0');
  }
}

function addToWeeklyTokenUsage(turnTokens) {
  checkWeeklyTokenReset();
  const total = parseInt(localStorage.getItem('weeklyTokenUsageTotal') || '0', 10) + turnTokens;
  localStorage.setItem('weeklyTokenUsageTotal', String(total));
  renderWeeklyTokenUsage();
}

function formatTimeLeft(ms) {
  if (ms <= 0) return '0h';
  const hours = ms / (1000 * 60 * 60);
  if (hours < 48) return `${Math.ceil(hours)}h`;
  return `${Math.ceil(hours / 24)}d`;
}

function renderWeeklyTokenUsage() {
  checkWeeklyTokenReset();
  const els = document.querySelectorAll('.token-usage-weekly');
  if (!els.length) return;
  const total = parseInt(localStorage.getItem('weeklyTokenUsageTotal') || '0', 10);
  const startStr = localStorage.getItem('weeklyTokenUsageStart');
  const interval = getTokenUsageInterval();
  const dueMs = startStr ? getResetDueDate(parseInt(startStr, 10), interval).getTime() : Date.now();
  const text = `${total.toLocaleString()} tokens · resets in ${formatTimeLeft(dueMs - Date.now())}`;
  els.forEach(el => { el.textContent = text; });
}

let openTokenUsageMenuEl = null;

function closeTokenUsageMenu() {
  if (openTokenUsageMenuEl) { openTokenUsageMenuEl.remove(); openTokenUsageMenuEl = null; }
  document.removeEventListener('click', closeTokenUsageMenu);
}

function toggleTokenUsageMenu(btnEl) {
  if (openTokenUsageMenuEl) { closeTokenUsageMenu(); return; }
  const rect = btnEl.getBoundingClientRect();
  const current = getTokenUsageInterval();
  const menu = document.createElement('div');
  menu.className = 'conv-menu';
  menu.style.top = `${rect.bottom + 4}px`;
  menu.style.left = `${Math.max(4, rect.right - 230)}px`;
  menu.style.minWidth = '220px';
  menu.innerHTML = Object.entries(TOKEN_USAGE_INTERVALS)
    .map(([key, label]) => `<button data-interval="${key}">${key === current ? '✓' : ''} Reset ${label}</button>`)
    .join('')
    + `<div class="budget-row" title="Monthly ceiling for paid cloud-model spend — the chat shows cost used and % left against it">
         <label>💳 Cloud budget $/mo</label>
         <input type="number" id="cloud-budget-input" min="0" step="1" placeholder="20">
       </div>`;
  menu.addEventListener('click', e => {
    e.stopPropagation();
    const interval = e.target.closest('button')?.dataset.interval;
    if (interval) setTokenUsageInterval(interval);
    if (!e.target.closest('.budget-row')) closeTokenUsageMenu();
  });
  document.body.appendChild(menu);
  openTokenUsageMenuEl = menu;
  // Pre-fill and wire the budget input (saved server-side in config.json so
  // it survives across browsers/devices; empty or 0 disables the meter).
  const budgetInput = menu.querySelector('#cloud-budget-input');
  refreshCostSummary().then(s => {
    if (s && s.budget > 0) budgetInput.value = s.budget;
  });
  budgetInput.addEventListener('change', async e => {
    const v = e.target.value.trim();
    try {
      const r = await fetch(`${API}/api/config`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ cloud_budget: v === '' ? null : parseFloat(v) || 0 }),
      });
      if (r.ok) {
        costSummaryCache = null;
        await refreshCostSummary();
        showToast(`💳 Cloud budget set to ${v === '' || parseFloat(v) === 0 ? 'off' : '$' + parseFloat(v).toFixed(2)}/month`);
      }
    } catch { showToast('Could not save the budget setting.'); }
  });
  setTimeout(() => document.addEventListener('click', closeTokenUsageMenu), 0);
}

// The JSON objects of a streamed reply, one per line. A network read can end
// anywhere, even inside a character, so incomplete lines wait for the rest.
async function* readNdjson(res) {
  if (!res.ok) throw new Error(await responseError(res));
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let rest = '';
  try {
    while (true) {
      const { done, value } = await reader.read();
      const lines = (rest + decoder.decode(value, { stream: !done })).split('\n');
      rest = done ? '' : lines.pop();
      for (const line of lines) {
        let data;
        try { data = JSON.parse(line); } catch { continue; }
        yield data;
      }
      if (done) return;
    }
  } finally {
    reader.cancel().catch(() => {});
  }
}

async function responseError(res) {
  const text = await res.text().catch(() => '');
  try {
    const { detail } = JSON.parse(text);
    if (typeof detail === 'string') return detail;
  } catch {}
  return `The request failed (HTTP ${res.status}).`;
}

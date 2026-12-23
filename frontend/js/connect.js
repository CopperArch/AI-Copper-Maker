// ── Connecting cloud providers ─────────────────────────────────────────────────
// One window for all of them: sign in (OpenRouter), or open the page where the
// provider hands out keys and paste one.

let providers = {};   // id -> {label, configured, key_url, sign_in}
let freeModels = [];  // what OpenRouter offers for nothing right now

const providerOf = model => String(model || '').split('/')[0];

async function loadProviders() {
  try {
    const r = await fetch(`${API}/api/keys`);
    if (r.ok) providers = await r.json();
  } catch {}
  const button = document.getElementById('openrouter-btn');
  if (button) button.textContent = providers.openrouter?.configured ? '✓ OpenRouter connected' : '🔑 Sign in to OpenRouter (free models)';
}

async function loadFreeModels() {
  try {
    freeModels = (await (await fetch(`${API}/api/models/free`)).json()).models || [];
  } catch {}
}

// Whether a model can be used now. If only its key is missing, asks for that.
function modelReady(model) {
  const id = providerOf(model);
  if (!providers[id] || providers[id].configured) return true;
  connectProvider(id, model);
  return false;
}

function pickCloudModel(model) {
  if (modelReady(model)) useCloudModel(model);
}

function connectProvider(id, model = '') {
  const p = providers[id];
  if (!p) return;
  const name = p.label.replace(/ \(.*/, '');
  const dialog = document.createElement('dialog');
  dialog.className = 'connect-dialog';
  const keyPage = p.key_url ? `<a class="btn btn-secondary" href="${escHtml(p.key_url)}" target="_blank" rel="noopener noreferrer">Get a key from ${escHtml(name)} ↗</a>` : '';
  dialog.innerHTML = `
    <form method="dialog">
      <h3>${p.configured ? '✓ ' : ''}${escHtml(name)}</h3>
      ${p.sign_in ? `
        <p>${p.configured ? 'Your account is connected. Sign in again to use another one.'
          : 'Sign in once and pick any of the free models. An account costs nothing and needs no card.'}</p>
        <button type="button" class="btn btn-accent" data-do="sign-in">Sign in with ${escHtml(name)}</button>
        <p class="connect-or">or use a key</p>` : `
        <p>Open ${escHtml(name)}'s key page, create a key there and paste it here.</p>`}
      ${keyPage}
      <div class="pw-wrap"><input type="password" id="connect-key" autocomplete="off" placeholder="${p.configured ? 'Replace key…' : 'Paste API key…'}">
        <button type="button" class="pw-toggle-btn" tabindex="-1" onclick="togglePwVisibility('connect-key', this)">👁</button></div>
      <p class="connect-note">What you type is sent to ${escHtml(name)}${p.sign_in ? ' and to whoever runs the model you pick' : ''}. The key stays on this computer.</p>
      <p class="connect-status" role="status"></p>
      <div class="connect-buttons">
        ${p.configured ? '<button type="button" class="btn btn-secondary btn-sm" data-do="remove">Disconnect</button>' : ''}
        <button class="btn btn-secondary btn-sm" value="cancel" formnovalidate>Close</button>
        <button type="button" class="btn btn-accent btn-sm" data-do="save">Save key</button>
      </div>
    </form>`;
  const status = dialog.querySelector('.connect-status');
  const input = dialog.querySelector('input');
  const save = async () => {
    if (!input.value.trim()) { status.textContent = 'Paste a key first.'; return; }
    status.textContent = 'Checking key…';
    try {
      await storeApiKey(id, input.value.trim());
      dialog.close();
      if (model) useCloudModel(model);
    } catch (err) {
      status.textContent = err.message;
    }
  };
  input.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); save(); } });
  dialog.addEventListener('click', async e => {
    const what = e.target.dataset?.do;
    if (what === 'sign-in') {
      // the page is loaded again when OpenRouter sends the user back
      sessionStorage.setItem('connect', JSON.stringify({ model, draft: document.getElementById('chat-input').value }));
      location.href = `${API}/api/oauth/openrouter/login`;
    } else if (what === 'save') save();
    else if (what === 'remove') { await clearApiKey(id); if (!providers[id].configured) dialog.close(); }
  });
  dialog.addEventListener('close', () => dialog.remove());
  document.body.append(dialog);
  dialog.showModal();
}

async function storeApiKey(provider, key) {
  const r = await fetch(`${API}/api/keys`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ provider, key })
  });
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || 'The key could not be saved');
  await loadProviders();
  renderCloudProviders();
  await loadModels();
}

// Back from OpenRouter's sign-in page: carry on where the user left off.
async function finishSignIn() {
  const result = new URLSearchParams(location.search).get('openrouter');
  if (!result) return;
  history.replaceState({}, '', location.pathname);
  let left = {};
  try { left = JSON.parse(sessionStorage.getItem('connect')) || {}; } catch {}
  sessionStorage.removeItem('connect');
  if (left.draft) document.getElementById('chat-input').value = left.draft;
  await loadProviders();
  if (result === 'connected') {
    useCloudModel(left.model || freeModels[0]?.name || 'openrouter/openrouter/free');
    showToast('✓ Signed in to OpenRouter');
  } else {
    connectProvider('openrouter', left.model);
    document.querySelector('.connect-status').textContent = result === 'failed'
      ? 'OpenRouter did not hand over a key. Try again.' : 'The sign-in was not finished.';
  }
}

// ── APK Analysis (feeds App Analyzer's Clone Mode with real ground truth) ──────

function handleApkDrop(event) {
  event.preventDefault();
  event.currentTarget.classList.remove('drag-over');
  const file = event.dataTransfer.files[0];
  if (file) uploadAndAnalyzeApk(file);
}

function handleApkFileSelect(event) {
  const file = event.target.files[0];
  if (file) uploadAndAnalyzeApk(file);
  event.target.value = ''; // allow re-selecting the same file later
}

function setApkStatus(text, isError = false, isHtml = false) {
  const el = document.getElementById('apk-status');
  el.style.color = isError ? 'var(--danger)' : 'var(--muted)';
  if (isHtml) el.innerHTML = text; else el.textContent = text;
}

async function uploadAndAnalyzeApk(file) {
  if (!file.name.toLowerCase().endsWith('.apk')) {
    setApkStatus('Not an .apk file', true);
    return;
  }
  setApkStatus(`Uploading ${file.name}...`);
  try {
    const form = new FormData();
    form.append('file', file);
    const res = await fetch(`${API}/api/apk/upload`, { method: 'POST', body: form });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || 'Upload failed');
    await analyzeApkAtPath(data.path);
  } catch (err) {
    setApkStatus(`Error: ${escHtml(err.message)}`, true);
  }
}

async function analyzeApkAtPath(path) {
  setApkStatus('Decompiling APK... this can take a moment');
  try {
    const res = await fetch(`${API}/api/apk/analyze`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path })
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || 'Analysis failed');

    pendingApkContext = data.apk_context;
    const nameInput = document.getElementById('an-name');
    if (!nameInput.value.trim()) nameInput.value = data.app_name;

    const decompNote = data.decompiled
      ? `${data.strings_total.toLocaleString()} strings decompiled`
      : 'manifest only — bytecode decompile failed';
    setApkStatus(
      `✓ ${escHtml(data.app_name)} (${escHtml(data.package)}) — ${data.permissions.length} permissions, ` +
      `${data.activities.length} screens, ${decompNote}. ` +
      `<a href="#" id="apk-clear-link" style="color:var(--accent2)">clear</a>`,
      false, true
    );
    document.getElementById('apk-clear-link').onclick = (e) => { e.preventDefault(); clearApkContext(); };
    offerApkCode(path, data);
  } catch (err) {
    setApkStatus(`Error: ${escHtml(err.message)}`, true);
  }
}

// REA turns the compiled app back into readable code. It is a big download,
// so it is only fetched when somebody asks for it.
async function offerApkCode(path, apk) {
  const rea = await fetch(`${API}/api/rea/status`).then(r => r.json()).catch(() => null);
  if (!rea?.supported) return;
  const row = document.createElement('div');
  row.innerHTML = `<button class="btn btn-secondary btn-sm btn-full" style="margin:6px 0"></button>
    <div>Only for apps you made, or whose licence or owner allows it.</div>`;
  const button = row.firstElementChild;
  button.textContent = rea.installed ? '🔬 Read the app\'s code' : '🔬 Read the app\'s code (first sets up REA, about 900 MB)';
  button.onclick = () => readApkCode(path, apk, rea.installed, row);
  document.getElementById('apk-status').append(row);
}

async function readApkCode(path, apk, ready, row) {
  const context = pendingApkContext;
  const button = row.firstElementChild, note = row.lastElementChild;
  button.disabled = true;
  async function run(url, body) {
    const res = await fetch(API + url, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    for await (const data of readNdjson(res)) {
      if (data.error) throw new Error(data.error);
      if (data.done) return data;
      note.textContent = data.status;
    }
    throw new Error('Stopped before it was finished');
  }
  try {
    if (!ready) await run('/api/rea/install', {});
    const code = await run('/api/rea/decompile', { path, package: apk.package });
    // Another app may have been picked in the meantime.
    if (!row.isConnected) return;
    const parts = [];
    if (code.read) {
      pendingApkContext = `${context}\n\nThe app's own code, decompiled:\n${code.context}`;
      parts.push(`✓ Read ${code.read} of ${code.total} classes. Saved in ${code.folder}`);
    } else {
      parts.push('None of the app\'s own code could be found.');
    }
    if (code.made_with) parts.push(`This app was made with ${code.made_with}, which keeps most of the app's code in a form that can't be read here.`);
    note.textContent = parts.join(' ');
    button.remove();
  } catch (err) {
    note.textContent = `Error: ${err.message}`;
    button.disabled = false;
  }
}

function clearApkContext() {
  pendingApkContext = '';
  setApkStatus('');
}

async function findApksOnDevice() {
  const btn = document.getElementById('apk-scan-btn');
  btn.disabled = true; btn.textContent = 'Scanning...';
  try {
    const res = await fetch(`${API}/api/apk/scan`);
    const data = await res.json();
    showApkScanResults(data.results || []);
  } catch (err) {
    setApkStatus(`Scan failed: ${err.message}`, true);
  }
  btn.disabled = false; btn.textContent = '🔍 Find APKs on this device';
}

function showApkScanResults(results) {
  const overlay = document.createElement('div');
  overlay.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.55);display:flex;align-items:center;justify-content:center;z-index:9999';
  const list = results.length
    ? results.map(r => `
        <div class="apk-result-item" data-path="${escHtml(r.path)}">
          <span>${escHtml(r.name)}</span>
          <span class="apk-result-path">${escHtml(r.path)}</span>
        </div>`).join('')
    : '<p style="color:var(--muted);font-size:13px">No .apk files found in your home folder or any mounted drives.</p>';
  overlay.innerHTML = `
    <div style="background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:20px;max-width:520px;width:90%;max-height:70vh;display:flex;flex-direction:column;box-shadow:0 8px 30px rgba(0,0,0,.4)">
      <div style="font-weight:600;font-size:15px;margin-bottom:10px">APKs found (${results.length})</div>
      <div style="overflow-y:auto;flex:1;display:flex;flex-direction:column;gap:2px">${list}</div>
      <div style="display:flex;justify-content:flex-end;margin-top:14px">
        <button class="btn" style="padding:6px 14px" id="apk-scan-close-btn">Close</button>
      </div>
    </div>`;
  document.body.appendChild(overlay);
  overlay.querySelector('#apk-scan-close-btn').onclick = () => overlay.remove();
  overlay.addEventListener('click', (e) => { if (e.target === overlay) overlay.remove(); });
  overlay.querySelector('div[style*="overflow-y"]').addEventListener('click', (e) => {
    const item = e.target.closest('.apk-result-item');
    if (!item) return;
    overlay.remove();
    analyzeApkAtPath(item.dataset.path);
  });
}

// ── App Analyzer ───────────────────────────────────────────────────────────────

async function analyzeApp() {
  const model = document.getElementById('model-select').value;
  if (!model) { alert('Select a model first'); return; }
  if (!modelReady(model)) return;

  const name = document.getElementById('an-name').value.trim();
  if (!name) { alert('Enter an app name'); return; }

  const output = document.getElementById('analyze-output');
  output.innerHTML = '<div style="padding:20px;color:var(--muted)"><div class="thinking"><span></span><span></span><span></span></div> Analyzing...</div>';

  const btn = document.getElementById('analyze-btn');
  btn.disabled = true; btn.textContent = 'Analyzing...';

  const sendBtn = document.getElementById('send-features-btn');
  sendBtn.disabled = true;
  sendBtn.textContent = '⚡ Send features to Generator';

  const cloneMode = document.getElementById('an-clone').checked;
  lastAnalyzerAppName = name;
  lastAnalyzerFeatures = [];

  let text = '';

  try {
    const res = await fetch(`${API}/api/analyze`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        model,
        app_name: name,
        category: document.getElementById('an-category').value,
        description: document.getElementById('an-desc').value,
        reviews: document.getElementById('an-reviews').value,
        price_target: document.getElementById('an-price').value,
        clone_mode: cloneMode,
        apk_context: pendingApkContext,
      })
    });

    output.innerHTML = '';

    let renderPendingA = false;
    function flushRenderA() {
      renderPendingA = false;
      output.innerHTML = renderMarkdown(text);
      output.scrollTop = output.scrollHeight;
    }
    for await (const data of readNdjson(res)) {
      if (data.error) throw new Error(data.error);
      if (data.message?.content) {
        text += data.message.content;
        if (!renderPendingA) { renderPendingA = true; setTimeout(flushRenderA, 80); }
      }
      // Local Ollama's own final chunk carries real usage counts (flat
      // fields, not nested — this proxies Ollama's raw stream unchanged).
      // Cloud-routed analyze calls don't have these, so nothing to add.
      if (data.done && data.prompt_eval_count !== undefined) {
        addToWeeklyTokenUsage(data.prompt_eval_count + (data.eval_count || 0));
      }
    }
    // Final render with highlighting
    output.innerHTML = renderMarkdown(text);
    output.querySelectorAll('pre code').forEach(el => hljs.highlightElement(el));

    const featuresMatch = text.match(/```features\s*\n([\s\S]*?)```/);
    if (featuresMatch) {
      lastAnalyzerFeatures = featuresMatch[1].split('\n').map(l => l.replace(/^[-*\d.\s]+/, '').trim()).filter(Boolean);
    }
    // The dedicated ```features block is the last thing the model writes, so
    // it's the first casualty of a truncated/cut-off response — and plain
    // (non-Clone Mode) analyses never produce one at all. Either way, fall
    // back to pulling bullet points straight out of whichever feature
    // section the model actually reached, so the button still works.
    if (!lastAnalyzerFeatures.length) {
      let bullets = extractBulletsFromSection(text, /#{2,6}\s*1\.\s*Complete Feature Inventory/i);
      if (!bullets.length) bullets = extractBulletsFromSection(text, /#{2,6}\s*2\.\s*Core Features/i);
      lastAnalyzerFeatures = bullets;
    }
    if (lastAnalyzerFeatures.length) {
      sendBtn.disabled = false;
      sendBtn.textContent = `⚡ Send ${lastAnalyzerFeatures.length} features to Generator`;
    }
  } catch (err) {
    output.innerHTML = `<p style="color:var(--danger)">Error: ${escHtml(err.message)}</p>`;
  }

  btn.disabled = false; btn.textContent = 'Analyze & Plan';
}

// Pulls flat bullet points out of one markdown section (from `headingRegex`
// up to the next `## ` heading, or end of text) — used as a fallback feature
// source when the model didn't produce (or reach) the dedicated machine-
// parsed ```features block.
function extractBulletsFromSection(text, headingRegex) {
  const startMatch = text.match(headingRegex);
  if (!startMatch) return [];
  const rest = text.slice(startMatch.index + startMatch[0].length);
  const endIdx = rest.search(/\n#{2,6}\s/);
  const section = endIdx === -1 ? rest : rest.slice(0, endIdx);
  return section.split('\n')
    .map(l => l.trim())
    .filter(l => /^[-*]\s+/.test(l))
    .map(l => l.replace(/^[-*]\s+/, '').replace(/\*\*/g, '').trim())
    .filter(Boolean);
}

function sendFeaturesToGenerator() {
  if (!lastAnalyzerFeatures.length) return;
  document.getElementById('gen-name').value = lastAnalyzerAppName;
  features = [...lastAnalyzerFeatures];
  renderFeatureTags();
  switchTab('generate');
  generateProject();
}

// ── Project Generator ──────────────────────────────────────────────────────────

function addFeature() {
  const input = document.getElementById('gen-feature-input');
  const val = input.value.trim();
  if (!val || features.includes(val)) { input.value = ''; return; }
  features.push(val);
  input.value = '';
  renderFeatureTags();
}

function removeFeature(f) {
  features = features.filter(x => x !== f);
  renderFeatureTags();
}

function renderFeatureTags() {
  document.getElementById('feature-tags').innerHTML = features.map((f, i) => `
    <span class="feature-tag">${escHtml(f)}
      <button data-idx="${i}" class="remove-feature-btn">×</button>
    </span>
  `).join('');
}

let foundGame = { name: '', rules: '' };
let studied = { key: '', design: '' };
let readingGame = null; // stops the reading of a game's files
let installedGames = [];

async function listInstalledGames() {
  installedGames = await fetch(`${API}/api/games/installed`).then(r => r.json()).then(d => d.games || []).catch(() => []);
  document.getElementById('installed-games').innerHTML = installedGames.map(g => `<option value="${escHtml(g.path)}">${escHtml(g.name)}</option>`).join('');
}

// Reads the game's own files and has the model write down how it works.
async function studyGame(model, name, path) {
  const key = `${model}|${path}`;
  if (studied.key === key) return studied.design;
  const say = text => { document.getElementById('game-results').textContent = text; };
  const run = async (url, body) => {
    const res = await fetch(API + url, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal: readingGame.signal,
    });
    if (!res.ok) throw new Error(await responseError(res));
    for await (const data of readNdjson(res)) {
      if (data.error) throw new Error(data.error);
      if (data.done) return data;
      say(data.status);
    }
    throw new Error('Stopped before it was finished');
  };
  const read = await run('/api/games/read', { path });
  const study = await run('/api/games/study', { folder: read.folder, name, model });
  say(`\u2713 ${read.engine}: read ${read.files} files, studied ${study.read} of ${study.parts} parts. Saved in ${read.folder}. ${read.note} ` +
    (study.problem ? `Stopped early: ${study.problem} Generate again later to carry on from there.` : ''));
  studied = { key: study.problem ? '' : key, design: study.design };
  return study.design;
}

// "make me a game identical to X" typed in the chat: the name X, or ''.
function gameAskedFor(text) {
  const found = text.match(/^(?:please |can you |could you )*(?:make|build|create|write|clone|copy|recreate|remake)\b.{0,40}?\b(?:game|clone|copy|remake)\b.{0,30}?\b(?:identical(?: to)?|same as|exactly like|just like|like|of)\s+(?:the\s+(?:game\s+)?)?([^\n.!?]{2,60})[.!?]*$/i);
  if (found) return found[1].trim();
  // "recreate gta 6 from start to finish": could be something else, so ask.
  const maybe = text.match(/^(?:please |can you |could you )*(?:recreate|remake|clone|copy)\s+(?:the\s+)?(?:game\s+)?([\w][\w :'&!.-]{1,40}?)(?:[,.]?\s+(?:from|with|the whole|the full|exactly|completely|including|and|as|in|game)\b[^\n]*)?[.!?]*$/i);
  if (!maybe || /\b(app|page|site|website|repo|repository|file|folder|function|code|project|this|that|it|my|button|layout|design|table)\b/i.test(maybe[1])) return '';
  return confirm(`Make an original game in the style of "${maybe[1]}"? It gets its own name, characters, art and levels.`) ? maybe[1].trim() : '';
}

function recreateGame(name) {
  document.getElementById('gen-name').value = name;
  document.getElementById('game-path').value = '';
  const platform = document.getElementById('gen-platform');
  platform.value = 'game';
  platform.dispatchEvent(new Event('change'));
  switchTab('generate');
  generateProject();
}

async function findGame() {
  const name = document.getElementById('gen-name').value.trim();
  if (!name) { alert('Enter the name of the game'); return; }
  const button = document.getElementById('find-game-btn');
  const results = document.getElementById('game-results');
  button.disabled = true;
  results.textContent = 'Looking...';
  try {
    const res = await fetch(`${API}/api/games/find?name=${encodeURIComponent(name)}`);
    if (!res.ok) throw new Error(await responseError(res));
    const found = await res.json();
    foundGame = { name, rules: found.rules?.text || '' };
    const link = (url, text) => /^https?:/.test(url) ? `<a href="${escHtml(url)}" target="_blank" rel="noopener">${escHtml(text)}</a>` : escHtml(text);
    const row = (game, repo, facts) => `<div style="margin:6px 0">${link(repo || game.url, game.name)}
      ${repo && game.url !== repo && game.url ? `(${link(game.url, 'website')})` : ''}
      ${/^https:\/\/github\.com\/[^/]+\/[^/]+\/?$/.test(repo) ? `<button class="btn btn-secondary btn-sm" data-repo="${escHtml(repo)}">Get source</button>` : ''}
      <div>${facts.flat().filter(Boolean).map(escHtml).join(' · ')}</div></div>`;
    const parts = [];
    if (found.remakes.length) {
      parts.push(`<b>Open-source remakes (${found.remakes.length} of ${found.total})</b>`,
        ...found.remakes.map(g => row(g, g.repo, [g.type, g.status, g.langs, g.licenses,
          g.content === 'commercial' && 'uses files of the original game'])),
        `<div>List: ${link('https://osgameclones.com', 'Open Source Game Clones')}, CC BY 4.0</div>`);
    }
    if (found.github.length) {
      parts.push('<b>Also on GitHub</b>', ...found.github.map(g => row(g, g.url, [`★ ${g.stars}`, g.langs, g.license, g.about])));
    }
    parts.push(found.rules
      ? `<div>✓ Generate Code will follow the rules from ${link(found.rules.url, 'Wikipedia: ' + found.rules.title)}.</div>`
      : '<div>No written rules were found, so Generate Code relies on the model\'s memory. Describe the game under Features.</div>');
    parts.push(...found.problems.map(p => `<div style="color:var(--danger)">${escHtml(p)}</div>`));
    results.innerHTML = parts.join('');
    results.querySelectorAll('[data-repo]').forEach(b => { b.onclick = () => downloadGame(b); });
  } catch (err) {
    results.textContent = `Error: ${err.message}`;
  }
  button.disabled = false;
}

async function downloadGame(button) {
  button.disabled = true;
  button.textContent = 'Downloading...';
  try {
    const res = await fetch(`${API}/api/games/download`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ repo: button.dataset.repo }),
    });
    if (!res.ok) throw new Error(await responseError(res));
    const { folder } = await res.json();
    button.replaceWith(`✓ Saved in ${folder}. Its README says how to start it.`);
  } catch (err) {
    button.replaceWith(`Error: ${err.message}`);
  }
}

// Has the server check the files, and the model fix what is broken. A game is
// also played for a few seconds. Returns the files as they are at the end, and
// hands them to keep() whenever they got better, so stopping loses nothing.
let checkingProject = null, writingProject = null;

async function checkProject(model, name, platform, content, keep) {
  checkingProject = new AbortController();
  const { signal } = checkingProject;
  const status = document.getElementById('save-project-status');
  const say = (text, colour = 'var(--muted)') => { status.textContent = text; status.style.color = colour; };
  const repair = async errors => {
    const res = await fetch(`${API}/api/project/repair`, {
      method: 'POST', signal,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, app_name: name, platform, content, errors, game_rules: platform === 'game' ? foundGame.rules : '' })
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    let result, written = 0;
    for await (const event of readNdjson(res)) {
      if (event.type === 'problems') { say(`Fixing ${event.problems.length} problem(s): ${event.problems.slice(0, 3).join('; ')}`); written = 0; }
      else if (event.type === 'file') { say(`Repairing ${event.name}...`); written = 0; }
      else if (event.type === 'text') { written += event.text.length; document.getElementById('gen-btn').textContent = `Fixing... ${Math.round(written / 1000)}k (press to stop)`; }
      else if (event.type === 'saved') keep(content = event.content);
      else if (event.type === 'usage') addToWeeklyTokenUsage(event.tokens);
      else if (event.type === 'checked') result = event;
    }
    if (!result) throw new Error('the check stopped early');
    keep(content = result.content);
    return result;
  };
  try {
    say('Checking the files...');
    let result = await repair([]), errors = [];
    const fixed = new Set(result.fixed);
    if (platform === 'game' && result.files['index.html']) {
      say('Playing the game for a few seconds...');
      errors = await tryPage(result.files);
      for (let inVain = 0; errors.length && inVain < 3;) {
        const before = { content, result, errors };
        result = await repair(errors);
        say('Playing it again...');
        errors = await tryPage(result.files);
        if (errors.length > before.errors.length) { ({ content, result, errors } = before); keep(content); break; }
        inVain = errors.length < before.errors.length ? 0 : inVain + 1;
        result.fixed.forEach(file => fixed.add(file));
        result.problems = result.problems.filter(p => !before.errors.includes(p));
      }
    }
    const left = [...new Set([...result.problems, ...errors])];
    const repaired = fixed.size ? ` Repaired: ${[...fixed].join(', ')}.` : '';
    if (left.length) say(`Still to fix: ${left.slice(0, 5).join('; ')}.${repaired} Generating again or using a larger model may help.`, 'var(--danger)');
    else say(`\u2713 Checked, no problems found.${repaired}`, 'var(--accent)');
  } catch (err) {
    if (signal.aborted) say('Stopped. These are the files as they were by then. Try them, or generate again.');
    else say(`Could not finish checking: ${err.message}`, 'var(--danger)');
  }
  checkingProject = null;
  return content;
}

async function generateProject() {
  if (readingGame) { readingGame.abort(); return; }
  if (writingProject || checkingProject) { (writingProject || checkingProject).abort(); return; }
  const model = document.getElementById('model-select').value;
  if (!model) { alert('Select a model first'); return; }
  if (!modelReady(model)) return;
  const name = document.getElementById('gen-name').value.trim();
  if (!name) { alert('Enter an app name'); return; }

  const platform = document.getElementById('gen-platform').value;
  let rules = '';
  if (platform === 'game') {
    if (foundGame.name !== name) await findGame();
    rules = foundGame.rules;
    const plain = text => text.toLowerCase().replace(/[^a-z0-9]/g, '');
    await listInstalledGames();
    const path = document.getElementById('game-path').value.trim() || installedGames.find(g => plain(g.name) === plain(name))?.path;
    if (path) {
      readingGame = new AbortController();
      document.getElementById('gen-btn').textContent = 'Skip reading the game\'s files';
      try {
        rules = `Taken from the game's own files:\n${await studyGame(model, name, path)}\n\n${rules}`;
      } catch (err) {
        document.getElementById('game-results').textContent = `${err.name === 'AbortError' ? 'Skipped the game\'s files' : `The game's files could not be used: ${err.message}`}. Going by its written rules instead.`;
      }
      readingGame = null;
    }
  }

  const output = document.getElementById('generate-output');
  output.innerHTML = '<div style="padding:20px;color:var(--muted)"><div class="thinking"><span></span><span></span><span></span></div> Generating project...</div>';

  lastGeneratedAppName = name;
  lastGeneratedContent = '';
  document.getElementById('save-project-btn').disabled = true;
  document.getElementById('save-project-status').textContent = '';

  const btn = document.getElementById('gen-btn');
  btn.textContent = 'Generating... (press to stop)';
  writingProject = new AbortController();

  let text = '';
  const keep = content => {
    lastGeneratedContent = content;
    for (const id of ['save-project-btn', 'run-project-btn', 'build-apk-btn']) document.getElementById(id).disabled = false;
  };

  try {
    const res = await fetch(`${API}/api/generate`, {
      method: 'POST', signal: writingProject.signal,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        model,
        app_name: name,
        platform,
        features,
        game_rules: rules,
      })
    });

    output.innerHTML = '';

    let renderPendingG = false;
    function flushRenderG() {
      renderPendingG = false;
      if (!writingProject) return;
      output.innerHTML = '<pre><code>' + escHtml(text) + '</code></pre>';
      btn.textContent = `Writing... ${Math.round(text.length / 1000)}k (press to stop)`;
    }
    for await (const data of readNdjson(res)) {
      if (data.error) throw new Error(data.error);
      if (data.message?.content) {
        text += data.message.content;
        if (!renderPendingG) { renderPendingG = true; setTimeout(flushRenderG, 80); }
      }
      if (data.done && data.prompt_eval_count !== undefined) {
        addToWeeklyTokenUsage(data.prompt_eval_count + (data.eval_count || 0));
      }
    }
    writingProject = null;
    btn.textContent = 'Checking... (press to stop)';
    keep(text);
    text = await checkProject(model, name, platform, text, keep);
    keep(text);
    output.innerHTML = renderMarkdown(text);
    output.querySelectorAll('pre code').forEach(el => hljs.highlightElement(el));
  } catch (err) {
    if (text.trim()) {
      keep(text);
      const status = document.getElementById('save-project-status');
      status.textContent = `${err.name === 'AbortError' ? 'Stopped' : `Broke off (${err.message})`}. What was written so far is kept, but it is not complete.`;
      status.style.color = 'var(--muted)';
    } else if (err.name === 'AbortError') output.innerHTML = '<p style="color:var(--muted)">Stopped.</p>';
    else output.innerHTML = `<p style="color:var(--danger)">Error: ${escHtml(err.message)}</p>`;
  }

  writingProject = null;
  btn.disabled = false; btn.textContent = 'Generate Code';
}

function copyGenerateOutput() {
  const output = document.getElementById('generate-output');
  navigator.clipboard.writeText(output.innerText);
}

// ── Load Saved Project ──────────────────────────────────────────────────────────

async function showLoadProjectModal() {
  let projects;
  try {
    const res = await fetch(`${API}/api/projects/list`);
    const data = await res.json();
    projects = data.projects || [];
  } catch (err) {
    alert('Could not list saved projects: ' + err.message);
    return;
  }

  const overlay = document.createElement('div');
  overlay.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.55);display:flex;align-items:center;justify-content:center;z-index:9999';
  const list = projects.length
    ? projects.map(p => `
        <div class="apk-result-item" data-name="${escHtml(p.name)}">
          <span>${escHtml(p.name)}</span>
          <span class="apk-result-path">${new Date(p.modified * 1000).toLocaleString()}</span>
        </div>`).join('')
    : `<p style="color:var(--muted);font-size:13px">No saved projects found yet — use Save to Disk after generating one.</p>`;
  overlay.innerHTML = `
    <div style="background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:20px;max-width:520px;width:90%;max-height:70vh;display:flex;flex-direction:column;box-shadow:0 8px 30px rgba(0,0,0,.4)">
      <div style="font-weight:600;font-size:15px;margin-bottom:10px">Saved Projects (${projects.length})</div>
      <div style="overflow-y:auto;flex:1;display:flex;flex-direction:column;gap:2px">${list}</div>
      <div style="display:flex;justify-content:flex-end;margin-top:14px">
        <button class="btn" style="padding:6px 14px" id="load-project-close-btn">Close</button>
      </div>
    </div>`;
  document.body.appendChild(overlay);
  overlay.querySelector('#load-project-close-btn').onclick = () => overlay.remove();
  overlay.addEventListener('click', (e) => { if (e.target === overlay) overlay.remove(); });
  overlay.querySelector('div[style*="overflow-y"]').addEventListener('click', (e) => {
    const item = e.target.closest('.apk-result-item');
    if (!item) return;
    overlay.remove();
    loadSavedProject(item.dataset.name);
  });
}

async function loadSavedProject(name) {
  const output = document.getElementById('generate-output');
  output.innerHTML = '<div style="padding:20px;color:var(--muted)"><div class="thinking"><span></span><span></span><span></span></div> Loading...</div>';
  try {
    const res = await fetch(`${API}/api/projects/load`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name })
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || 'Load failed');

    lastGeneratedContent = data.content;
    lastGeneratedAppName = name;
    document.getElementById('gen-name').value = name;
    output.innerHTML = '<pre><code>' + escHtml(data.content) + '</code></pre>';
    document.getElementById('save-project-btn').disabled = false;
    document.getElementById('run-project-btn').disabled = false;
    document.getElementById('build-apk-btn').disabled = false;
    document.getElementById('save-project-status').textContent = `Loaded ${data.file_count} files from ${data.project_dir}`;
    document.getElementById('save-project-status').style.color = 'var(--muted)';
  } catch (err) {
    output.innerHTML = `<p style="color:var(--danger)">Error: ${escHtml(err.message)}</p>`;
  }
}

let modelRankMap = {};  // model name → rank number

// Fetch model rankings (cached server-side for 24h) and populate the rank map.
async function loadModelRankings() {
  try {
    const r = await fetch(`${API}/api/models/rankings`);
    if (!r.ok) return;
    const d = await r.json();
    modelRankMap = {};
    for (const models of Object.values(d.rankings || {})) {
      for (const m of models) modelRankMap[m.name] = m.rank;
    }
  } catch {}
}

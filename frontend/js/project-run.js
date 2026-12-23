// ── Save Project to Disk ───────────────────────────────────────────────────────

async function saveProjectToDisk() {
  const btn = document.getElementById('save-project-btn');
  const status = document.getElementById('save-project-status');
  if (!lastGeneratedContent) { status.textContent = 'Generate a project first'; return; }

  btn.disabled = true;
  btn.textContent = 'Saving...';
  status.style.color = 'var(--muted)';
  status.textContent = '';

  try {
    const r = await fetch(`${API}/api/save-project`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        app_name: lastGeneratedAppName,
        content: lastGeneratedContent,
        save_dir: document.getElementById('save-dir-input').value.trim() || saveDir
      })
    });

    if (!r.ok) {
      const err = await r.json();
      throw new Error(err.detail || 'Save failed');
    }

    const result = await r.json();
    status.style.color = 'var(--accent)';
    status.innerHTML = `✓ Saved ${result.file_count} files to:<br><code style="font-size:10px;word-break:break-all">${result.project_dir}</code>`;
  } catch (err) {
    status.style.color = 'var(--danger)';
    status.textContent = 'Error: ' + err.message;
  }

  btn.disabled = false;
  btn.textContent = '💾 Save to Disk';
}

// ── Run Generated Project (Generate Project → Run Code) ────────────────────────

let currentProjectRunId = null;

// Needs a real path on disk for Run Code/Build APK to act on — re-saving
// here is idempotent (just rewrites the same files), so the user doesn't
// have to click Save to Disk separately first.
async function saveGeneratedProjectForAction() {
  const r = await fetch(`${API}/api/save-project`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      app_name: lastGeneratedAppName,
      content: lastGeneratedContent,
      save_dir: document.getElementById('save-dir-input').value.trim() || saveDir
    })
  });
  const result = await r.json();
  if (!r.ok) throw new Error(result.detail || 'Save failed');
  const status = document.getElementById('save-project-status');
  status.style.color = 'var(--accent)';
  status.innerHTML = `✓ Saved ${result.file_count} files to:<br><code style="font-size:10px;word-break:break-all">${result.project_dir}</code>`;
  return result.project_dir;
}

async function runGeneratedProject() {
  if (!lastGeneratedContent) return;
  const runBtn = document.getElementById('run-project-btn');
  runBtn.disabled = true;
  runBtn.textContent = 'Saving...';

  let projectDir;
  try {
    projectDir = await saveGeneratedProjectForAction();
  } catch (err) {
    alert('Could not save project before running: ' + err.message);
    runBtn.disabled = false;
    runBtn.textContent = '▶ Run Code';
    return;
  }

  runBtn.disabled = false;
  runBtn.textContent = '▶ Run Code';
  switchTab('runner');
  startProjectRun(projectDir, document.getElementById('gen-platform').value, lastGeneratedAppName);
}

async function ensureExpoTokenConfigured() {
  const res = await fetch(`${API}/api/keys/expo`);
  const data = await res.json();
  if (data.configured) return true;

  const token = prompt('Building a real .apk uses EAS Build (Expo\'s free cloud build service). Paste an Expo access token to continue — get one at expo.dev under Account Settings → Access Tokens:');
  if (!token || !token.trim()) return false;

  const r = await fetch(`${API}/api/keys/expo`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ token: token.trim() })
  });
  const result = await r.json();
  if (!r.ok) {
    alert('Token rejected: ' + (result.detail || 'unknown error'));
    return false;
  }
  return true;
}

async function checkAndroidSdkStatus() {
  const note = document.getElementById('build-apk-sdk-note');
  const select = document.getElementById('build-apk-method');
  try {
    const res = await fetch(`${API}/api/project/android-sdk-status`);
    const data = await res.json();
    if (data.available) {
      note.textContent = `✓ Local Android SDK found (${data.path}) — no account needed for local builds.`;
      select.value = 'local-debug';
    } else {
      note.textContent = 'No local Android SDK found on this machine — use EAS Cloud, or ask to have a local SDK set up.';
      select.value = 'eas';
    }
  } catch {
    note.textContent = '';
  }
}

async function buildApk() {
  if (!lastGeneratedContent) return;
  const method = document.getElementById('build-apk-method').value;
  if (method === 'eas' && !(await ensureExpoTokenConfigured())) return;

  const buildBtn = document.getElementById('build-apk-btn');
  buildBtn.disabled = true;
  buildBtn.textContent = 'Saving...';

  let projectDir;
  try {
    projectDir = await saveGeneratedProjectForAction();
  } catch (err) {
    alert('Could not save project before building: ' + err.message);
    buildBtn.disabled = false;
    buildBtn.textContent = 'Build Android APK';
    return;
  }

  buildBtn.disabled = false;
  buildBtn.textContent = 'Build Android APK';
  switchTab('runner');
  startApkBuild(projectDir, lastGeneratedAppName, method);
}

async function startApkBuild(projectDir, appName, method) {
  const panel = document.getElementById('project-run-panel');
  const title = document.getElementById('project-run-title');
  const status = document.getElementById('project-run-status');
  const log = document.getElementById('project-run-log');
  const openLink = document.getElementById('project-run-open-link');
  const iframe = document.getElementById('project-run-iframe');
  const stopBtn = document.getElementById('project-run-stop-btn');
  const isEas = method === 'eas';
  const endpoint = isEas ? '/api/project/build-apk' : '/api/project/build-apk-local';
  const body = isEas
    ? { project_dir: projectDir }
    : { project_dir: projectDir, build_type: method === 'local-release' ? 'release' : 'debug' };
  const statusLabels = {
    configuring: 'Configuring EAS Build...',
    installing: 'Installing the project\'s packages (first time only)...',
    prebuild: 'Generating native Android project (first time only)...',
    building: isEas ? 'Building on Expo\'s servers (this can take 5-20+ minutes)...' : 'Building locally with Gradle...',
    downloading: 'Downloading .apk...'
  };

  panel.style.display = 'block';
  title.textContent = `Building APK: ${appName}`;
  status.textContent = 'Starting...';
  status.style.color = 'var(--muted)';
  log.textContent = '';
  openLink.style.display = 'none';
  iframe.style.display = 'none';
  iframe.src = 'about:blank';
  stopBtn.disabled = true; // no cancel endpoint for either build path — closing/navigating away just stops watching it, the build itself keeps running
  currentProjectRunId = null;

  try {
    const res = await fetch(`${API}${endpoint}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    });
    for await (const data of readNdjson(res)) {
      if (data.type === 'status') {
        status.textContent = statusLabels[data.status] || data.status;
      } else if (data.type === 'log') {
        log.textContent += data.text;
        log.scrollTop = log.scrollHeight;
      } else if (data.type === 'ready') {
        status.textContent = '✓ Built';
        status.style.color = 'var(--accent)';
        log.textContent += `\nAPK saved to: ${data.path}\n`;
        log.scrollTop = log.scrollHeight;
      } else if (data.type === 'error') {
        status.textContent = '✗ ' + data.text.trim().split('\n')[0];
        status.style.color = 'var(--danger)';
        log.textContent += data.text;
      }
    }
  } catch (err) {
    status.textContent = 'Error: ' + err.message;
    status.style.color = 'var(--danger)';
  }
}

async function startProjectRun(projectDir, platform, appName) {
  const panel = document.getElementById('project-run-panel');
  const title = document.getElementById('project-run-title');
  const status = document.getElementById('project-run-status');
  const log = document.getElementById('project-run-log');
  const openLink = document.getElementById('project-run-open-link');
  const iframe = document.getElementById('project-run-iframe');
  const stopBtn = document.getElementById('project-run-stop-btn');
  const statusLabels = {
    installing: 'Installing dependencies...',
    installing_web_deps: 'Installing web support...',
    starting: 'Starting dev server...'
  };

  panel.style.display = 'block';
  title.textContent = `Running: ${appName}`;
  status.textContent = 'Starting...';
  status.style.color = 'var(--muted)';
  log.textContent = '';
  openLink.style.display = 'none';
  iframe.style.display = 'none';
  iframe.src = 'about:blank';
  stopBtn.disabled = true; // only meaningful once a dev server is actually up — see startProjectRun's 'ready' handling
  currentProjectRunId = null;

  try {
    const res = await fetch(`${API}/api/project/run`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ project_dir: projectDir, platform })
    });
    for await (const data of readNdjson(res)) {
      if (data.type === 'run_id') {
        currentProjectRunId = data.run_id;
      } else if (data.type === 'status') {
        status.textContent = statusLabels[data.status] || data.status;
      } else if (data.type === 'log') {
        log.textContent += data.text;
        log.scrollTop = log.scrollHeight;
      } else if (data.type === 'ready') {
        status.style.color = 'var(--accent)';
        if (data.desktop) {
          status.textContent = '✓ Running — the desktop window is open on your screen';
          openLink.style.display = 'none';
          iframe.style.display = 'none';
        } else if (data.url) {
          status.textContent = '✓ Running';
          openLink.href = data.url;
          openLink.style.display = '';
          iframe.src = data.url;
          iframe.style.display = 'block';
        } else {
          status.textContent = '✓ Running';
        }
        currentProjectRunId = data.run_id;
        stopBtn.disabled = false;
      } else if (data.type === 'error') {
        status.textContent = '✗ ' + data.text.trim().split('\n')[0];
        status.style.color = 'var(--danger)';
        log.textContent += data.text;
      }
    }
  } catch (err) {
    status.textContent = 'Error: ' + err.message;
    status.style.color = 'var(--danger)';
  }
}

async function stopProjectRun() {
  if (!currentProjectRunId) return;
  const stopBtn = document.getElementById('project-run-stop-btn');
  stopBtn.disabled = true;
  try {
    await fetch(`${API}/api/project/run/${currentProjectRunId}/stop`, { method: 'POST' });
    document.getElementById('project-run-status').textContent = 'Stopped';
    document.getElementById('project-run-status').style.color = 'var(--muted)';
    document.getElementById('project-run-open-link').style.display = 'none';
    const iframe = document.getElementById('project-run-iframe');
    iframe.style.display = 'none';
    iframe.src = 'about:blank';
  } catch {}
  currentProjectRunId = null;
}

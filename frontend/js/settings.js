// ── Save Location Config ───────────────────────────────────────────────────────

let saveDir = '';
let lastGeneratedAppName = '';
let lastGeneratedContent = '';

async function loadSaveDirConfig() {
  try {
    const r = await fetch(`${API}/api/config`);
    const cfg = await r.json();
    saveDir = cfg.save_dir || '';
    document.getElementById('save-dir-input').value = saveDir;
  } catch {}
}

async function saveDirConfig() {
  const val = document.getElementById('save-dir-input').value.trim();
  const status = document.getElementById('save-dir-status');
  if (!val) { status.textContent = 'Enter a path first'; return; }
  try {
    await fetch(`${API}/api/config`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ save_dir: val })
    });
    saveDir = val;
    status.style.color = 'var(--accent)';
    status.textContent = '✓ Saved';
    setTimeout(() => status.textContent = '', 2000);
  } catch (err) {
    status.style.color = 'var(--danger)';
    status.textContent = 'Error: ' + err.message;
  }
}

// ── Backup / Restore ───────────────────────────────────────────────────────────

async function downloadBackup() {
  const status = document.getElementById('backup-status');
  status.style.color = 'var(--muted)';
  status.textContent = 'Preparing...';
  try {
    const r = await fetch(`${API}/api/backup/export`);
    if (!r.ok) throw new Error('Export failed');
    const blob = await r.blob();
    const disposition = r.headers.get('Content-Disposition') || '';
    const match = disposition.match(/filename="(.+)"/);
    const filename = match ? match[1] : 'llm-coder-backup.zip';
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url; a.download = filename;
    document.body.appendChild(a); a.click(); a.remove();
    URL.revokeObjectURL(url);
    status.style.color = 'var(--accent)';
    status.textContent = '✓ Downloaded';
    setTimeout(() => status.textContent = '', 2000);
  } catch (err) {
    status.style.color = 'var(--danger)';
    status.textContent = 'Error: ' + err.message;
  }
}

async function restoreBackup() {
  const input = document.getElementById('restore-file-input');
  const file = input.files[0];
  if (!file) return;
  if (!confirm('Restore from this backup? This will overwrite your current conversations, skills, routines, contacts, and calendar events.')) {
    input.value = '';
    return;
  }
  const status = document.getElementById('backup-status');
  status.style.color = 'var(--muted)';
  status.textContent = 'Restoring...';
  try {
    const formData = new FormData();
    formData.append('file', file);
    const r = await fetch(`${API}/api/backup/import`, { method: 'POST', body: formData });
    if (!r.ok) { const e = await r.json(); throw new Error(e.detail || 'Restore failed'); }
    const d = await r.json();
    status.style.color = 'var(--accent)';
    status.textContent = `✓ Restored ${d.restored.length} file(s) — reload the page`;
  } catch (err) {
    status.style.color = 'var(--danger)';
    status.textContent = 'Error: ' + err.message;
  }
  input.value = '';
}

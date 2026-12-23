// ── File Explorer (Windows Explorer style) ────────────────────────────────────

let fileCurrentPath = '';            // absolute path ('' until the first /api/files/list reply sets it)
let exHomePath = '';                 // absolute home path, learned from /api/files/roots
let exRoots = { places: [], devices: [], network: [] }; // sidebar entries (Thunar-style)
let exAllEntries = [];               // current listing: [{name, path, isDir, size, modified}]
let exHistory = [];
let exHistoryIdx = -1;
let exSortKey = 'name';
let exSortDir = 1;
let exSelected = null;
let exCreating = null;               // 'file' | 'dir' while the inline name box is open
let exInited = false;

const EX_COLLATOR = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' });

function exExt(name) { const m = /\.([^.]+)$/.exec(name); return m ? m[1].toLowerCase() : ''; }

const EX_TYPE_LABELS = {
  txt: 'Text Document', md: 'Markdown Document', log: 'Log File', pdf: 'PDF Document',
  html: 'HTML Document', htm: 'HTML Document', css: 'Style Sheet', js: 'JavaScript File',
  ts: 'TypeScript File', py: 'Python File', rs: 'Rust Source File', go: 'Go Source File',
  c: 'C Source File', cpp: 'C++ Source File', h: 'Header File', sh: 'Shell Script',
  json: 'JSON File', xml: 'XML Document', yaml: 'YAML Document', yml: 'YAML Document',
  png: 'PNG Image', jpg: 'JPG File', jpeg: 'JPEG File', gif: 'GIF File', svg: 'SVG Document',
  webp: 'WebP Image', bmp: 'Bitmap Image', ico: 'Icon File',
  mp3: 'MP3 Audio', wav: 'Wave Sound', flac: 'FLAC Audio', ogg: 'OGG Audio',
  mp4: 'MP4 Video', mkv: 'MKV Video', webm: 'WebM Video', avi: 'AVI Video',
  zip: 'ZIP Archive', tar: 'TAR Archive', gz: 'GZip Archive', '7z': '7-Zip Archive', xz: 'XZ Archive',
  exe: 'Application', msi: 'Installer Package', deb: 'Debian Package', rpm: 'RPM Package',
  apk: 'Android Package', iso: 'Disc Image', torrent: 'Torrent File',
};

const EX_ICON_COLORS = {
  py: '#3776ab', js: '#b9972e', ts: '#3178c6', html: '#e34c26', css: '#2965f1', json: '#b58a0c',
  rs: '#d97706', go: '#0088a8', c: '#55606b', cpp: '#00599c', sh: '#4e8f2f', java: '#b07219',
  md: '#7d8590', txt: '#7d8590', log: '#7d8590',
  png: '#a855f7', jpg: '#a855f7', jpeg: '#a855f7', gif: '#a855f7', webp: '#a855f7', svg: '#a855f7', bmp: '#a855f7', ico: '#a855f7',
  mp3: '#22c55e', wav: '#22c55e', flac: '#22c55e', ogg: '#22c55e',
  mp4: '#ec4899', mkv: '#ec4899', webm: '#ec4899', avi: '#ec4899',
  zip: '#d97706', tar: '#d97706', gz: '#d97706', '7z': '#d97706', xz: '#d97706',
  pdf: '#dc2626', exe: '#0d9488', msi: '#0d9488', deb: '#0d9488', rpm: '#0d9488', apk: '#22c55e', iso: '#6b7280',
};

function exTypeLabel(e) {
  if (e.isDir) return 'File folder';
  const ext = exExt(e.name);
  return EX_TYPE_LABELS[ext] || (ext ? ext.toUpperCase() + ' File' : 'File');
}

function exFormatSize(bytes) {
  if (bytes < 1024) return bytes + ' B';
  if (bytes < 1048576) return (bytes / 1024).toFixed(1) + ' KB';
  if (bytes < 1073741824) return (bytes / 1048576).toFixed(1) + ' MB';
  return (bytes / 1073741824).toFixed(1) + ' GB';
}

function exFormatDate(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  return d.toLocaleString([], { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' });
}

function exIconSvg(e) {
  if (e.isDir) {
    return `<svg width="20" height="20" viewBox="0 0 24 24"><path d="M2.5 5.5A1.5 1.5 0 0 1 4 4h4.7c.5 0 .97.2 1.32.55L11.4 6h8.1A1.5 1.5 0 0 1 21 7.5v11a1.5 1.5 0 0 1-1.5 1.5h-15A1.5 1.5 0 0 1 3 18.5z" fill="#f0b64a" stroke="#b98a4a" stroke-width="1"/><path d="M3 9.7h18" stroke="#c98d2e" stroke-width="1"/></svg>`;
  }
  const ext = exExt(e.name);
  const color = EX_ICON_COLORS[ext] || '#6b7280';
  const label = (ext || 'FILE').toUpperCase().slice(0, 4);
  const fs = label.length >= 4 ? 5 : 6;
  return `<svg width="20" height="20" viewBox="0 0 24 24"><path d="M6 2.5h8l5 5V21a.5.5 0 0 1-.5.5h-12A.5.5 0 0 1 6 21z" fill="#e9edf2" stroke="#9aa4b2" stroke-width="1"/><path d="M14 2.5v5h5" fill="none" stroke="#9aa4b2" stroke-width="1"/><text x="12.5" y="18" text-anchor="middle" font-size="${fs}" font-weight="700" fill="${color}" font-family="Segoe UI, sans-serif">${escHtml(label)}</text></svg>`;
}

function exInit() {
  if (exInited) return;
  exInited = true;
  const list = document.getElementById('file-list');
  const menu = document.getElementById('ex-context');

  // Click: select the row (clicking empty space clears selection), and open
  // it right away — a single click doing nothing but a faint highlight read
  // as "broken" to users coming from web file browsers rather than a desktop
  // Explorer, so click now opens too; double-click still works (harmlessly
  // re-opens the same target).
  list.addEventListener('click', ev => {
    if (ev.target.closest('.ex-rename-input')) return;
    const row = ev.target.closest('.ex-row');
    if (!row || row.dataset.path === undefined) {
      if (!exCreating) { exSelected = null; exRender(); }
      return;
    }
    list.focus();
    exSelected = row.dataset.path;
    exRender();
    exOpen(row.dataset.path, row.dataset.isdir === '1');
  });

  // Double-click: open (navigate into a folder, open a file in the editor)
  list.addEventListener('dblclick', ev => {
    if (ev.target.closest('.ex-rename-input')) return;
    const row = ev.target.closest('.ex-row');
    if (!row || row.dataset.path === undefined) return;
    exOpen(row.dataset.path, row.dataset.isdir === '1');
  });

  // Right-click: context menu (item menu or empty-space menu)
  list.addEventListener('contextmenu', ev => {
    ev.preventDefault();
    const row = ev.target.closest('.ex-row');
    if (row && row.dataset.path !== undefined) {
      exSelected = row.dataset.path;
      exRender();
      exShowMenu(ev.clientX, ev.clientY, [
        { act: 'open', label: '📂 Open', path: row.dataset.path },
        { act: 'rename', label: '✏️ Rename', path: row.dataset.path },
        { sep: true },
        { act: 'delete', label: '🗑️ Delete', path: row.dataset.path, danger: true },
      ]);
    } else {
      exShowMenu(ev.clientX, ev.clientY, [
        { act: 'newfile', label: '📄 New file' },
        { act: 'newdir', label: '📁 New folder' },
        { sep: true },
        { act: 'refresh', label: '⟳ Refresh' },
      ]);
    }
  });

  // Keyboard: F2 rename, Delete, Enter open, Backspace up, arrows move selection
  list.addEventListener('keydown', ev => {
    if (ev.key === 'F2' && exSelected) { ev.preventDefault(); exStartRename(exSelected); }
    else if (ev.key === 'Delete' && exSelected) { ev.preventDefault(); exDelete(exSelected); }
    else if (ev.key === 'Enter' && exSelected) {
      ev.preventDefault();
      const e = exFind(exSelected);
      if (e) exOpen(exSelected, e.isDir);
    }
    else if (ev.key === 'Backspace' && document.activeElement === list) { ev.preventDefault(); exGoUp(); }
    else if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') { ev.preventDefault(); exArrow(ev.key === 'ArrowDown' ? 1 : -1); }
  });

  // Column headers: click to sort, click again to flip direction
  document.getElementById('ex-header').addEventListener('click', ev => {
    const col = ev.target.closest('.ex-hcol');
    if (col) exSetSort(col.dataset.key);
  });

  // Breadcrumb segments: click to jump to that folder
  document.getElementById('ex-breadcrumb').addEventListener('click', ev => {
    const c = ev.target.closest('.ex-crumb');
    if (c) exNavigate(c.dataset.path || '');
  });

  menu.addEventListener('click', ev => {
    const item = ev.target.closest('.ex-context-item');
    if (!item) return;
    menu.style.display = 'none';
    const act = item.dataset.act, path = item.dataset.path;
    if (act === 'open') { const e = exFind(path); if (e) exOpen(path, e.isDir); }
    else if (act === 'rename') exStartRename(path);
    else if (act === 'delete') exDelete(path);
    else if (act === 'newfile') exNewFile();
    else if (act === 'newdir') exNewDir();
    else if (act === 'refresh') exRefresh();
  });

  document.addEventListener('click', () => { menu.style.display = 'none'; });
  document.addEventListener('keydown', ev => { if (ev.key === 'Escape') menu.style.display = 'none'; });
}

function exShowMenu(x, y, items) {
  const menu = document.getElementById('ex-context');
  menu.innerHTML = items.map(it => it.sep
    ? '<div class="ex-context-sep"></div>'
    : `<div class="ex-context-item${it.danger ? ' danger' : ''}" data-act="${it.act}" data-path="${escHtml(it.path || '')}">${escHtml(it.label)}</div>`
  ).join('');
  menu.style.display = 'block';
  const rect = menu.getBoundingClientRect();
  menu.style.left = Math.min(x, window.innerWidth - rect.width - 8) + 'px';
  menu.style.top = Math.min(y, window.innerHeight - rect.height - 8) + 'px';
}

function exSetSort(key) {
  if (exSortKey === key) exSortDir = -exSortDir;
  else { exSortKey = key; exSortDir = 1; }
  exRender();
}

function exVisibleEntries() {
  const q = (document.getElementById('ex-search').value || '').trim().toLowerCase();
  const all = exAllEntries.filter(e => !q || e.name.toLowerCase().includes(q));
  all.sort((a, b) => {
    if (a.isDir !== b.isDir) return a.isDir ? -1 : 1;   // folders always first (Explorer default)
    let r = 0;
    if (exSortKey === 'name') r = EX_COLLATOR.compare(a.name, b.name);
    else if (exSortKey === 'modified') r = (a.modified || 0) - (b.modified || 0);
    else if (exSortKey === 'size') r = (a.size || 0) - (b.size || 0);
    else r = EX_COLLATOR.compare(exTypeLabel(a), exTypeLabel(b));
    if (!r && exSortKey !== 'name') r = EX_COLLATOR.compare(a.name, b.name);
    return r * exSortDir;
  });
  return all;
}

// ── Sidebar (Thunar-style Places / Devices / Network) ───────────────────────

async function exLoadRoots() {
  try {
    const r = await fetch(`${API}/api/files/roots`);
    const data = await r.json();
    exRoots = { places: data.places || [], devices: data.devices || [], network: data.network || [] };
    exHomePath = exRoots.places[0]?.path || '';
  } catch (err) {
    // Sidebar is a convenience on top of the existing toolbar navigation —
    // leave it empty rather than blocking the file list on this call.
    console.error('Failed to load file roots:', err);
  }
  exRenderSidebar();
  exRender();
}

function exSidebarSection(title, items, icon) {
  if (!items.length) return '';
  const rows = items.map(it =>
    `<div class="ex-sidebar-item${it.path === fileCurrentPath ? ' active' : ''}" data-path="${escHtml(it.path)}" title="${escHtml(it.path)}">` +
    `<span class="ex-sidebar-icon">${icon}</span><span>${escHtml(it.label)}</span></div>`
  ).join('');
  return `<div class="ex-sidebar-section"><div class="ex-sidebar-title">${escHtml(title)}</div>${rows}</div>`;
}

function exRenderSidebar() {
  const el = document.getElementById('ex-sidebar');
  if (!el) return;
  const placeIcons = { Home: '🏠', Desktop: '🖥️', Documents: '📄', Downloads: '⬇️', Pictures: '🖼️', Videos: '🎬', Music: '🎵' };
  const placesHtml = exRoots.places.map(it =>
    `<div class="ex-sidebar-item${it.path === fileCurrentPath ? ' active' : ''}" data-path="${escHtml(it.path)}" title="${escHtml(it.path)}">` +
    `<span class="ex-sidebar-icon">${placeIcons[it.label] || '📁'}</span><span>${escHtml(it.label)}</span></div>`
  ).join('');
  el.innerHTML =
    `<div class="ex-sidebar-section"><div class="ex-sidebar-title">Places</div>${placesHtml}</div>` +
    exSidebarSection('Devices', exRoots.devices, '💾') +
    exSidebarSection('Network', exRoots.network, '🌐');
  el.querySelectorAll('.ex-sidebar-item').forEach(row => {
    row.addEventListener('click', () => exNavigate(row.dataset.path));
  });
}

// Which known root (home, or a device/network entry) a given absolute path
// falls under, for breadcrumb labeling — matches the same set exGoUp() uses
// to know where a root's boundary is, so the two stay consistent.
function exBreadcrumbFor(absPath) {
  const roots = [
    { label: '🏠 Home', path: exHomePath },
    ...exRoots.devices.map(r => ({ label: '💾 ' + r.label, path: r.path })),
    ...exRoots.network.map(r => ({ label: '🌐 ' + r.label, path: r.path })),
  ].filter(r => r.path);
  let best = null;
  for (const r of roots) {
    if (absPath === r.path || absPath.startsWith(r.path.replace(/\/$/, '') + '/')) {
      if (!best || r.path.length > best.path.length) best = r;
    }
  }
  if (!best) return [{ label: absPath || '/', path: absPath }];
  const rest = absPath.slice(best.path.length).split('/').filter(Boolean);
  const crumbs = [{ label: best.label, path: best.path }];
  let acc = best.path;
  for (const seg of rest) {
    acc = acc.replace(/\/$/, '') + '/' + seg;
    crumbs.push({ label: seg, path: acc });
  }
  return crumbs;
}

function exRender() {
  const list = document.getElementById('file-list');
  // Breadcrumb: root label (🏠 Home, or the matching sidebar device/network
  // entry) + one crumb per path segment beneath it.
  const crumbs = exBreadcrumbFor(fileCurrentPath);
  document.getElementById('ex-breadcrumb').innerHTML = crumbs.map((c, i) =>
    (i > 0 ? `<span class="ex-crumb-sep">▸</span>` : '') +
    `<span class="ex-crumb" data-path="${escHtml(c.path)}" title="${escHtml(c.path)}">${escHtml(c.label)}</span>`
  ).join('');
  // Sort indicators
  for (const k of ['name', 'modified', 'type', 'size'])
    document.getElementById('ex-sort-' + k).textContent = k === exSortKey ? (exSortDir > 0 ? '▲' : '▼') : '';
  // Nav buttons
  document.getElementById('ex-back-btn').disabled = exHistoryIdx <= 0;
  document.getElementById('ex-fwd-btn').disabled = exHistoryIdx >= exHistory.length - 1;
  document.getElementById('ex-up-btn').disabled = exWideRootPaths().has(fileCurrentPath);
  exRenderSidebar();
  // Rows
  const entries = exVisibleEntries();
  let html = '';
  if (exCreating) {
    const icon = exCreating === 'dir' ? exIconSvg({ isDir: true }) : exIconSvg({ isDir: false, name: 'x.txt' });
    const defaultName = exCreating === 'dir' ? 'New folder' : 'New file.txt';
    html += `<div class="ex-row"><div class="ex-cell ex-name">${icon}<input id="ex-creating-input" class="ex-rename-input" value="${escHtml(defaultName)}"></div><div class="ex-cell"></div><div class="ex-cell"></div><div class="ex-cell"></div></div>`;
  }
  for (const e of entries) {
    html += `<div class="ex-row${e.path === exSelected ? ' ex-selected' : ''}" data-path="${escHtml(e.path)}" data-isdir="${e.isDir ? 1 : 0}">
      <div class="ex-cell ex-name">${exIconSvg(e)}<span>${escHtml(e.name)}</span></div>
      <div class="ex-cell ex-modified">${exFormatDate(e.modified)}</div>
      <div class="ex-cell ex-type">${escHtml(exTypeLabel(e))}</div>
      <div class="ex-cell ex-size">${e.isDir ? '' : exFormatSize(e.size || 0)}</div>
    </div>`;
  }
  if (!entries.length && !exCreating) {
    const q = (document.getElementById('ex-search').value || '').trim();
    html += `<div style="padding:24px;color:var(--muted);text-align:center;font-size:12px">${q ? 'No items match your search.' : 'This folder is empty.'}</div>`;
  }
  list.innerHTML = html;
  // Status bar (Explorer style: "12 items | 1 item selected")
  document.getElementById('ex-status').textContent =
    entries.length + (entries.length === 1 ? ' item' : ' items') +
    (exSelected && entries.some(e => e.path === exSelected) ? ' | 1 item selected' : '');
  // Wire + focus the inline creation box
  if (exCreating) {
    const input = document.getElementById('ex-creating-input');
    const dot = input.value.lastIndexOf('.');
    input.focus();
    input.setSelectionRange(0, dot > 0 ? dot : input.value.length);
    input.addEventListener('keydown', ev => {
      if (ev.key === 'Enter') { ev.preventDefault(); exCommitCreate(input.value.trim()); }
      else if (ev.key === 'Escape') { ev.preventDefault(); exCreating = null; exRender(); }
      ev.stopPropagation();
    });
    input.addEventListener('blur', () => { if (exCreating) exCommitCreate(input.value.trim()); });
  }
}

async function loadFileList(path, pushHistory = true) {
  path = path || '';
  exSelected = null;
  const searchEl = document.getElementById('ex-search');
  if (searchEl) searchEl.value = '';
  let data;
  try {
    const r = await fetch(`${API}/api/files/list?path=${encodeURIComponent(path)}`);
    data = await r.json();
  } catch (err) {
    document.getElementById('file-list').innerHTML = `<div style="padding:16px;color:var(--danger);font-size:12px">Error: ${escHtml(err.message)}</div>`;
    return;
  }
  // The backend resolves '' / relative input to an absolute path (and 403s
  // outside the wide roots) — track what it actually resolved to, not the
  // raw request, so history/breadcrumbs/up-navigation stay in absolute terms.
  fileCurrentPath = data.current_path || path;
  exAllEntries = [
    ...(data.dirs || []).map(d => ({ ...d, isDir: true })),
    ...(data.files || []).map(f => ({ ...f, isDir: false })),
  ];
  if (pushHistory || exHistoryIdx === -1) {
    exHistory = exHistory.slice(0, exHistoryIdx + 1);
    exHistory.push(fileCurrentPath);
    exHistoryIdx = exHistory.length - 1;
  }
  exRender();
}

function exNavigate(path) { loadFileList(path, true); }
function exRefresh() { loadFileList(fileCurrentPath, false); }
function exBack() { if (exHistoryIdx > 0) { exHistoryIdx--; loadFileList(exHistory[exHistoryIdx], false); } }
function exForward() { if (exHistoryIdx < exHistory.length - 1) { exHistoryIdx++; loadFileList(exHistory[exHistoryIdx], false); } }

// A "wide root" (home, or a mounted device/network share) is the top of its
// branch — the backend rejects anything above it, so Up must stop there too.
function exWideRootPaths() {
  return new Set([exHomePath, ...exRoots.devices.map(d => d.path), ...exRoots.network.map(d => d.path)].filter(Boolean));
}
function exGoUp() {
  if (!fileCurrentPath || exWideRootPaths().has(fileCurrentPath)) return;
  const parts = fileCurrentPath.split('/').filter(Boolean);
  parts.pop();
  loadFileList('/' + parts.join('/'), true);
}
function exFind(path) { return exAllEntries.find(e => e.path === path); }
function exOpen(path, isDir) { if (isDir) loadFileList(path, true); else fileOpen(path); }

function exArrow(delta) {
  const rows = [...document.querySelectorAll('#file-list .ex-row[data-path]')];
  if (!rows.length) return;
  let idx = rows.findIndex(r => r.dataset.path === exSelected);
  idx = idx === -1 ? (delta > 0 ? 0 : rows.length - 1) : Math.min(rows.length - 1, Math.max(0, idx + delta));
  exSelected = rows[idx].dataset.path;
  exRender();
  const el = document.querySelector(`#file-list .ex-row[data-path="${CSS.escape(exSelected)}"]`);
  if (el) el.scrollIntoView({ block: 'nearest' });
}

function exNewFile() { exCreating = 'file'; exRender(); }
function exNewDir() { exCreating = 'dir'; exRender(); }

async function exCommitCreate(name) {
  const kind = exCreating;
  exCreating = null;
  if (!name) { exRender(); return; }
  const full = fileCurrentPath ? fileCurrentPath + '/' + name : name;
  try {
    const url = kind === 'dir' ? `${API}/api/files/mkdir` : `${API}/api/files/write`;
    const body = kind === 'dir' ? { path: full } : { path: full, content: '' };
    const r = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    if (!r.ok) throw new Error((await r.json()).detail || 'create failed');
    await loadFileList(fileCurrentPath, false);
    exSelected = full;
    exRender();
  } catch (err) {
    alert('Error: ' + err.message);
    loadFileList(fileCurrentPath, false);
  }
}

function exStartRename(path) {
  const e = exFind(path);
  if (!e) return;
  const row = document.querySelector(`#file-list .ex-row[data-path="${CSS.escape(path)}"]`);
  const span = row && row.querySelector('.ex-name span');
  if (!span) return;
  const input = document.createElement('input');
  input.className = 'ex-rename-input';
  input.value = e.name;
  span.replaceWith(input);
  const dot = e.name.lastIndexOf('.');
  input.focus();
  input.setSelectionRange(0, dot > 0 ? dot : e.name.length);
  let done = false;
  const finish = async commit => {
    if (done) return;
    done = true;
    input.replaceWith(span);
    const newName = input.value.trim();
    if (!commit || !newName || newName === e.name) return;
    try {
      const r = await fetch(`${API}/api/files/rename`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ path, new_name: newName }) });
      if (!r.ok) throw new Error((await r.json()).detail || 'rename failed');
      await loadFileList(fileCurrentPath, false);
      exSelected = path.split('/').slice(0, -1).concat(newName).join('/');
      exRender();
    } catch (err) {
      alert('Error: ' + err.message);
      exRender();
    }
  };
  input.addEventListener('keydown', ev => {
    if (ev.key === 'Enter') { ev.preventDefault(); finish(true); }
    else if (ev.key === 'Escape') { ev.preventDefault(); finish(false); }
    ev.stopPropagation();
  });
  input.addEventListener('blur', () => finish(true));
}

async function exDelete(path) {
  const e = exFind(path);
  if (!e) return;
  const what = e.isDir ? `folder "${e.name}" and everything in it` : `"${e.name}"`;
  if (!confirm(`Are you sure you want to permanently delete ${what}?`)) return;
  try {
    const r = await fetch(`${API}/api/files/delete`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ path }) });
    if (!r.ok) throw new Error((await r.json()).detail || 'delete failed');
    exSelected = null;
    loadFileList(fileCurrentPath, false);
  } catch (err) { alert('Error: ' + err.message); }
}

async function fileOpen(path) {
  try {
    const r = await fetch(`${API}/api/files/read`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path })
    });
    const data = await r.json();
    if (data.content !== undefined) {
      const shown = exHomePath && data.path.startsWith(exHomePath + '/') ? '~' + data.path.slice(exHomePath.length) : data.path;
      document.getElementById('file-editor-path').textContent = shown;
      document.getElementById('file-editor').value = data.content;
      document.getElementById('file-editor-area').style.display = 'flex';
      document.getElementById('file-editor').dataset.path = data.path;
    }
  } catch (err) {
    alert('Error reading file: ' + err.message);
  }
}

async function fileSave() {
  const editor = document.getElementById('file-editor');
  const path = editor.dataset.path;
  const content = editor.value;
  try {
    await fetch(`${API}/api/files/write`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path, content })
    });
    loadFileList(fileCurrentPath, false);
  } catch (err) {
    alert('Error saving: ' + err.message);
  }
}

function fileCloseEditor() {
  document.getElementById('file-editor-area').style.display = 'none';
}

// ── Email ──────────────────────────────────────────────────────────────────────

let emailAccounts = [];
let emailProviders = {};
let currentEmailMessages = [];
let currentEmailFolder = 'INBOX';

async function initEmailTab() {
  await loadEmailProviders();
  await loadEmailAccounts();
  loadEmailCalendarPeek();
  updateSwipeDirectionLabel();
  initEmailSwipeHandlers();
}

// ── Folders ──────────────────────────────────────────────────────────────────

async function onEmailAccountChange() {
  currentEmailFolder = 'INBOX';
  await loadEmailFolders();
}

let currentEmailFolders = [{ name: 'INBOX', unread: 0 }];

async function loadEmailFolders() {
  const accountId = document.getElementById('email-account-select').value;
  const rail = document.getElementById('email-folder-rail');
  if (!accountId) {
    rail.innerHTML = '<div style="font-size:12px;color:var(--muted);padding:8px 10px">No account selected</div>';
    return;
  }
  rail.innerHTML = '<div style="font-size:12px;color:var(--muted);padding:8px 10px">Loading folders…</div>';
  try {
    const r = await fetch(`${API}/api/email/${accountId}/folders`);
    const d = await r.json();
    currentEmailFolders = d.folders && d.folders.length ? d.folders : [{ name: 'INBOX', unread: 0 }];
    if (!currentEmailFolders.some(f => f.name === currentEmailFolder)) currentEmailFolder = 'INBOX';
    renderEmailFolderRail();
    await loadInbox();
  } catch (err) {
    rail.innerHTML = `<div style="font-size:12px;padding:8px 10px" class="stderr">${escHtml(err.message)}</div>`;
  }
}

// Common IMAP folder names get a matching icon, same idea as Outlook's
// built-in folder icons — anything else (a custom label, a Gmail category)
// just gets the generic folder glyph.
const EMAIL_FOLDER_ICONS = {
  INBOX: '📥', SENT: '📤', DRAFTS: '📝', TRASH: '🗑', DELETED: '🗑',
  JUNK: '⚠️', SPAM: '⚠️', ARCHIVE: '📦', STARRED: '⭐', IMPORTANT: '❗',
};
function emailFolderIcon(name) {
  const key = name.split('/').pop().toUpperCase();
  return EMAIL_FOLDER_ICONS[key] || '📁';
}
function emailFolderLabel(name) {
  // "[Gmail]/Sent Mail" -> "Sent Mail" — the provider prefix is redundant
  // once it's already grouped under this account in the rail.
  return name.replace(/^\[Gmail\]\//, '');
}

function renderEmailFolderRail() {
  const rail = document.getElementById('email-folder-rail');
  rail.innerHTML = currentEmailFolders.map(f => `
    <div class="email-folder-item ${f.name === currentEmailFolder ? 'active' : ''}" data-folder="${escHtml(f.name)}">
      <span>${emailFolderIcon(f.name)}</span>
      <span class="folder-name">${escHtml(emailFolderLabel(f.name))}</span>
      ${f.unread ? `<span class="folder-unread-count">${f.unread}</span>` : ''}
    </div>
  `).join('');
  updateEmptyFolderButtonVisibility();
}

// Bin/Trash/Spam/Junk are the folders every real mail client offers an
// "Empty Folder" action for — matched on the last path segment so it still
// works for Gmail's "[Gmail]/Bin"/"[Gmail]/Spam" alongside a plain "Trash".
const EMAIL_EMPTYABLE_FOLDERS = new Set(['TRASH', 'BIN', 'DELETED', 'DELETED ITEMS', 'SPAM', 'JUNK', 'JUNK EMAIL']);
function updateEmptyFolderButtonVisibility() {
  const btn = document.getElementById('email-empty-folder-btn');
  if (!btn) return;
  const key = currentEmailFolder.split('/').pop().toUpperCase();
  btn.style.display = EMAIL_EMPTYABLE_FOLDERS.has(key) ? '' : 'none';
}

async function emptyCurrentEmailFolder() {
  const accountId = document.getElementById('email-account-select').value;
  if (!accountId) return;
  const label = emailFolderLabel(currentEmailFolder);
  if (!confirm(`Permanently delete every message in "${label}"? This can't be undone.`)) return;
  const btn = document.getElementById('email-empty-folder-btn');
  btn.disabled = true;
  try {
    const r = await fetch(`${API}/api/email/${accountId}/folders/empty?folder=${encodeURIComponent(currentEmailFolder)}`, { method: 'POST' });
    if (!r.ok) { const e = await r.json(); throw new Error(e.detail || 'Failed'); }
    document.getElementById('email-message-detail').innerHTML = '<div class="runner-placeholder">Select a message to read it.</div>';
    await loadEmailFolders();
  } catch (err) {
    alert('Could not empty folder: ' + err.message);
  } finally {
    btn.disabled = false;
  }
}

document.addEventListener('DOMContentLoaded', () => {
  document.getElementById('email-folder-rail').addEventListener('click', e => {
    const item = e.target.closest('.email-folder-item');
    if (item) selectEmailFolder(item.dataset.folder);
  });
});

function selectEmailFolder(folder) {
  if (folder === currentEmailFolder) return;
  currentEmailFolder = folder;
  renderEmailFolderRail();
  document.getElementById('email-message-detail').innerHTML = '<div class="runner-placeholder">Select a message to read it.</div>';
  loadInbox();
}

// ── Pinning ──────────────────────────────────────────────────────────────────
// Pins are purely client-side (localStorage), not synced to the server —
// loadInbox() re-fetches from IMAP on every refresh, so anything not
// persisted separately would reset on every refresh. Keyed by
// account+folder+uid since a UID is only unique within one folder of one account.
function _emailPinKey(accountId, folder, uid) {
  return `${accountId}::${folder}::${uid}`;
}
function _loadPinnedEmailKeys() {
  try { return new Set(JSON.parse(localStorage.getItem('pinnedEmails') || '[]')); }
  catch { return new Set(); }
}
function _savePinnedEmailKeys(set) {
  localStorage.setItem('pinnedEmails', JSON.stringify([...set]));
}
function toggleEmailPin(i) {
  const m = currentEmailMessages[i];
  if (!m) return;
  const accountId = document.getElementById('email-account-select').value;
  const key = _emailPinKey(accountId, currentEmailFolder, m.uid);
  const pinned = _loadPinnedEmailKeys();
  if (pinned.has(key)) pinned.delete(key); else pinned.add(key);
  _savePinnedEmailKeys(pinned);
  renderEmailMessageList();
}

// ── Swipe to delete/archive ──────────────────────────────────────────────────

let emailSwipeReversed = localStorage.getItem('emailSwipeReversed') === '1';
const EMAIL_SWIPE_THRESHOLD = 90; // px of horizontal drag before it counts as a real swipe, not a wobble

function toggleEmailSwipeDirection() {
  emailSwipeReversed = !emailSwipeReversed;
  localStorage.setItem('emailSwipeReversed', emailSwipeReversed ? '1' : '0');
  updateSwipeDirectionLabel();
}

function updateSwipeDirectionLabel() {
  const el = document.getElementById('email-swipe-label');
  if (!el) return;
  el.textContent = emailSwipeReversed ? '← Archive · Delete →' : '← Delete · Archive →';
}

// dx < 0 is a left-swipe (row drags left), dx > 0 is a right-swipe.
// Default: left = delete, right = archive — reversible via the ⇄ toggle.
function emailSwipeAction(dx) {
  const leftSwipe = dx < 0;
  if (leftSwipe) return emailSwipeReversed ? 'archive' : 'delete';
  return emailSwipeReversed ? 'delete' : 'archive';
}

let _emailSwipe = null; // { row, idx, startX, currentX }

// Pointer Events (not separate touch/mouse handlers) so the same code
// drives this on a touchscreen and as a mouse drag on desktop — this app's
// primary surface. Delegated on the list container since rows are
// recreated on every render; a per-row listener would need rebinding
// every time renderEmailMessageList() runs.
function initEmailSwipeHandlers() {
  const list = document.getElementById('email-message-list');
  if (!list || list.dataset.swipeInit) return;
  list.dataset.swipeInit = '1';

  list.addEventListener('pointerdown', e => {
    if (e.target.closest('.email-row-pin')) return; // pin button has its own click handling
    const row = e.target.closest('.email-row');
    if (!row) return;
    const idx = parseInt(row.id.replace('email-row-', ''), 10);
    _emailSwipe = { row, idx, startX: e.clientX, currentX: e.clientX };
    row.setPointerCapture(e.pointerId);
    row.classList.add('dragging');
  });

  list.addEventListener('pointermove', e => {
    if (!_emailSwipe) return;
    _emailSwipe.currentX = e.clientX;
    const dx = Math.max(-160, Math.min(160, _emailSwipe.currentX - _emailSwipe.startX));
    _emailSwipe.row.style.transform = `translateX(${dx}px)`;
    renderEmailSwipeBg(_emailSwipe.row, dx);
  });

  const endSwipe = () => {
    if (!_emailSwipe) return;
    const { row, idx } = _emailSwipe;
    const dx = _emailSwipe.currentX - _emailSwipe.startX;
    row.classList.remove('dragging');
    if (Math.abs(dx) >= EMAIL_SWIPE_THRESHOLD) {
      const action = emailSwipeAction(dx);
      row.style.transform = `translateX(${dx < 0 ? '-100%' : '100%'})`;
      row.style.opacity = '0';
      setTimeout(() => runEmailSwipeAction(idx, action), 160);
    } else {
      row.style.transform = 'translateX(0)';
      const bg = row.querySelector('.email-row-swipe-bg');
      if (bg) bg.style.opacity = '0';
    }
    _emailSwipe = null;
  };
  list.addEventListener('pointerup', endSwipe);
  list.addEventListener('pointercancel', endSwipe);
}

function renderEmailSwipeBg(row, dx) {
  let bg = row.querySelector('.email-row-swipe-bg');
  if (!bg) {
    bg = document.createElement('div');
    bg.className = 'email-row-swipe-bg';
    row.insertBefore(bg, row.firstChild);
  }
  if (dx === 0) { bg.style.opacity = '0'; return; }
  const action = emailSwipeAction(dx);
  bg.style.opacity = String(Math.min(1, Math.abs(dx) / EMAIL_SWIPE_THRESHOLD));
  bg.style.background = action === 'delete' ? 'var(--danger)' : 'var(--accent2)';
  bg.style.justifyContent = dx < 0 ? 'flex-end' : 'flex-start';
  bg.textContent = action === 'delete' ? '🗑 Delete' : '📦 Archive';
}

async function runEmailSwipeAction(idx, action) {
  const m = currentEmailMessages[idx];
  if (!m) { renderEmailMessageList(); return; }
  const accountId = document.getElementById('email-account-select').value;
  const folderQS = `folder=${encodeURIComponent(currentEmailFolder)}`;
  try {
    const r = action === 'delete'
      ? await fetch(`${API}/api/email/${accountId}/messages/${encodeURIComponent(m.uid)}?${folderQS}`, { method: 'DELETE' })
      : await fetch(`${API}/api/email/${accountId}/messages/${encodeURIComponent(m.uid)}/archive?${folderQS}`, { method: 'POST' });
    if (!r.ok) { const e = await r.json(); throw new Error(e.detail || 'Failed'); }
    // Optimistic local removal so the list doesn't flash back before the
    // folder/inbox refresh below completes.
    currentEmailMessages = currentEmailMessages.filter(x => x !== m);
    renderEmailMessageList();
    loadEmailFolders(); // re-fetches this folder's messages + all folders' unread counts
  } catch (err) {
    alert(`Could not ${action}: ${err.message}`);
    renderEmailMessageList();
  }
}

// Outlook-style "Calendar & Meetings" peek — shows your own approved events
// (the ones already pushed to CalDAV/the ICS feed via the Calendar tab), not
// a live read of an external calendar this app doesn't have two-way sync
// with. Account-independent (your own local event queue, not per-mailbox),
// so it loads once when the Email tab opens rather than per account/folder.
async function loadEmailCalendarPeek() {
  const peek = document.getElementById('email-calendar-peek');
  if (!peek) return;
  const monthLabel = new Date().toLocaleDateString(undefined, { month: 'long', year: 'numeric' });
  try {
    const r = await fetch(`${API}/api/calendar/events?status=approved`);
    const d = await r.json();
    const now = new Date();
    const todayStr = now.toISOString().slice(0, 10);
    const tomorrow = new Date(now);
    tomorrow.setDate(tomorrow.getDate() + 1);
    const tomorrowStr = tomorrow.toISOString().slice(0, 10);

    const upcoming = (d.events || [])
      .filter(e => e.start && e.start.slice(0, 10) >= todayStr)
      .sort((a, b) => a.start.localeCompare(b.start))
      .slice(0, 12);

    if (!upcoming.length) {
      peek.innerHTML = `
        <div class="peek-month">${escHtml(monthLabel)}</div>
        <div class="peek-empty">No upcoming events</div>
        <span class="peek-viewall" onclick="switchTab('email'); scrollToEmailCalendar()">Calendar ↓</span>
      `;
      return;
    }

    const groups = { today: [], tomorrow: [], later: [] };
    for (const e of upcoming) {
      const dateStr = e.start.slice(0, 10);
      if (dateStr === todayStr) groups.today.push(e);
      else if (dateStr === tomorrowStr) groups.tomorrow.push(e);
      else groups.later.push(e);
    }
    const renderEvent = e => {
      const time = e.all_day ? 'All day' : (e.start.slice(11, 16) || '');
      const titleAttr = e.location ? `${e.title} — ${e.location}` : (e.title || '');
      return `
        <div class="peek-event" title="${escHtml(titleAttr)}">
          <span class="peek-event-time">${escHtml(time)}</span>
          <span class="peek-event-title">${escHtml(e.title || '(untitled)')}</span>
        </div>`;
    };
    const renderGroup = (label, events) => events.length
      ? `<div class="peek-group-label">${label}</div>${events.map(renderEvent).join('')}`
      : '';

    peek.innerHTML = `
      <div class="peek-month">${escHtml(monthLabel)}</div>
      ${renderGroup('Today', groups.today)}
      ${renderGroup('Tomorrow', groups.tomorrow)}
      ${renderGroup('Upcoming', groups.later)}
      <span class="peek-viewall" onclick="switchTab('email'); scrollToEmailCalendar()">Calendar ↓</span>
    `;
  } catch (err) {
    peek.innerHTML = `<div class="peek-month">${escHtml(monthLabel)}</div><div class="peek-empty">Couldn't load calendar</div>`;
  }
}

// ── Compose ──────────────────────────────────────────────────────────────────

function openComposeModal() {
  if (document.getElementById('compose-overlay')) return;
  const accountId = document.getElementById('email-account-select').value;
  if (!accountId) { alert('Add and select an email account first.'); return; }

  const overlay = document.createElement('div');
  overlay.id = 'compose-overlay';
  overlay.className = 'compose-overlay';
  overlay.innerHTML = `
    <div class="compose-box">
      <div class="compose-header">
        <span>✉ New Email</span>
        <button class="icon-btn" onclick="closeComposeModal()" aria-label="Close">✕</button>
      </div>
      <div class="compose-body">
        <input type="text" id="compose-to" placeholder="To">
        <input type="text" id="compose-subject" placeholder="Subject">
        <div class="compose-ai-row">
          <span style="font-size:13px;white-space:nowrap">✨ Copper AI:</span>
          <input type="text" id="compose-ai-instructions" placeholder="What should this email say?" onkeydown="if(event.key==='Enter'){event.preventDefault();composeWithAI();}">
          <button class="btn-copper btn-sm" id="compose-ai-btn" onclick="composeWithAI()">Draft it</button>
        </div>
        <textarea id="compose-body" placeholder="Write your email, or let Copper AI draft it above..."></textarea>
        <div id="compose-status" style="font-size:12px;color:var(--muted)"></div>
      </div>
      <div class="compose-footer">
        <button class="btn btn-secondary" onclick="closeComposeModal()">Cancel</button>
        <button class="btn btn-primary" onclick="sendComposedEmail()">Send</button>
      </div>
    </div>
  `;
  document.body.appendChild(overlay);
  overlay.addEventListener('click', e => { if (e.target === overlay) closeComposeModal(); });
  document.addEventListener('keydown', function onEsc(e) {
    if (e.key === 'Escape') { closeComposeModal(); document.removeEventListener('keydown', onEsc); }
  });
  setTimeout(() => document.getElementById('compose-to').focus(), 0);
}

function closeComposeModal() {
  document.getElementById('compose-overlay')?.remove();
}

async function composeWithAI() {
  const model = document.getElementById('model-select').value;
  if (!model) { alert('Select a model first (top-left)'); return; }
  const instructions = document.getElementById('compose-ai-instructions').value.trim();
  if (!instructions) { alert('Tell Copper AI what the email should say first.'); return; }
  const to = document.getElementById('compose-to').value.trim();
  const btn = document.getElementById('compose-ai-btn');
  const status = document.getElementById('compose-status');
  btn.disabled = true; btn.textContent = 'Drafting…';
  status.textContent = '';
  try {
    const r = await fetch(`${API}/api/email/compose`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, to, instructions })
    });
    if (!r.ok) { const e = await r.json(); throw new Error(e.detail || 'Failed'); }
    const d = await r.json();
    if (d.subject && !document.getElementById('compose-subject').value) {
      document.getElementById('compose-subject').value = d.subject;
    }
    document.getElementById('compose-body').value = d.body || '';
  } catch (err) {
    status.textContent = 'Error: ' + err.message;
  } finally {
    btn.disabled = false; btn.textContent = 'Draft it';
  }
}

async function sendComposedEmail() {
  const accountId = document.getElementById('email-account-select').value;
  const to = document.getElementById('compose-to').value.trim();
  const subject = document.getElementById('compose-subject').value.trim();
  const body = document.getElementById('compose-body').value;
  if (!to) { alert('Enter a recipient.'); return; }
  if (!body.trim()) { alert('Write something first (or let Copper AI draft it).'); return; }
  const status = document.getElementById('compose-status');
  status.textContent = 'Sending…';
  try {
    const r = await fetch(`${API}/api/email/send`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ account_id: accountId, to, subject, body })
    });
    if (!r.ok) { const e = await r.json(); throw new Error(e.detail || 'Failed'); }
    closeComposeModal();
  } catch (err) {
    status.textContent = 'Error: ' + err.message;
  }
}

function toggleEmailSetup() {
  const box = document.getElementById('email-setup');
  box.style.display = box.style.display === 'flex' ? 'none' : 'flex';
}

function toggleContacts() {
  const box = document.getElementById('contacts-panel');
  const opening = box.style.display !== 'flex';
  box.style.display = opening ? 'flex' : 'none';
  if (opening) loadContacts();
}

async function loadContacts() {
  const list = document.getElementById('contacts-list');
  try {
    const r = await fetch(`${API}/api/contacts`);
    const d = await r.json();
    const contacts = d.contacts || [];
    if (!contacts.length) {
      list.innerHTML = '<div style="font-size:12px;color:var(--muted)">No contacts yet — they\'re also picked up automatically when you refresh your inbox.</div>';
      return;
    }
    list.innerHTML = contacts.map(c => `
      <div style="display:flex;align-items:center;gap:8px;font-size:12px;padding:4px 6px;background:rgba(255,255,255,.03);border-radius:4px">
        <span style="flex:1">${escHtml(c.name)} — ${escHtml(c.email)}</span>
        <button class="btn btn-secondary btn-sm" onclick="deleteContact('${c.id}')">Remove</button>
      </div>
    `).join('');
  } catch (err) {
    list.innerHTML = `<span class="stderr">Error: ${escHtml(err.message)}</span>`;
  }
}

async function addContact() {
  const name = document.getElementById('contact-name').value.trim();
  const email = document.getElementById('contact-email').value.trim();
  if (!email) { alert('Enter an email address.'); return; }
  try {
    const r = await fetch(`${API}/api/contacts`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: name || email, email, notes: '' })
    });
    if (!r.ok) { const e = await r.json(); throw new Error(e.detail || 'Failed'); }
    document.getElementById('contact-name').value = '';
    document.getElementById('contact-email').value = '';
    await loadContacts();
  } catch (err) {
    alert('Error: ' + err.message);
  }
}

async function deleteContact(id) {
  await fetch(`${API}/api/contacts/${id}`, { method: 'DELETE' });
  await loadContacts();
}

async function loadEmailProviders() {
  try {
    const r = await fetch(`${API}/api/email/providers`);
    const d = await r.json();
    emailProviders = d.providers || {};
    const sel = document.getElementById('email-provider-select');
    sel.innerHTML = Object.entries(emailProviders).map(([k, p]) => `<option value="${k}">${escHtml(p.label)}</option>`).join('');
    onEmailProviderChange();
  } catch {}
}

function onEmailProviderChange() {
  const key = document.getElementById('email-provider-select').value;
  const p = emailProviders[key];
  document.getElementById('email-custom-hosts').style.display = key === 'custom' ? 'flex' : 'none';
  document.getElementById('email-provider-note').innerHTML = escHtml(p?.note || '') +
    (p?.key_url ? ` <a href="${escHtml(p.key_url)}" target="_blank" rel="noopener" style="color:var(--accent2)">Get one here</a>` : '');
}

let lastAutoDetectedEmail = '';

// Fires when the email address field loses focus — same idea as Thunderbird's
// account setup, which auto-detects IMAP/SMTP settings from just the address
// instead of making you look up and type your provider's host/port. Known
// domains (gmail.com, outlook.com, etc.) resolve instantly against the
// existing provider list; anything else queries Mozilla's autoconfig/ISPDB
// protocol, which covers most other providers too. Falls back to manual
// "Custom" entry — silently, since not finding one isn't an error, just means
// the user fills in host/port themselves like before.
async function autoDetectEmailSettings() {
  const email = document.getElementById('email-address').value.trim();
  if (!email.includes('@') || email === lastAutoDetectedEmail) return;
  lastAutoDetectedEmail = email;
  const status = document.getElementById('email-setup-status');
  status.textContent = 'Detecting mail settings…';
  try {
    const r = await fetch(`${API}/api/email/autoconfig?email=${encodeURIComponent(email)}`);
    if (!r.ok) { status.textContent = ''; return; }
    const d = await r.json();
    const select = document.getElementById('email-provider-select');
    if (d.provider && emailProviders[d.provider]) {
      select.value = d.provider;
      onEmailProviderChange();
    }
    if (d.provider === 'custom' || !emailProviders[d.provider]) {
      select.value = 'custom';
      onEmailProviderChange();
      document.getElementById('email-imap-host').value = d.imap_host || '';
      document.getElementById('email-smtp-host').value = d.smtp_host || '';
    }
    status.textContent = `✓ Detected mail settings for ${email.split('@')[1]}`;
    setTimeout(() => { if (status.textContent.startsWith('✓ Detected')) status.textContent = ''; }, 3000);
  } catch {
    status.textContent = '';
  }
}

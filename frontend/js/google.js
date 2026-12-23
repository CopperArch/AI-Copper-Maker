// ── Google Sign-In (OAuth) ───────────────────────────────────────────────────

function toggleGoogleOAuthSetup(show) {
  const box = document.getElementById('google-oauth-setup');
  box.style.display = show ?? box.style.display === 'none' ? 'flex' : 'none';
}

// The file Google offers right after a client is made
async function readGoogleClientFile(input) {
  const status = document.getElementById('google-oauth-setup-status');
  try {
    const file = JSON.parse(await input.files[0].text());
    const client = file.installed || file.web;
    if (!client?.client_id || !client.client_secret) throw new Error();
    document.getElementById('google-client-id').value = client.client_id;
    document.getElementById('google-client-secret').value = client.client_secret;
  } catch {
    status.textContent = 'That is not the file from Google. It is called client_secret_….json.';
    return;
  } finally {
    input.value = '';
  }
  await saveGoogleOAuthConfig();
}

async function saveGoogleOAuthConfig() {
  const client_id = document.getElementById('google-client-id').value.trim();
  const client_secret = document.getElementById('google-client-secret').value.trim();
  const status = document.getElementById('google-oauth-setup-status');
  if (!client_id || !client_secret) { status.textContent = 'Enter both the Client ID and Secret.'; return; }
  try {
    const r = await fetch(`${API}/api/oauth/google/config`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ client_id, client_secret })
    });
    if (!r.ok) throw new Error('Save failed');
    document.getElementById('google-client-id').value = '';
    document.getElementById('google-client-secret').value = '';
    status.textContent = '✓ Saved. Now press "Sign in with Google".';
  } catch (err) {
    status.textContent = 'Error: ' + err.message;
  }
}

async function startGoogleSignIn() {
  // Checked here first, not just left to the backend to reject — a plain GET
  // navigation to an endpoint that 400s lands you on a bare JSON error page
  // with no link back into the app at all, unlike every other error path in
  // this app which surfaces inline. Real success still redirects Google's
  // consent screen back to `/`, same as before.
  try {
    const r = await fetch(`${API}/api/oauth/google/config`);
    const { configured } = await r.json();
    if (!configured) {
      switchTab('email');
      openEmailSetup();
      toggleGoogleOAuthSetup(true);
      document.getElementById('google-oauth-setup').scrollIntoView({ block: 'nearest' });
      return;
    }
  } catch {
    alert('Could not reach the backend to check Google sign-in status.');
    return;
  }
  const popup = window.open(`${API}/api/oauth/google/login`, 'google-oauth', 'width=520,height=680');
  if (!popup) {
    alert('Your browser blocked the sign-in pop-up — allow pop-ups for this site and try again.');
  }
}

// Runs on every page load — Google redirects back to `/` (not straight to a
// JSON endpoint) after consent, with the result in the query string, since
// that's the only page this app serves. Cleans the query string off afterward
// so a refresh doesn't re-trigger the same prompt.
// Runs on every page load. Normally this fires inside the popup window (see
// startGoogleSignIn) once Google redirects it back to `/` — in that case we
// hand the result off to the main window via postMessage and close ourselves,
// so the user's actual AI Copper Maker tab/window is never navigated away from at
// all. If there's no opener (popup was blocked and Google redirected the main
// window directly instead), fall back to handling it right here.
async function handleGoogleOAuthRedirect() {
  const params = new URLSearchParams(location.search);
  const pendingId = params.get('google_oauth_pending');
  const error = params.get('google_oauth_error');
  if (!pendingId && !error) return;
  history.replaceState({}, '', location.pathname);

  if (window.opener && !window.opener.closed) {
    window.opener.postMessage({ type: 'google-oauth-result', pendingId, error }, location.origin);
    window.close();
    return;
  }
  await processGoogleOAuthResult(pendingId, error);
}

window.addEventListener('message', (e) => {
  if (e.origin !== location.origin || e.data?.type !== 'google-oauth-result') return;
  processGoogleOAuthResult(e.data.pendingId, e.data.error);
});

async function processGoogleOAuthResult(pendingId, error) {
  if (error) {
    alert(error === 'not_configured'
      ? 'Google sign-in isn\'t set up yet — open "⚙ Google setup" above and follow the one-time steps first.'
      : error === 'access_denied' ? 'You did not allow the app to use your Google account, so nothing was added.'
      : 'Google sign-in failed. ' + error);
    return;
  }
  try {
    const r = await fetch(`${API}/api/oauth/google/pending/${pendingId}`);
    if (!r.ok) throw new Error((await r.json()).detail || 'Sign-in expired');
    const d = await r.json();
    showGoogleImportConfirm(pendingId, d);
  } catch (err) {
    alert('Google sign-in: ' + err.message);
  }
}

function showGoogleImportConfirm(pendingId, info) {
  const overlay = document.createElement('div');
  overlay.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.55);display:flex;align-items:center;justify-content:center;z-index:9999';
  const calendarOptions = (info.calendars || []).map(c =>
    `<option value="${escHtml(c.id)}">${escHtml(c.summary)}</option>`).join('');
  overlay.innerHTML = `
    <div style="background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:20px;max-width:440px;width:90%;box-shadow:0 8px 30px rgba(0,0,0,.4)">
      <div style="font-weight:600;margin-bottom:8px;font-size:15px">🔵 Signed in as ${escHtml(info.email)}</div>
      <div style="font-size:12px;opacity:.8;margin-bottom:12px">Nothing's been added yet — choose what to import:</div>
      <label style="display:flex;align-items:center;gap:8px;font-size:13px;margin-bottom:8px">
        <input type="checkbox" id="google-import-email" ${info.mail ? 'checked' : 'disabled'}> Import this Gmail account (read + send)
      </label>
      <label style="display:flex;align-items:center;gap:8px;font-size:13px;margin-bottom:8px">
        <input type="checkbox" id="google-import-calendar" ${calendarOptions ? 'checked' : 'disabled'}>
        Import a Google Calendar (real read/write, not just the ICS feed)
      </label>
      ${calendarOptions ? `<select id="google-calendar-select" style="width:100%;margin-bottom:12px">${calendarOptions}</select>` : '<div style="font-size:11px;color:var(--muted);margin-bottom:12px">No calendars found on this account.</div>'}
      <div style="display:flex;gap:8px;justify-content:flex-end">
        <button id="google-import-cancel" class="btn" style="padding:6px 14px">Cancel</button>
        <button id="google-import-confirm" class="btn primary" style="padding:6px 14px">Import</button>
      </div>
    </div>`;
  document.body.appendChild(overlay);

  overlay.querySelector('#google-import-cancel').onclick = async () => {
    await fetch(`${API}/api/oauth/google/cancel/${pendingId}`, { method: 'POST' });
    overlay.remove();
  };
  overlay.querySelector('#google-import-confirm').onclick = async () => {
    const import_email = overlay.querySelector('#google-import-email').checked;
    const import_calendar = calendarOptions ? overlay.querySelector('#google-import-calendar').checked : false;
    const calendar_id = calendarOptions ? overlay.querySelector('#google-calendar-select').value : 'primary';
    try {
      const r = await fetch(`${API}/api/oauth/google/confirm`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ pending_id: pendingId, import_email, import_calendar, calendar_id })
      });
      if (!r.ok) throw new Error((await r.json()).detail || 'Import failed');
      overlay.remove();
      await loadEmailAccounts();
      await loadCalendarAccounts();
    } catch (err) {
      alert('Import failed: ' + err.message);
    }
  };
}

async function loadEmailAccounts() {
  try {
    const r = await fetch(`${API}/api/email/accounts`);
    const d = await r.json();
    emailAccounts = d.accounts || [];
    document.getElementById('email-accounts-list').innerHTML = emailAccounts.map((a, i) => `
      <div style="display:flex;align-items:center;gap:8px;font-size:12px;padding:4px 6px;background:rgba(255,255,255,.03);border-radius:4px">
        <span style="display:flex;flex-direction:column;gap:1px">
          <button class="btn btn-secondary btn-sm" style="padding:0 6px;line-height:1.4" title="Move up — loads first when higher in the list" ${i === 0 ? 'disabled' : ''} onclick="moveEmailAccount('${a.id}', -1)">▲</button>
          <button class="btn btn-secondary btn-sm" style="padding:0 6px;line-height:1.4" title="Move down" ${i === emailAccounts.length - 1 ? 'disabled' : ''} onclick="moveEmailAccount('${a.id}', 1)">▼</button>
        </span>
        <span style="flex:1">${i === 0 ? '<strong title="Loads first">★</strong> ' : ''}${escHtml(a.label)} — ${escHtml(a.email)}</span>
        ${a.provider === 'mailspring' ? '<span style="color:var(--muted)">in Mailspring</span>' : `<button class="btn btn-secondary btn-sm" onclick="deleteEmailAccount('${a.id}')">Remove</button>`}
      </div>
    `).join('') || '<div style="font-size:12px;color:var(--muted)">No accounts yet.</div>';

    const sel = document.getElementById('email-account-select');
    const prev = sel.value;
    sel.innerHTML = emailAccounts.length
      ? emailAccounts.map(a => `<option value="${a.id}">${escHtml(a.label)}</option>`).join('')
      : '<option value="">No accounts</option>';
    if (prev && emailAccounts.some(a => a.id === prev)) sel.value = prev;
  } catch {}
}

async function addEmailAccount() {
  const key = document.getElementById('email-provider-select').value;
  const p = emailProviders[key] || {};
  const label = document.getElementById('email-label').value.trim() || document.getElementById('email-address').value.trim();
  const email = document.getElementById('email-address').value.trim();
  // Trimmed — a stray leading/trailing space or newline from copy-pasting an
  // app password (very easy to pick up from a browser's password display) is
  // invisible in the field but makes IMAP reject otherwise-correct credentials.
  const app_password = document.getElementById('email-app-password').value.trim();
  const status = document.getElementById('email-setup-status');
  if (!label || !email || !app_password) { status.textContent = 'Fill in the email address and app password.'; return; }

  const imap_host = key === 'custom' ? document.getElementById('email-imap-host').value.trim() : p.imap_host;
  const smtp_host = key === 'custom' ? document.getElementById('email-smtp-host').value.trim() : p.smtp_host;
  if (!imap_host || !smtp_host) { status.textContent = 'Enter IMAP and SMTP host.'; return; }

  status.textContent = 'Adding...';
  try {
    const r = await fetch(`${API}/api/email/accounts`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        label, provider: key, email,
        imap_host, imap_port: p.imap_port || 993,
        smtp_host, smtp_port: p.smtp_port || 587,
        smtp_ssl: p.smtp_ssl || false,
        app_password
      })
    });
    if (!r.ok) { const e = await r.json(); throw new Error(e.detail || 'Failed'); }
    document.getElementById('email-label').value = '';
    document.getElementById('email-address').value = '';
    document.getElementById('email-app-password').value = '';
    status.textContent = '✓ Added';
    await loadEmailAccounts();
    setTimeout(() => status.textContent = '', 2000);
  } catch (err) {
    status.textContent = 'Error: ' + err.message;
  }
}

async function deleteEmailAccount(id) {
  if (!confirm('Remove this email account?')) return;
  await fetch(`${API}/api/email/accounts/${id}`, { method: 'DELETE' });
  await loadEmailAccounts();
}

async function moveEmailAccount(id, delta) {
  const order = emailAccounts.map(a => a.id);
  const i = order.indexOf(id);
  const j = i + delta;
  if (i < 0 || j < 0 || j >= order.length) return;
  [order[i], order[j]] = [order[j], order[i]];
  await fetch(`${API}/api/email/accounts/reorder`, {
    method: 'PUT', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ order })
  });
  await loadEmailAccounts();
}

// "Real Name <addr@example.com>" -> {name, addr} — falls back to using the
// raw header as the name when it isn't in that form (some senders just send
// a bare address with no display name).
function parseEmailFrom(from) {
  const m = (from || '').match(/^\s*"?([^"<]*?)"?\s*<([^>]+)>\s*$/);
  if (m && m[1].trim()) return { name: m[1].trim(), addr: m[2] };
  if (m) return { name: m[2], addr: m[2] };
  return { name: from || '(unknown sender)', addr: from || '' };
}

// Gmail/Outlook-style relative date: just the time if today, "Mon D" within
// the current year, otherwise "Mon D, YYYY" — instead of dumping the raw
// RFC 822 header ("Tue, 14 Jul 2026 07:00:32 +0000 (UTC)") straight to screen.
function formatEmailDate(raw, withTime) {
  const d = new Date(raw);
  if (isNaN(d)) return raw || '';
  const now = new Date();
  if (withTime) {
    const datePart = d.toDateString() === now.toDateString()
      ? 'Today' : d.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: d.getFullYear() === now.getFullYear() ? undefined : 'numeric' });
    return `${datePart} at ${d.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' })}`;
  }
  if (d.toDateString() === now.toDateString()) {
    return d.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
  }
  return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: d.getFullYear() === now.getFullYear() ? undefined : 'numeric' });
}

async function loadInbox() {
  const accountId = document.getElementById('email-account-select').value;
  const list = document.getElementById('email-message-list');
  if (!accountId) { list.innerHTML = '<div class="runner-placeholder">Add an account first.</div>'; return; }
  list.innerHTML = '<div style="padding:12px;color:var(--muted)"><div class="thinking"><span></span><span></span><span></span></div> Loading inbox...</div>';
  try {
    const r = await fetch(`${API}/api/email/${accountId}/messages?limit=25&folder=${encodeURIComponent(currentEmailFolder)}`);
    if (!r.ok) { const e = await r.json(); throw new Error(e.detail || 'Failed'); }
    const d = await r.json();
    currentEmailMessages = d.messages || [];
    renderEmailMessageList();
  } catch (err) {
    list.innerHTML = `<span class="stderr">Error: ${escHtml(err.message)}</span>`;
  }
}

// Split from loadInbox() so pin/unpin can re-render (re-sort included)
// without an extra IMAP fetch.
function renderEmailMessageList() {
  const list = document.getElementById('email-message-list');
  if (!currentEmailMessages.length) {
    list.innerHTML = '<div class="runner-placeholder">No messages found.</div>';
    return;
  }
  const accountId = document.getElementById('email-account-select').value;
  const pinnedKeys = _loadPinnedEmailKeys();
  // Pinned-to-top, stable otherwise (Array.sort is stable in every current
  // JS engine) — preserves the server's own newest-first order within each
  // of the two groups.
  const withPinFlag = currentEmailMessages.map(m => ({
    m, pinned: pinnedKeys.has(_emailPinKey(accountId, currentEmailFolder, m.uid)),
  }));
  withPinFlag.sort((a, b) => (b.pinned ? 1 : 0) - (a.pinned ? 1 : 0));

  list.innerHTML = withPinFlag.map(({ m, pinned }) => {
    const i = currentEmailMessages.indexOf(m);
    const sender = parseEmailFrom(m.from);
    const stateClass = pinned ? 'pinned' : (m.unread ? 'unread' : 'read');
    return `
      <div class="email-row ${stateClass}" id="email-row-${i}" onclick="openEmailMessage(${i})">
        <button class="email-row-pin" onclick="event.stopPropagation(); toggleEmailPin(${i})" title="${pinned ? 'Unpin' : 'Pin to top'}">📌</button>
        <div class="email-row-top">
          <span class="email-row-sender">${escHtml(sender.name)}</span>
          <span class="email-row-date">${escHtml(formatEmailDate(m.date))}</span>
        </div>
        <span class="email-row-subject">${escHtml(m.subject || '(no subject)')}</span>
        <span class="email-row-preview">${escHtml(m.preview)}</span>
      </div>`;
  }).join('');
}

function openEmailMessage(i) {
  const m = currentEmailMessages[i];
  if (!m) return;
  document.querySelectorAll('.email-row.active').forEach(el => el.classList.remove('active'));
  const row = document.getElementById(`email-row-${i}`);
  row?.classList.add('active');

  // Mark read both locally (immediate UI feedback) and on the server (a
  // real IMAP \Seen flag, not just local state) — matches what opening a
  // message in any real mail client actually does. Fire-and-forget: a
  // failed mark-read shouldn't block reading the message you already opened.
  if (m.unread) {
    m.unread = false;
    // Swap the color state, but leave a pinned row's amber alone — pinned
    // overrides read/unread tinting regardless of read state (see CSS).
    if (row && !row.classList.contains('pinned')) {
      row.classList.remove('unread');
      row.classList.add('read');
    }
    const accountId = document.getElementById('email-account-select').value;
    fetch(`${API}/api/email/${accountId}/messages/${encodeURIComponent(m.uid)}/read?folder=${encodeURIComponent(currentEmailFolder)}`, { method: 'POST' }).catch(() => {});
  }

  const sender = parseEmailFrom(m.from);
  const initial = (sender.name || '?').trim().charAt(0).toUpperCase();
  const detail = document.getElementById('email-message-detail');
  detail.innerHTML = `
    <div class="email-detail-header">
      <div class="email-detail-subject">${escHtml(m.subject || '(no subject)')}</div>
      <div class="email-detail-from-row">
        <div class="email-avatar">${escHtml(initial)}</div>
        <div>
          <div class="email-from-name">${escHtml(sender.name)}</div>
          <div class="email-from-addr">${escHtml(sender.addr)}</div>
        </div>
        <div class="email-detail-date">${escHtml(formatEmailDate(m.date, true))}</div>
      </div>
    </div>
    <div class="email-detail-body">${escHtml(m.body)}</div>
    <div class="email-detail-actions">
      <button class="btn-copper btn-sm" onclick="draftEmailReplies(${i})">✨ Copper AI Reply</button>
      <button class="btn btn-secondary btn-sm" onclick="scanEmailForEvents(${i})">📅 Scan for Events</button>
      <button class="btn btn-secondary btn-sm" onclick="saveEmailMessage(${i})">💾 Save</button>
      <button class="btn btn-secondary btn-sm" onclick="deleteEmailMessage(${i})">🗑 Delete</button>
    </div>
    <div id="email-reply-area" style="padding:0 24px"></div>
    <div id="email-scan-status" style="padding:0 24px 16px;font-size:12px;color:var(--muted)"></div>
  `;
}

// Saves a plain-text copy locally — a real browser download, same pattern
// as "Download Backup" elsewhere in the app — rather than anything on the
// mail server (no archive-folder/IMAP-move support yet).
function saveEmailMessage(i) {
  const m = currentEmailMessages[i];
  if (!m) return;
  const content = `From: ${m.from}\nDate: ${m.date}\nSubject: ${m.subject || '(no subject)'}\n\n${m.body}`;
  const blob = new Blob([content], { type: 'text/plain' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  const safeSubject = (m.subject || 'email').replace(/[^a-z0-9]+/gi, '_').replace(/^_+|_+$/g, '').slice(0, 60);
  a.download = `${safeSubject || 'email'}.txt`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

async function deleteEmailMessage(i) {
  const m = currentEmailMessages[i];
  if (!m) return;
  if (!confirm(`Delete "${m.subject || '(no subject)'}"? This removes it from the server and can't be undone.`)) return;
  const accountId = document.getElementById('email-account-select').value;
  try {
    const r = await fetch(`${API}/api/email/${accountId}/messages/${encodeURIComponent(m.uid)}?folder=${encodeURIComponent(currentEmailFolder)}`, { method: 'DELETE' });
    if (!r.ok) { const e = await r.json(); throw new Error(e.detail || 'Failed'); }
    document.getElementById('email-message-detail').innerHTML = '<div class="runner-placeholder">Select a message to read it.</div>';
    await loadInbox();
  } catch (err) {
    alert('Could not delete: ' + err.message);
  }
}

async function draftEmailReplies(i) {
  const m = currentEmailMessages[i];
  const model = document.getElementById('model-select').value;
  if (!model) { alert('Select a model first (top-left)'); return; }
  const area = document.getElementById('email-reply-area');
  area.innerHTML = '<div style="color:var(--muted)"><div class="thinking"><span></span><span></span><span></span></div> Drafting 3 replies...</div>';
  try {
    const r = await fetch(`${API}/api/email/draft-replies`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, subject: m.subject, sender: m.from, body: m.body })
    });
    const d = await r.json();
    const replies = d.replies || [];
    area.innerHTML = `
      <h4 style="font-size:13px;margin-bottom:8px">Pick a draft, edit if needed, then send — nothing sends automatically:</h4>
      ${replies.map((text, ri) => `
        <div style="border:1px solid var(--border);border-radius:8px;padding:10px;margin-bottom:8px">
          <textarea id="email-draft-${ri}" style="width:100%;min-height:100px;font-family:inherit;font-size:13px">${escHtml(text)}</textarea>
          <button class="btn btn-primary btn-sm" style="margin-top:6px" onclick="sendEmailReply(${i}, ${ri})">Send this one</button>
        </div>
      `).join('')}
    `;
  } catch (err) {
    area.innerHTML = `<span class="stderr">Error: ${escHtml(err.message)}</span>`;
  }
}

async function sendEmailReply(i, ri) {
  const m = currentEmailMessages[i];
  const accountId = document.getElementById('email-account-select').value;
  const body = document.getElementById(`email-draft-${ri}`).value;
  if (!confirm('Send this reply now?')) return;
  const fromMatch = m.from.match(/<([^>]+)>/);
  const toAddr = fromMatch ? fromMatch[1] : m.from;
  try {
    const r = await fetch(`${API}/api/email/send`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        account_id: accountId, to: toAddr,
        subject: m.subject.startsWith('Re:') ? m.subject : `Re: ${m.subject}`,
        body, in_reply_to: m.uid
      })
    });
    if (!r.ok) { const e = await r.json(); throw new Error(e.detail || 'Failed'); }
    alert('Sent!');
  } catch (err) {
    alert('Error sending: ' + err.message);
  }
}

async function scanEmailForEvents(i) {
  const m = currentEmailMessages[i];
  const model = document.getElementById('model-select').value;
  if (!model) { alert('Select a model first (top-left)'); return; }
  const status = document.getElementById('email-scan-status');
  status.textContent = 'Scanning for events...';
  try {
    const r = await fetch(`${API}/api/calendar/scan-events`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, subject: m.subject, sender: m.from, body: m.body })
    });
    const d = await r.json();
    const added = d.added || [];
    status.textContent = added.length
      ? `✓ Found ${added.length} event(s) — review them in the Calendar tab.`
      : 'No events found in this email.';
  } catch (err) {
    status.textContent = 'Error: ' + err.message;
  }
}

// ── Microsoft sign-in ────────────────────────────────────────────────────────

async function toggleMicrosoftSetup(show) {
  const box = document.getElementById('microsoft-setup');
  box.style.display = (show ?? box.style.display === 'none') ? 'flex' : 'none';
  const { redirect_uri } = await (await fetch(`${API}/api/oauth/microsoft/config`)).json();
  document.getElementById('microsoft-redirect-uri').textContent = redirect_uri;
}

async function saveMicrosoftConfig() {
  const status = document.getElementById('microsoft-setup-status');
  const r = await fetch(`${API}/api/oauth/microsoft/config`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ client_id: document.getElementById('microsoft-client-id').value })
  });
  status.textContent = r.ok ? '✓ Saved. Now press "Sign in with Microsoft".' : (await r.json()).detail;
}

async function startMicrosoftSignIn() {
  // Opened before anything is awaited, or the browser takes it for an advert.
  const popup = window.open('', 'microsoft-oauth', 'width=520,height=680');
  const { configured } = await (await fetch(`${API}/api/oauth/microsoft/config`)).json();
  if (!configured) {
    popup?.close();
    openEmailSetup();
    toggleMicrosoftSetup(true);
    document.getElementById('microsoft-setup-status').textContent = 'This is needed once, before the first sign-in.';
    return;
  }
  if (!popup) {
    alert('Your browser blocked the sign-in window. Allow pop-ups for this site and try again.');
    return;
  }
  popup.location = `${API}/api/oauth/microsoft/login`;
  const timer = setInterval(() => {
    if (!popup.closed) return;
    clearInterval(timer);
    loadEmailAccounts();
  }, 500);
}

function openEmailSetup() {
  const box = document.getElementById('email-setup');
  box.style.display = 'flex';
  box.querySelector('details').open = true;
}

// ── Mailspring ───────────────────────────────────────────────────────────────

let waitingForMailspring = false;

// Installs it if need be, opens it, and waits until somebody signed in there
async function setUpMailspring() {
  const say = (text, colour = 'var(--muted)') => document.querySelectorAll('.mailspring-status').forEach(e => { e.textContent = text; e.style.color = colour; });
  if (waitingForMailspring) return;
  waitingForMailspring = true;
  try {
    say('Starting...');
    for await (const event of readNdjson(await fetch(`${API}/api/mailspring/setup`, { method: 'POST' }))) {
      if (event.error) throw new Error(event.error);
      say(event.status);
    }
    for (let i = 0; i < 200; i++) {
      await new Promise(r => setTimeout(r, 3000));
      const { accounts } = await (await fetch(`${API}/api/mailspring`)).json();
      if (!accounts.length) continue;
      say(`✓ Signed in: ${accounts.map(a => a.email).join(', ')}`, 'var(--accent)');
      await loadEmailAccounts();
      await onEmailAccountChange();
      return;
    }
    say('Nobody has signed in yet. Press "Set up mail" again when you are ready.');
  } catch (err) {
    say(err.message, 'var(--danger)');
  } finally {
    waitingForMailspring = false;
  }
}

// ── Calendar ───────────────────────────────────────────────────────────────────

let calendarAccounts = [];
let calendarProviders = {};
let calendarFeedUrl = `${API}/api/calendar/feed.ics`;

function scrollToEmailCalendar() {
  const el = document.getElementById('email-calendar-section');
  if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

async function initCalendarTab() {
  // "localhost" only ever means the fetching device itself — useless once
  // copied into another app or device. Swap in the machine's actual LAN IP
  // so calendar clients on the same network (phone, another PC) can reach
  // it. Google Calendar specifically still can't use this — see the note
  // rendered alongside it — since Google's own servers, not your browser,
  // poll a subscribed URL, and they can't reach a private LAN address at all.
  let token = '';
  try {
    const tr = await fetch(`${API}/api/calendar/feed-token`);
    token = (await tr.json()).token || '';
  } catch {}
  try {
    const r = await fetch(`${API}/api/system/lan-ip`);
    const { ip } = await r.json();
    calendarFeedUrl = `http://${ip}:8081/api/calendar/feed.ics?token=${token}`;
  } catch {
    calendarFeedUrl = `${API}/api/calendar/feed.ics?token=${token}`;
  }
  document.getElementById('calendar-feed-url').textContent = calendarFeedUrl;
  await loadCalendarProviders();
  await loadCalendarAccounts();
  await loadPendingEvents();
}

function copyFeedUrl() {
  navigator.clipboard.writeText(calendarFeedUrl);
}

function toggleCalendarSetup() {
  const box = document.getElementById('calendar-setup');
  box.style.display = box.style.display === 'flex' ? 'none' : 'flex';
}

async function loadCalendarProviders() {
  try {
    const r = await fetch(`${API}/api/calendar/providers`);
    const d = await r.json();
    calendarProviders = d.providers || {};
    const sel = document.getElementById('calendar-provider-select');
    sel.innerHTML = Object.entries(calendarProviders).map(([k, p]) => `<option value="${k}">${escHtml(p.label)}</option>`).join('');
    onCalendarProviderChange();
  } catch {}
}

function onCalendarProviderChange() {
  const key = document.getElementById('calendar-provider-select').value;
  const p = calendarProviders[key];
  document.getElementById('calendar-custom-url').style.display = (key === 'nextcloud') ? 'flex' : 'none';
  document.getElementById('calendar-provider-note').textContent = p?.note || '';
}

async function loadCalendarAccounts() {
  try {
    const r = await fetch(`${API}/api/calendar/accounts`);
    const d = await r.json();
    calendarAccounts = d.accounts || [];
    document.getElementById('calendar-accounts-list').innerHTML = calendarAccounts.map(a => `
      <div style="display:flex;align-items:center;gap:8px;font-size:12px;padding:4px 6px;background:rgba(255,255,255,.03);border-radius:4px">
        <span style="flex:1">${escHtml(a.label)}</span>
        <button class="btn btn-secondary btn-sm" onclick="deleteCalendarAccount('${a.id}')">Remove</button>
      </div>
    `).join('') || '<div style="font-size:12px;color:var(--muted)">No accounts yet — approved events still publish to your ICS feed above.</div>';
  } catch {}
}

async function addCalendarAccount() {
  const key = document.getElementById('calendar-provider-select').value;
  const p = calendarProviders[key] || {};
  const label = document.getElementById('calendar-label').value.trim();
  const username = document.getElementById('calendar-username').value.trim();
  const app_password = document.getElementById('calendar-app-password').value.trim(); // see email note on pasted whitespace
  const status = document.getElementById('calendar-setup-status');
  if (!label) { status.textContent = 'Enter a label.'; return; }
  if (key !== 'local' && p.caldav_supported === false) {
    status.textContent = `${p.label} doesn't support direct CalDAV write with an app password — use the ICS feed above instead.`;
    return;
  }
  const caldav_url = key === 'nextcloud' ? document.getElementById('calendar-caldav-url').value.trim() : p.caldav_url;
  if (key !== 'local' && !caldav_url) { status.textContent = 'Enter a CalDAV URL.'; return; }

  status.textContent = 'Adding...';
  try {
    const r = await fetch(`${API}/api/calendar/accounts`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ label, provider: key, caldav_url: caldav_url || '', username, app_password })
    });
    if (!r.ok) { const e = await r.json(); throw new Error(e.detail || 'Failed'); }
    document.getElementById('calendar-label').value = '';
    document.getElementById('calendar-username').value = '';
    document.getElementById('calendar-app-password').value = '';
    status.textContent = '✓ Added';
    await loadCalendarAccounts();
    setTimeout(() => status.textContent = '', 2000);
  } catch (err) {
    status.textContent = 'Error: ' + err.message;
  }
}

async function deleteCalendarAccount(id) {
  if (!confirm('Remove this calendar account?')) return;
  await fetch(`${API}/api/calendar/accounts/${id}`, { method: 'DELETE' });
  await loadCalendarAccounts();
}

async function loadPendingEvents() {
  const list = document.getElementById('calendar-pending-list');
  try {
    const r = await fetch(`${API}/api/calendar/events?status=pending`);
    const d = await r.json();
    const events = d.events || [];
    if (!events.length) {
      list.innerHTML = '<div class="runner-placeholder">No pending events. Open an email and click "Scan for events".</div>';
      return;
    }
    list.innerHTML = events.map(e => `
      <div style="border:1px solid var(--border);border-radius:8px;padding:10px 12px;margin-bottom:8px">
        <div style="font-weight:500;font-size:13px">${escHtml(e.title)}</div>
        <div style="font-size:12px;color:var(--muted)">${escHtml(e.start)}${e.end ? ' → ' + escHtml(e.end) : ''}${e.location ? ' · ' + escHtml(e.location) : ''}</div>
        ${e.notes ? `<div style="font-size:12px;margin-top:4px">${escHtml(e.notes)}</div>` : ''}
        <div style="font-size:11px;color:var(--muted);margin-top:4px">From: ${escHtml(e.source_subject || '')}</div>
        <div style="display:flex;gap:8px;margin-top:8px">
          <button class="btn btn-primary btn-sm" onclick="actOnEvent('${e.id}', 'approve')">✓ Approve</button>
          <button class="btn btn-secondary btn-sm" onclick="actOnEvent('${e.id}', 'reject')">✕ Reject</button>
        </div>
      </div>
    `).join('');
  } catch (err) {
    list.innerHTML = `<span class="stderr">Error: ${escHtml(err.message)}</span>`;
  }
}

async function actOnEvent(id, action) {
  try {
    const r = await fetch(`${API}/api/calendar/events/${id}/${action}`, { method: 'POST' });
    if (!r.ok) { const e = await r.json(); throw new Error(e.detail || 'Failed'); }
    await loadPendingEvents();
  } catch (err) {
    alert('Error: ' + err.message);
  }
}

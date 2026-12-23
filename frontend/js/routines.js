// ── Routines ───────────────────────────────────────────────────────────────────

let routineDraft = null;
let routinesCache = [];

async function interpretRoutine() {
  const request = document.getElementById('routine-request').value.trim();
  const model = document.getElementById('model-select').value;
  if (!request) { alert('Describe what you want first.'); return; }
  if (!model) { alert('Select a model first (top-left)'); return; }
  const status = document.getElementById('routine-step0-status');
  const btn = document.getElementById('routine-interpret-btn');
  btn.disabled = true;
  status.textContent = 'Thinking...';
  try {
    const r = await fetch(`${API}/api/routines/interpret`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, request })
    });
    if (!r.ok) { const e = await r.json(); throw new Error(e.detail || 'Failed'); }
    routineDraft = await r.json();
    routineDraft.model = model;
    routineDraft.name = request.slice(0, 40);
    document.getElementById('routine-task-review').value = routineDraft.task;
    document.getElementById('routine-step-0').style.display = 'none';
    document.getElementById('routine-step-1').style.display = 'flex';
    status.textContent = '';
  } catch (err) {
    status.textContent = 'Error: ' + err.message;
  }
  btn.disabled = false;
}

function agreeRoutineTask() {
  routineDraft.task = document.getElementById('routine-task-review').value.trim();
  document.getElementById('routine-step-1').style.display = 'none';
  document.getElementById('routine-step-2').style.display = 'flex';
  document.getElementById('routine-schedule-explanation').textContent = routineDraft.explanation || '';
  document.getElementById('routine-schedule-type').value = routineDraft.schedule_type;
  document.getElementById('routine-time').value = routineDraft.time;
  document.getElementById('routine-weekday').value = routineDraft.weekday;
  document.getElementById('routine-interval').value = routineDraft.interval_minutes;
  document.getElementById('routine-name').value = routineDraft.name;
  onRoutineScheduleTypeChange();
}

function changeRoutineTask() {
  document.getElementById('routine-step-1').style.display = 'none';
  document.getElementById('routine-step-0').style.display = 'block';
}

function cancelRoutineWizard() {
  routineDraft = null;
  document.getElementById('routine-request').value = '';
  document.getElementById('routine-step-0').style.display = 'block';
  document.getElementById('routine-step-1').style.display = 'none';
  document.getElementById('routine-step-2').style.display = 'none';
}

function onRoutineScheduleTypeChange() {
  const type = document.getElementById('routine-schedule-type').value;
  document.getElementById('routine-time').style.display = (type === 'daily' || type === 'weekly') ? 'inline-block' : 'none';
  document.getElementById('routine-weekday').style.display = (type === 'weekly') ? 'inline-block' : 'none';
  document.getElementById('routine-interval').style.display = (type === 'interval') ? 'inline-block' : 'none';
}

async function confirmRoutine() {
  const name = document.getElementById('routine-name').value.trim() || 'Untitled Routine';
  const schedule_type = document.getElementById('routine-schedule-type').value;
  const time = document.getElementById('routine-time').value || '09:00';
  const weekday = document.getElementById('routine-weekday').value;
  const interval_minutes = parseInt(document.getElementById('routine-interval').value, 10) || 60;
  try {
    const r = await fetch(`${API}/api/routines`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, task: routineDraft.task, model: routineDraft.model, schedule_type, time, weekday, interval_minutes })
    });
    if (!r.ok) { const e = await r.json(); throw new Error(e.detail || 'Failed'); }
    cancelRoutineWizard();
    await loadRoutines();
  } catch (err) {
    alert('Error: ' + err.message);
  }
}

function routineScheduleLabel(rt) {
  if (rt.schedule_type === 'interval') return `Every ${rt.interval_minutes} min`;
  if (rt.schedule_type === 'weekly') return `Weekly on ${rt.weekday} at ${rt.time}`;
  return `Daily at ${rt.time}`;
}

async function loadRoutines() {
  const list = document.getElementById('routines-list');
  try {
    const r = await fetch(`${API}/api/routines`);
    const d = await r.json();
    routinesCache = d.routines || [];
    if (!routinesCache.length) {
      list.innerHTML = '<div class="runner-placeholder">No routines yet.</div>';
      return;
    }
    list.innerHTML = routinesCache.map(rt => `
      <div style="border:1px solid var(--border);border-radius:8px;padding:10px 12px;margin-bottom:8px">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px">
          <div style="font-weight:500;font-size:13px">${escHtml(rt.name)}</div>
          <span class="model-badge">${escHtml(rt.status)}</span>
        </div>
        <div style="font-size:12px;color:var(--muted);margin:4px 0">${escHtml(rt.task)}</div>
        <div style="font-size:11px;color:var(--muted)">${routineScheduleLabel(rt)}${rt.last_run ? ' · last ran ' + new Date(rt.last_run).toLocaleString() : ' · never run'}</div>
        <div style="display:flex;gap:8px;margin-top:8px;flex-wrap:wrap">
          ${rt.status === 'active'
            ? `<button class="btn btn-secondary btn-sm" onclick="pauseRoutine('${rt.id}')">⏸ Pause</button>`
            : `<button class="btn btn-secondary btn-sm" onclick="resumeRoutine('${rt.id}')">▶ Resume</button>`}
          <button class="btn btn-secondary btn-sm" onclick="runRoutineNow('${rt.id}')">▶ Run Now</button>
          <button class="btn btn-secondary btn-sm" onclick="deleteRoutine('${rt.id}')">🗑 Delete</button>
          ${rt.run_history && rt.run_history.length ? `<button class="btn btn-secondary btn-sm" onclick="toggleRoutineHistory('${rt.id}')">History (${rt.run_history.length})</button>` : ''}
        </div>
        <div id="routine-history-${rt.id}" style="display:none;margin-top:8px"></div>
      </div>
    `).join('');
  } catch (err) {
    list.innerHTML = `<span class="stderr">Error: ${escHtml(err.message)}</span>`;
  }
}

function toggleRoutineHistory(id) {
  const el = document.getElementById(`routine-history-${id}`);
  if (el.style.display === 'block') { el.style.display = 'none'; return; }
  const rt = routinesCache.find(r => r.id === id);
  if (!rt) return;
  el.innerHTML = rt.run_history.map(h => `
    <div style="border-top:1px solid var(--border);padding-top:6px;margin-top:6px;font-size:12px">
      <div style="color:var(--muted)">${new Date(h.time).toLocaleString()} — ${h.success ? '✓ ok' : '✕ error'}</div>
      <div style="white-space:pre-wrap;margin-top:2px">${escHtml(h.result)}</div>
    </div>
  `).join('');
  el.style.display = 'block';
}

async function pauseRoutine(id) {
  await fetch(`${API}/api/routines/${id}/pause`, { method: 'POST' });
  await loadRoutines();
}

async function resumeRoutine(id) {
  await fetch(`${API}/api/routines/${id}/resume`, { method: 'POST' });
  await loadRoutines();
}

async function runRoutineNow(id) {
  await fetch(`${API}/api/routines/${id}/run-now`, { method: 'POST' });
  await loadRoutines();
}

async function deleteRoutine(id) {
  if (!confirm('Delete this routine?')) return;
  await fetch(`${API}/api/routines/${id}`, { method: 'DELETE' });
  await loadRoutines();
}

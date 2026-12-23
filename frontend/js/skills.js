// ── Skills ─────────────────────────────────────────────────────────────────────

let skills = [];

async function loadSkills() {
  const list = document.getElementById('skills-list');
  try {
    const r = await fetch(`${API}/api/skills`);
    const d = await r.json();
    skills = d.skills || [];
    if (!skills.length) {
      list.innerHTML = '<div class="runner-placeholder">No skills yet.</div>';
      return;
    }
    list.innerHTML = skills.map(s => `
      <div style="border:1px solid var(--border);border-radius:8px;padding:10px 12px;margin-bottom:8px">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px">
          <div style="font-weight:500;font-size:13px">${escHtml(s.name)}</div>
          <span class="model-badge">${s.source === 'auto' ? '🪄 auto-learned' : s.source === 'learned' ? 'learned' : 'manual'}</span>
        </div>
        <div style="font-size:12px;color:var(--muted);margin:4px 0">${escHtml(s.description)}</div>
        <pre style="white-space:pre-wrap;font-size:12px;background:#0d1117;border:1px solid var(--border);border-radius:6px;padding:8px;margin:6px 0">${escHtml(s.instructions)}</pre>
        <button class="btn btn-secondary btn-sm" onclick="deleteSkill('${s.id}')">Delete</button>
      </div>
    `).join('');
  } catch (err) {
    list.innerHTML = `<span class="stderr">Error: ${escHtml(err.message)}</span>`;
  }
}

async function deleteSkill(id) {
  if (!confirm('Delete this skill?')) return;
  await fetch(`${API}/api/skills/${id}`, { method: 'DELETE' });
  await loadSkills();
}

async function addSkillManual() {
  const name = document.getElementById('skill-name').value.trim();
  const description = document.getElementById('skill-description').value.trim();
  const instructions = document.getElementById('skill-instructions').value.trim();
  if (!name || !description || !instructions) { alert('Fill in name, description, and instructions.'); return; }
  try {
    const r = await fetch(`${API}/api/skills`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, description, instructions, source: 'manual' })
    });
    if (!r.ok) { const e = await r.json(); throw new Error(e.detail || 'Failed'); }
    document.getElementById('skill-name').value = '';
    document.getElementById('skill-description').value = '';
    document.getElementById('skill-instructions').value = '';
    await loadSkills();
  } catch (err) {
    alert('Error: ' + err.message);
  }
}

async function learnSkill() {
  const context = document.getElementById('skill-learn-context').value.trim();
  const model = document.getElementById('model-select').value;
  if (!context) { alert('Paste something for the AI to learn from first.'); return; }
  if (!model) { alert('Select a model first (top-left)'); return; }
  const status = document.getElementById('skill-learn-status');
  const btn = document.getElementById('skill-learn-btn');
  btn.disabled = true;
  status.textContent = 'Drafting skill...';
  try {
    const r = await fetch(`${API}/api/skills/learn`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, context })
    });
    if (!r.ok) { const e = await r.json(); throw new Error(e.detail || 'Failed'); }
    const draft = await r.json();
    renderSkillDraft(draft);
    status.textContent = '';
  } catch (err) {
    status.textContent = 'Error: ' + err.message;
  }
  btn.disabled = false;
}

function renderSkillDraft(draft) {
  const area = document.getElementById('skill-draft-area');
  area.innerHTML = `
    <div style="border:1px solid var(--accent2);border-radius:8px;padding:12px;margin:8px 0;display:flex;flex-direction:column;gap:8px">
      <h4 style="font-size:13px">Review before saving — edit anything, then Save or Discard:</h4>
      <input type="text" id="skill-draft-name" value="${escHtml(draft.name)}" placeholder="Name">
      <input type="text" id="skill-draft-description" value="${escHtml(draft.description)}" placeholder="Description">
      <textarea id="skill-draft-instructions" style="min-height:80px;font-family:inherit">${escHtml(draft.instructions)}</textarea>
      <div style="display:flex;gap:8px">
        <button class="btn btn-primary btn-sm" onclick="saveSkillDraft()">✓ Save Skill</button>
        <button class="btn btn-secondary btn-sm" onclick="document.getElementById('skill-draft-area').innerHTML=''">✕ Discard</button>
      </div>
    </div>
  `;
}

async function saveSkillDraft() {
  const name = document.getElementById('skill-draft-name').value.trim();
  const description = document.getElementById('skill-draft-description').value.trim();
  const instructions = document.getElementById('skill-draft-instructions').value.trim();
  if (!name || !description || !instructions) { alert('Fill in all fields.'); return; }
  try {
    const r = await fetch(`${API}/api/skills`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, description, instructions, source: 'learned' })
    });
    if (!r.ok) { const e = await r.json(); throw new Error(e.detail || 'Failed'); }
    document.getElementById('skill-draft-area').innerHTML = '';
    document.getElementById('skill-learn-context').value = '';
    await loadSkills();
  } catch (err) {
    alert('Error: ' + err.message);
  }
}

// ── Lessons ────────────────────────────────────────────────────────────────────

async function loadLessons() {
  const list = document.getElementById('lessons-list');
  try {
    const r = await fetch(`${API}/api/lessons`);
    const d = await r.json();
    const lessons = d.lessons || [];
    if (!lessons.length) {
      list.innerHTML = '<div class="runner-placeholder">No lessons yet.</div>';
      return;
    }
    list.innerHTML = lessons.map(l => `
      <div style="border:1px solid var(--border);border-radius:8px;padding:10px 12px;margin-bottom:8px">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px">
          <div style="font-weight:500;font-size:13px">${escHtml(l.title)}</div>
          <span class="model-badge">${escHtml(l.added || '')}</span>
        </div>
        <div style="font-size:12px;margin:6px 0">${escHtml(l.lesson)}</div>
        ${l.why ? `<div style="font-size:12px;color:var(--muted);border-left:2px solid var(--border);padding-left:8px;margin:6px 0">Why: ${escHtml(l.why)}</div>` : ''}
        <button class="btn btn-secondary btn-sm" onclick="deleteLesson('${l.id}')">Delete</button>
      </div>
    `).join('');
  } catch (err) {
    list.innerHTML = `<span class="stderr">Error: ${escHtml(err.message)}</span>`;
  }
}

async function deleteLesson(id) {
  if (!confirm('Delete this lesson?')) return;
  await fetch(`${API}/api/lessons/${id}`, { method: 'DELETE' });
  await loadLessons();
}

async function addLesson() {
  const title = document.getElementById('lesson-title').value.trim();
  const lesson = document.getElementById('lesson-text').value.trim();
  const why = document.getElementById('lesson-why').value.trim();
  if (!title || !lesson) { alert('Fill in at least a title and the lesson itself.'); return; }
  try {
    const r = await fetch(`${API}/api/lessons`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ title, lesson, why })
    });
    if (!r.ok) { const e = await r.json(); throw new Error(e.detail || 'Failed'); }
    document.getElementById('lesson-title').value = '';
    document.getElementById('lesson-text').value = '';
    document.getElementById('lesson-why').value = '';
    await loadLessons();
  } catch (err) {
    alert('Error: ' + err.message);
  }
}

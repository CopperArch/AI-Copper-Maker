// ── Slash commands (opencode-style) ───────────────────────────────────────────
// Everything lands in runSlashCommand(): typing "/" in the input (autocomplete
// popup) or a raw message starting with "/". sendMessage() intercepts those
// before the model.

const SLASH_COMMANDS = [
  { cmd: 'new',     icon: '➕', label: 'New chat',  desc: 'Start a fresh conversation' },
  { cmd: 'compact', icon: '🗜', label: 'Compact',   desc: 'Summarize older messages into one summary message to free context (keeps the last few turns intact)' },
  { cmd: 'skills',  icon: '🧠', label: 'Skills',   desc: 'Open the skill library (auto-learned skills appear there)' },
  { cmd: 'agent',   icon: '🤖', label: 'Agent',    desc: 'Switch to autonomous Agent mode — /agent <task> pre-fills it' },
  { cmd: 'plan',    icon: '📝', label: 'Plan',     desc: 'Plan mode on or off: the agent only looks and proposes, and changes nothing — /plan <task> starts right away' },
  { cmd: 'undo',    icon: '↩',  label: 'Undo',     desc: 'Put back the files the last request in this chat changed (repeat to go further back)' },
  { cmd: 'redo',    icon: '↪',  label: 'Redo',     desc: 'Bring back what /undo took away' },
  { cmd: 'model',   icon: '📦', label: 'Model',    desc: 'Focus the model picker' },
  { cmd: 'clear',   icon: '🧹', label: 'Clear',    desc: 'Empty this conversation (kept in the sidebar, history reset)' },
  { cmd: 'stop',    icon: '⏹',  label: 'Stop',     desc: 'Stop the current streaming response' },
  { cmd: 'help',    icon: '❓', label: 'Help',     desc: 'Show the command list' },
];

function runSlashCommand(cmd, argText = '') {
  argText = (argText || '').trim();
  switch (cmd) {
    case 'new':
      newConversation();
      document.getElementById('chat-input').focus();
      break;
    case 'compact':
      compactCurrentConversation();
      break;
    case 'skills':
      switchTab('skills');
      loadSkills?.();
      break;
    case 'agent':
      setAgentMode(true);
      switchTab('chat');
      if (argText) {
        const ai = document.getElementById('chat-input');
        if (ai) { ai.value = argText; ai.style.height = 'auto'; ai.focus(); }
      }
      break;
    case 'plan':
      setPlanMode(argText ? true : !currentConv()?.plan);
      if (argText) {
        document.getElementById('chat-input').value = argText;
        sendMessage();
      }
      break;
    case 'undo':
    case 'redo':
      moveAgentFiles(cmd);
      break;
    case 'model':
      document.getElementById('model-select').focus();
      break;
    case 'clear': {
      const conv = currentConv();
      if (!conv) return;
      conv.messages = [];
      conv.agentHistory = [];
      saveConvs();
      if (currentConvId === conv.id) renderMessages();
      showToast('🧹 Conversation cleared — history starts fresh.');
      break;
    }
    case 'stop':
      stopStreaming();
      break;
    case 'help':
    default:
      showSlashHelp();
  }
}

// sendMessage() calls this first — a leading "/" is a command, never a prompt.
function maybeInterceptSlash(text) {
  if (!text.startsWith('/')) return false;
  const spaceIdx = text.indexOf(' ');
  const cmd = (spaceIdx === -1 ? text.slice(1) : text.slice(1, spaceIdx)).toLowerCase();
  const argText = spaceIdx === -1 ? '' : text.slice(spaceIdx + 1);
  const known = SLASH_COMMANDS.some(c => c.cmd === cmd);
  if (!known) {
    showToast(`Unknown command "/${cmd}" — /help lists them.`);
    return true; // still swallow it; sending "/foo" to the model is never intended
  }
  runSlashCommand(cmd, argText);
  return true;
}

// ── /undo and /redo: the files the agent changed ─────────────────────────────
async function moveAgentFiles(direction) {
  const conv = currentConv();
  if (!conv) { showToast(`Nothing to ${direction} in this chat.`); return; }
  if (activeStreams.has(conv.id)) { showToast('Wait for the current response to finish first.'); return; }
  try {
    const res = await fetch(`${API}/api/agent/${direction}`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: conv.id }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || `Could not ${direction}`);
    const done = direction === 'undo' ? 'Undone' : 'Redone';
    const lines = [...data.changed.map(p => `- ${done}: \`${p}\``),
                   ...data.skipped.map(f => `- Left as it is: \`${f.path}\` (${f.reason})`)];
    const text = `${data.changed.length ? `${done}.` : 'No files were changed.'}\n\n${lines.join('\n')}`;
    conv.messages.push({ role: 'assistant', content: text });
    // The model has to know too, or it goes on as if its edits were there.
    ensureAgentHistory(conv).push({ role: 'user', content: `[The user pressed ${direction} on your last file changes.]\n${lines.join('\n')}` });
    saveConvs();
    if (currentConvId === conv.id) renderMessages();
  } catch (err) {
    showToast(err.message);
  }
}

// ── /compact: context compaction (opencode /compact) ─────────────────────────
// Replaces everything except the last few turns with one dense model-written
// summary. The display side keeps one visible "compacted" marker bubble plus
// the surviving tail, so what you see matches what the model actually gets.
async function compactCurrentConversation() {
  const conv = currentConv();
  if (!conv) return;
  const model = document.getElementById('model-select').value;
  if (!model) { alert('Select a model first'); return; }
  if (!modelReady(model)) return;
  const history = ensureAgentHistory(conv);
  if (history.length < 8) { showToast('Not enough conversation to compact yet.'); return; }
  if (activeStreams.has(conv.id)) { showToast('Wait for the current response to finish first.'); return; }
  showToast('🗜 Compacting conversation…');
  try {
    const res = await fetch(`${API}/api/compact`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, messages: history, keep_last: 6 }),
    });
    if (!res.ok) { const e = await res.json(); throw new Error(e.detail || 'Compaction failed'); }
    const data = await res.json();
    conv.agentHistory = data.messages;
    // Rebuild the visible transcript from what the model will actually see:
    // the summary bubble + the surviving tail. Tail entries are plain
    // {role, content}; user rows get displayText so attachments logic still
    // renders them normally on re-load. Bare tool-role entries stay in
    // agentHistory (context) but have no standalone bubble — a tool result
    // without its visible call row would just be confusing to render.
    conv.messages = data.messages
      .filter(m => m.role !== 'tool')
      .map(m => m.role === 'user'
        ? { role: 'user', content: m.content, displayText: (m.content.startsWith('[Compacted') ? '🗜 (compacted history summary)' : m.content.slice(0, 2000)) }
        : { role: m.role, content: m.content });
    saveConvs();
    if (currentConvId === conv.id) renderMessages();
    showToast('✓ Compacted — older turns are now a summary, context freed.');
  } catch (err) {
    showToast('Compaction failed: ' + err.message);
  }
}

// ── Slash autocomplete popup ──────────────────────────────────────────────────
let slashPopupIdx = -1;

function slashPopupEl() { return document.getElementById('slash-popup'); }

function updateSlashPopup() {
  const input = document.getElementById('chat-input');
  const text = input.value;
  let popup = slashPopupEl();
  // Only when the message is exactly a partial command (starts with "/",
  // no space yet) — once args start, completion is no longer the point.
  if (!(/^\/[a-z]*$/i.test(text))) { closeSlashPopup(); return; }
  const q = text.slice(1).toLowerCase();
  const matches = SLASH_COMMANDS.filter(c => c.cmd.startsWith(q));
  if (!matches.length) { closeSlashPopup(); return; }
  if (!popup) {
    popup = document.createElement('div');
    popup.id = 'slash-popup';
    popup.className = 'slash-popup';
    document.querySelector('.input-row').parentNode.insertBefore(popup, document.querySelector('.input-row'));
  }
  if (slashPopupIdx >= matches.length) slashPopupIdx = matches.length - 1;
  popup.innerHTML = matches.map((c, i) => `
    <div class="slash-item${i === slashPopupIdx ? ' selected' : ''}" data-cmd="${c.cmd}"
         onmousedown="event.preventDefault(); applySlashSuggestion('${c.cmd}')">
      <span class="slash-cmd-name">${c.icon} /${c.cmd}</span>
      <span class="slash-cmd-desc">${escHtml(c.desc)}</span>
    </div>`).join('');
  popup.style.display = 'block';
}

function applySlashSuggestion(cmd) {
  const input = document.getElementById('chat-input');
  input.value = '/' + cmd + ' ';
  closeSlashPopup();
  input.focus();
}

function closeSlashPopup() {
  slashPopupIdx = -1;
  const popup = slashPopupEl();
  if (popup) popup.style.display = 'none';
}

function showSlashHelp() {
  let popup = slashPopupEl();
  if (!popup) {
    popup = document.createElement('div');
    popup.id = 'slash-popup';
    popup.className = 'slash-popup';
    document.querySelector('.input-row').parentNode.insertBefore(popup, document.querySelector('.input-row'));
  }
  popup.innerHTML = SLASH_COMMANDS.map(c => `
    <div class="slash-item" onmousedown="event.preventDefault(); applySlashSuggestion('${c.cmd}')">
      <span class="slash-cmd-name">${c.icon} /${c.cmd}</span>
      <span class="slash-cmd-desc">${escHtml(c.desc)}</span>
    </div>`).join('') + '<div class="slash-hint">Click a command, or type / in the chat box — Enter runs the highlighted one</div>';
  popup.style.display = 'block';
  setTimeout(() => {
    const closer = e => { if (!popup.contains(e.target)) { closeSlashPopup(); document.removeEventListener('mousedown', closer); } };
    document.addEventListener('mousedown', closer);
  }, 0);
}

// ── Toasts (used by commands, compaction, auto-skill notices) ─────────────────
function showToast(text, ms = 3500) {
  let host = document.getElementById('toast-host');
  if (!host) {
    host = document.createElement('div');
    host.id = 'toast-host';
    document.body.appendChild(host);
  }
  const toast = document.createElement('div');
  toast.className = 'toast';
  toast.textContent = text;
  host.appendChild(toast);
  setTimeout(() => { toast.classList.add('out'); setTimeout(() => toast.remove(), 300); }, ms);
}

// ── Auto-learned skill notice ─────────────────────────────────────────────────
// The backend distills skills from agent sessions fire-and-forget after the
// stream ends, so the only reliable way to notice one appeared is to compare
// the auto-skill set before/after the turn (a few seconds of grace included
// for the distillation LLM call to finish).
async function snapshotAutoSkills() {
  try {
    const r = await fetch(`${API}/api/skills`);
    if (!r.ok) return null;
    const names = (await r.json()).skills.filter(s => s.source === 'auto').map(s => s.name);
    return new Set(names);
  } catch { return null; }
}

async function checkForNewAutoSkills(baseline) {
  if (!baseline) return;
  setTimeout(async () => {
    try {
      const r = await fetch(`${API}/api/skills`);
      if (!r.ok) return;
      const autos = (await r.json()).skills.filter(s => s.source === 'auto');
      const fresh = autos.filter(s => !baseline.has(s.name));
      if (fresh.length) {
        showToast(`🧠 Auto-learned skill${fresh.length > 1 ? 's' : ''}: ${fresh.map(s => s.name).join(', ')} (see Skills tab)`, 6000);
        loadSkills?.();
      }
    } catch {}
  }, 4000);
}

// ── Auto conversation titles (opencode/ChatGPT-style session names) ───────────
// Fires once per conversation: after its first completed exchange, ask the
// model for a 3-6 word title instead of leaving the first-message prefix.
async function maybeAutoTitle(convId) {
  const conv = conversations.find(c => c.id === convId);
  if (!conv || conv.autoTitled) return;
  // Only replace titles that are still the default first-message prefix —
  // never one the auto-titler (or anything else) already replaced.
  if (!conv.titleIsDefault) { conv.autoTitled = true; return; }
  conv.autoTitled = true;
  const model = document.getElementById('model-select').value;
  const text = conv.messages.map(m => `${m.role}: ${m.content}`).join('\n').slice(0, 3000);
  if (!text) return;
  try {
    const r = await fetch(`${API}/api/title`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, text }),
    });
    if (!r.ok) return;
    const title = (await r.json()).title;
    if (title) {
      conv.title = title;
      saveConvs();
      renderConvList();
    }
  } catch {}
}

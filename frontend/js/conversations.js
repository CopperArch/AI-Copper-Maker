// ── Conversations ──────────────────────────────────────────────────────────────

// What the server has of each conversation, so only changes are sent.
const savedConvs = new Map();
let convSaveQueue = Promise.resolve();

function storedConversations() {
  try {
    const stored = JSON.parse(localStorage.getItem('llm_conversations') || '[]');
    return Array.isArray(stored) ? stored : [];
  } catch { return []; }
}

async function loadConversations() {
  const stored = storedConversations();
  try {
    const r = await fetch(`${API}/api/conversations`);
    const data = await r.json();
    conversations = Array.isArray(data) ? data : [];
    for (const conv of conversations) savedConvs.set(conv.id, JSON.stringify(conv));
    // Versions before this one lost messages on the server but kept them in
    // the browser: put them back.
    for (const conv of conversations) {
      const copy = conv.messages?.length ? null : stored.find(c => c.id === conv.id);
      if (copy?.messages?.length) Object.assign(conv, copy);
    }
    saveConvs();
  } catch {
    conversations = stored;
  }
  renderConvList();
  // Restore whichever conversation was actually on screen before this load
  // (e.g. a page reload picking up a frontend change) instead of always
  // jumping to conversations[0] regardless of what the user was looking at —
  // conversations are independent and stay independent; nothing should
  // silently switch which one is active except an explicit user click or
  // starting a new one.
  const lastId = localStorage.getItem('currentConvId');
  const restore = lastId && conversations.find(c => c.id === lastId);
  if (restore) loadConversation(restore.id);
  else if (conversations.length) loadConversation(conversations[0].id);
}

function saveConvs() {
  try {
    localStorage.setItem('llm_conversations', JSON.stringify(conversations));
  } catch {
    // Over the browser's storage limit. This copy is only the fallback for
    // when the server can't be reached.
    localStorage.removeItem('llm_conversations');
  }
  const changed = conversations.map(conv => [conv.id, JSON.stringify(conv)])
    .filter(([id, json]) => savedConvs.get(id) !== json);
  if (!changed.length) return;
  for (const [id, json] of changed) savedConvs.set(id, json);
  // One at a time, so an older version can't arrive last.
  convSaveQueue = convSaveQueue.then(async () => {
    try {
      const r = await fetch(`${API}/api/conversations`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: `[${changed.map(([, json]) => json).join(',')}]`,
      });
      if (!r.ok) throw new Error();
    } catch {
      for (const [id] of changed) savedConvs.delete(id); // goes with the next save
    }
  });
}

function newConversation() {
   const id = Date.now().toString();
   conversations.unshift({ id, title: 'New Chat', messages: [], created: Date.now() });
   currentConvId = id;
   localStorage.setItem('currentConvId', id);
   switchTab('chat');
   agentModeOn = false;
   saveConvs();
   renderConvList();
   renderMessages();
   document.getElementById('empty-state').style.display = 'flex';
   setStreamingUI(false); // brand new conversation, can't already be streaming
   setChatStatus(id, false);
   document.getElementById('turn-token-count').textContent = '';
   updateQueueIndicator(id);
   closeCodeEditor();
 }

function loadConversation(id) {
  currentConvId = id;
  const conv = conversations.find(c => c.id === id);
  // Agent tasks share the Chat tab and this loader — keep both active-state
  // pointers in sync so the sidebar highlights the right entry.
  if (conv?.mode === 'agent') currentAgentConvId = id;
  localStorage.setItem('currentConvId', id);
  // The sidebar now lists agent tasks and chat conversations together (both
  // share this list), so a click here may be arriving from a different tab —
  // switch back to Chat, matching loadAgentConversation()'s equivalent switch.
  switchTab('chat');
  renderConvList();
  renderMessages();
  const empty = document.getElementById('empty-state');
  if (empty) empty.style.display = conv && conv.messages.length ? 'none' : 'flex';
  // Reflect whatever this conversation's own streaming state actually is —
  // it may be mid-response in the background if the user started it, then
  // switched away to look at (or start) something else.
  const stream = activeStreams.get(id);
  setStreamingUI(!!stream);
  setChatStatus(id, !!stream);
  document.getElementById('turn-token-count').textContent = stream ? `${stream.tokenCount} tokens Used On Question` : '';
  updateQueueIndicator(id);
  closeCodeEditor();
  applyAgentModeUI(); // agent-mode conversations show the ⚡ tier controls
}

function deleteConversation(id) {
  const conv = conversations.find(c => c.id === id);
  if (conv && !confirm(`Delete "${conv.title}"? This can't be undone.`)) return;
  if (activeStreams.has(id)) {
    alert('This conversation is still streaming — stop it before deleting.');
    return;
  }
  const stream = activeStreams.get(id);
  if (stream && stream.abortController) stream.abortController.abort();
  turnQueues.delete(id);
  conversations = conversations.filter(c => c.id !== id);
  fetch(`${API}/api/conversations/${encodeURIComponent(id)}`, { method: 'DELETE' }).catch(() => {});
  if (currentConvId === id) { currentConvId = null; renderMessages(); }
  if (currentAgentConvId === id) { currentAgentConvId = null; renderMessages(); }
  saveConvs();
  renderConvList();
}

let batchDeleteMode = false;
let selectedConvs = new Set();

function toggleBatchDelete(forceOff) {
  batchDeleteMode = forceOff ? false : !batchDeleteMode;
  selectedConvs.clear();
  const bar = document.getElementById('batch-delete-bar');
  const btn = document.getElementById('batch-delete-btn');
  if (bar) bar.style.display = batchDeleteMode ? 'flex' : 'none';
  if (btn) {
    btn.textContent = batchDeleteMode ? '✕' : '🗑';
    btn.classList.toggle('active', batchDeleteMode);
  }
  updateBatchDeleteCount();
  renderConvList();
  if (batchDeleteMode) {
    const list = document.getElementById('conv-list');
    if (list) list.scrollIntoView({ block: 'start' });
  }
}

function toggleConvSelected(id, checked) {
  if (checked) selectedConvs.add(id); else selectedConvs.delete(id);
  updateBatchDeleteCount();
}

function updateBatchDeleteCount() {
  const countEl = document.getElementById('batch-delete-count');
  const btn = document.getElementById('batch-delete-confirm');
  if (countEl) countEl.textContent = selectedConvs.size;
  if (btn) btn.disabled = selectedConvs.size === 0;
}

function deleteSelectedConvs() {
  const ids = [...selectedConvs];
  if (!ids.length) return;
  if (!confirm(`Delete ${ids.length} conversation${ids.length > 1 ? 's' : ''}? This can't be undone.`)) return;
  let deleted = 0;
  for (const id of ids) {
    if (deleteConversationQuiet(id)) deleted++;
  }
  selectedConvs.clear();
  toggleBatchDelete(true);
  if (deleted) saveConvs();
}

function deleteAllConversations() {
  if (!conversations.length) return;
  const label = conversations.length === 1 ? 'conversation' : `all ${conversations.length} conversations`;
  if (!confirm(`Delete ${label}? This can't be undone.`)) return;
  const ids = conversations.map(c => c.id);
  let deleted = 0;
  for (const id of ids) {
    if (deleteConversationQuiet(id)) deleted++;
  }
  selectedConvs.clear();
  toggleBatchDelete(true);
  if (deleted) saveConvs();
}

// Like deleteConversation but skips the confirm dialog and keeps going even if
// one item can't be deleted (e.g. a still-running agent task).
function deleteConversationQuiet(id) {
  const conv = conversations.find(c => c.id === id);
  if (activeStreams.has(id)) return false;
  const stream = activeStreams.get(id);
  if (stream && stream.abortController) stream.abortController.abort();
  turnQueues.delete(id);
  conversations = conversations.filter(c => c.id !== id);
  fetch(`${API}/api/conversations/${encodeURIComponent(id)}`, { method: 'DELETE' }).catch(() => {});
  if (currentConvId === id) { currentConvId = null; renderMessages(); }
  if (currentAgentConvId === id) { currentAgentConvId = null; renderMessages(); }
  renderConvList();
  return true;
}

// Plain-text transcript used by both Copy and Save — tool calls/results are
// summarized rather than dumped as raw JSON so the export reads like a
// conversation, not a debug log.
function conversationToText(conv) {
  const lines = [`# ${conv.title}`, ''];
  for (const m of conv.messages) {
    if (m.role === 'user' && String(m.content).startsWith('[Compacted conversation summary')) {
      lines.push('[context compacted — earlier turns summarized]', '');
    } else if (m.role === 'user') {
      lines.push(`User: ${m.displayText !== undefined ? m.displayText : m.content}`, '');
    } else if (m.role === 'assistant') {
      lines.push(`Assistant: ${m.content}`, '');
    } else if (m.role === 'tool_call') {
      lines.push(`[used tool: ${m.name}(${JSON.stringify(m.arguments)})]`, '');
    } else if (m.role === 'tool_result') {
      lines.push(`[tool result: ${m.result}]`, '');
    }
  }
  return lines.join('\n');
}

let openConvMenuEl = null;

function closeConvMenu() {
  if (openConvMenuEl) { openConvMenuEl.remove(); openConvMenuEl = null; }
  document.removeEventListener('click', closeConvMenu);
}

function toggleConvMenu(id, btnEl) {
  if (openConvMenuEl) { closeConvMenu(); return; }
  const rect = btnEl.getBoundingClientRect();
  const menu = document.createElement('div');
  menu.className = 'conv-menu';
  menu.style.top = `${rect.bottom + 4}px`;
  menu.style.left = `${Math.max(4, rect.right - 140)}px`;
  menu.innerHTML = `
    <button data-action="copy">📋 Copy</button>
    <button data-action="save">💾 Save</button>
    <button data-action="delete" class="danger">🗑 Delete</button>
  `;
  menu.addEventListener('click', e => {
    e.stopPropagation();
    const action = e.target.closest('button')?.dataset.action;
    if (action === 'copy') copyConversation(id);
    else if (action === 'save') saveConversationToFile(id);
    else if (action === 'delete') deleteConversation(id);
    closeConvMenu();
  });
  document.body.appendChild(menu);
  openConvMenuEl = menu;
  // Deferred so this same click doesn't immediately trigger the listener.
  setTimeout(() => document.addEventListener('click', closeConvMenu), 0);
}

async function copyConversation(id) {
  const conv = conversations.find(c => c.id === id);
  if (!conv) return;
  try {
    await navigator.clipboard.writeText(conversationToText(conv));
  } catch {
    alert('Could not copy to clipboard — your browser may be blocking clipboard access.');
  }
}

function saveConversationToFile(id) {
  const conv = conversations.find(c => c.id === id);
  if (!conv) return;
  const blob = new Blob([conversationToText(conv)], { type: 'text/plain' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = `${conv.title.replace(/[^a-zA-Z0-9 _-]/g, '').trim() || 'conversation'}.txt`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

function renderConvList() {
  const list = document.getElementById('conv-list');
  if (!conversations.length) {
    list.innerHTML = '<div style="padding:12px;font-size:12px;color:var(--muted);text-align:center">No conversations yet</div>';
    return;
  }
  list.innerHTML = conversations.map(c => {
    const isAgent = c.mode === 'agent';
    const isActive = isAgent ? c.id === currentAgentConvId : c.id === currentConvId;
    const icon = activeStreams.has(c.id) ? '<span class="conv-streaming-dot" title="Still working…"></span>'
      : isAgent ? '🤖' : '💬';
    const check = batchDeleteMode
      ? `<input type="checkbox" class="conv-check" ${selectedConvs.has(c.id) ? 'checked' : ''} onchange="toggleConvSelected('${c.id}', this.checked)" title="Select to delete">`
      : '';
    return `
    <div class="conv-item ${isActive ? 'active' : ''}" data-cid="${c.id}" data-mode="${isAgent ? 'agent' : 'chat'}">
      <span style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${icon} ${escHtml(c.title)}</span>
      ${check}
      <button class="conv-menu-btn" data-cid="${c.id}" title="More">⋮</button>
    </div>
  `;
  }).join('');
}

function currentConv() { return conversations.find(c => c.id === currentConvId); }

// The chat surface used to be talk-only (/api/chat, no tool execution); it now
// runs the same real tool-executing loop as Agent mode. agentHistory is the
// raw API-format transcript (including tool calls/results) that gives the
// model context across turns — separate from conv.messages, which is the
// prettified transcript actually rendered in the UI. Older saved
// conversations predate this field, so backfill it from the plain
// user/assistant turns they already have.
function ensureAgentHistory(conv) {
  if (!conv.agentHistory) {
    conv.agentHistory = conv.messages
      .filter(m => m.role === 'user' || m.role === 'assistant')
      .map(m => ({ role: m.role, content: m.content }));
  }
  return conv.agentHistory;
}

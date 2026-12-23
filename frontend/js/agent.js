// ── Agent Mode ────────────────────────────────────────────────────────────────

let currentAgentConvId = null;
let agentTier = 'free';  // 'free' | 'paid'
let agentModeOn = false;
let agentTabInitedOnce = false;

// Agent mode is built into the Chat tab now — agent tasks live in the SAME
// `conversations` array/conversations.json as Chat (`mode: 'agent'` is the only
// distinguishing field), render in the same Chat transcript, and are listed in
// the same sidebar. Everything else (save/load/rename/delete/search/auto-title)
// is the exact same code path as a regular conversation.
function newAgentConversation() {
  const id = Date.now().toString() + '-a';
  conversations.unshift({ id, title: 'New agent task', mode: 'agent', messages: [], agentHistory: [], created: Date.now() });
  currentAgentConvId = id;
  currentConvId = id; // agent tasks render inside the Chat tab
  localStorage.setItem('currentConvId', id);
  saveConvs();
  renderConvList();
  renderMessages();
  switchTab('chat');
  agentModeOn = true;
  applyAgentModeUI();
  document.getElementById('chat-input')?.focus();
}

function loadAgentConversation(id) {
  // Sidebar mode:'agent' items route here; both agent and chat conversations
  // share the Chat tab now, so load them through the unified loader.
  loadConversation(id);
}

// Drives the Chat composer's 🤖 Agent toggle / ⚡ tier controls from whatever
// agent-mode state the current conversation implies. Called on tab switches,
// when a conversation loads, and whenever the mode toggle flips.
function applyAgentModeUI() {
  const isAgentConv = currentConv()?.mode === 'agent';
  const t = document.getElementById('agent-mode-toggle');
  if (t) t.classList.toggle('active', !!agentModeOn || !!isAgentConv);
  document.getElementById('plan-mode-toggle')?.classList.toggle('active', !!currentConv()?.plan);
  const tierBtn = document.getElementById('agent-tier-btn');
  const tierInd = document.getElementById('agent-tier-indicator');
  const showTier = !!agentModeOn && !!isAgentConv;
  if (tierBtn) { tierBtn.style.display = showTier ? '' : 'none'; tierBtn.textContent = '⚡ ' + agentTier; }
  if (tierInd) { tierInd.style.display = showTier ? '' : 'none'; tierInd.textContent = agentTier; }
  const input = document.getElementById('chat-input');
  if (input) input.placeholder = agentModeOn
    ? 'Describe what you want the agent to do… (Shift+Enter for new line)'
    : 'Ask the AI to build something... (Shift+Enter for new line)';
}

// Plan mode belongs to a chat, so switching chats cannot leave it on unseen.
function setPlanMode(on) {
  if (!currentConv()) newConversation();
  currentConv().plan = !!on;
  saveConvs();
  applyAgentModeUI();
  showToast(on ? '📝 Plan mode on: the agent only looks and proposes.' : 'Plan mode off: the agent can make changes again.');
}

function setAgentMode(on) {
  agentModeOn = !!on;
  if (agentModeOn && (!currentConvId || currentConv()?.mode !== 'agent')) {
    newAgentConversation(); // starts a fresh agent task in the Chat tab
    return;
  }
  applyAgentModeUI();
}

function toggleAgentMode() {
  setAgentMode(!agentModeOn);
}

async function toggleAgentTier() {
  // Cycle: free -> paid -> free
  agentTier = agentTier === 'free' ? 'paid' : 'free';
  const btn = document.getElementById('agent-tier-btn');
  const ind = document.getElementById('agent-tier-indicator');
  if (agentTier === 'paid') {
    btn.textContent = '⚡⚡ frontier';
    btn.style.background = 'var(--danger)';
    btn.style.color = '#fff';
    btn.style.borderColor = 'var(--danger)';
    if (ind) ind.textContent = 'paid · frontier model';
  } else {
    btn.textContent = '⚡ free';
    btn.style.background = '';
    btn.style.color = '';
    btn.style.borderColor = '';
    if (ind) ind.textContent = 'free';
  }
}

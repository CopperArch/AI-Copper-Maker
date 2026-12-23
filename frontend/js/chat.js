// ── Chat ───────────────────────────────────────────────────────────────────────

function renderMessages() {
  const container = document.getElementById('chat-messages');
  const conv = currentConv();
  if (!conv || !conv.messages.length) {
    container.innerHTML = '';
    const empty = document.createElement('div');
    empty.className = 'empty-state'; empty.id = 'empty-state';
    empty.innerHTML = `
      <svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5">
        <path d="M9.813 15.904L9 18.75l-.813-2.846a4.5 4.5 0 00-3.09-3.09L2.25 12l2.846-.813a4.5 4.5 0 003.09-3.09L9 5.25l.813 2.846a4.5 4.5 0 003.09 3.09L15.75 12l-2.846.813a4.5 4.5 0 00-3.09 3.09z"/>
      </svg>
      <h3>AI Copper Maker</h3>
      <p>Your local AI coding assistant. Ask anything about building mobile apps.</p>
      <div class="quick-prompts">
        <div class="quick-prompt" onclick="sendQuick('Build a React Native todo app with local storage')">📱 Todo App</div>
        <div class="quick-prompt" onclick="sendQuick('Create a React Native fitness tracker with charts')">💪 Fitness App</div>
        <div class="quick-prompt" onclick="sendQuick('Build a React Native expense tracker with categories')">💰 Expense Tracker</div>
        <div class="quick-prompt" onclick="sendQuick('Create a React Native social recipe sharing app')">🍳 Recipe App</div>
      </div>
    `;
    container.appendChild(empty);
    return;
  }
  container.innerHTML = renderMessageGroups(conv.messages);
  addCopyButtons(); addBubbleActions();
  container.querySelectorAll('pre code').forEach(el => hljs.highlightElement(el));
  // If this conversation is still streaming in the background, restore its
  // in-progress bubble — sendMessage() only creates one at send time, but
  // switching away and back rebuilds this whole container from conv.messages,
  // which doesn't include the not-yet-committed partial assistant reply.
  const stream = activeStreams.get(conv.id);
  if (stream) insertThinkingBubble(stream.fullText, renderPendingToolRows(conv));
  container.scrollTop = container.scrollHeight;
}

// Shown when the agent hits a `sudo`-prefixed run_command and needs
// elevation to continue (see PENDING_SUDO / /api/sudo/{id} in the backend).
// On Linux/macOS we collect the actual sudo password here. On Windows there
// is nothing for us to collect — UAC renders its own prompt on a secure
// desktop no webpage can read from — so this just asks the human to consent
// to triggering it, no password field. Resolves to the typed password (or
// '' on Windows) on Run, or null if the user closed/denied it.
function requestSudoPassword(command, os) {
  const isWindows = os === 'Windows';
  return new Promise((resolve) => {
    const overlay = document.createElement('div');
    overlay.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.55);display:flex;align-items:center;justify-content:center;z-index:9999';
    overlay.innerHTML = `
      <div style="background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:20px;max-width:440px;width:90%;box-shadow:0 8px 30px rgba(0,0,0,.4)">
        <div style="font-weight:600;margin-bottom:8px;font-size:15px">🔒 The agent wants to run a privileged command</div>
        <div style="font-size:12px;opacity:.8;margin-bottom:10px">${isWindows
          ? 'Click Run and approve the Windows permission (UAC) prompt that appears next — enter your password there if it asks, not here.'
          : 'Enter your sudo password to allow it, or deny it.'}</div>
        <code style="display:block;font-size:11px;background:rgba(127,127,127,.15);padding:8px;border-radius:6px;word-break:break-all;margin-bottom:12px">${escHtml(command)}</code>
        ${isWindows ? '' : `<div class="pw-wrap" style="display:block;margin-bottom:12px">
          <input type="password" id="sudo-pw-input" placeholder="sudo password" autocomplete="off"
            style="padding:8px;box-sizing:border-box;border-radius:6px;border:1px solid var(--border);background:var(--bg,transparent);color:inherit">
          <button type="button" class="pw-toggle-btn" tabindex="-1" onclick="togglePwVisibility('sudo-pw-input', this)">👁</button>
        </div>`}
        <div style="display:flex;gap:8px;justify-content:flex-end">
          <button id="sudo-pw-cancel" class="btn" style="padding:6px 14px">Deny</button>
          <button id="sudo-pw-submit" class="btn primary" style="padding:6px 14px">Run</button>
        </div>
      </div>`;
    document.body.appendChild(overlay);
    const input = overlay.querySelector('#sudo-pw-input');
    const finish = (val) => { overlay.remove(); resolve(val); };
    overlay.querySelector('#sudo-pw-submit').onclick = () => finish(isWindows ? '' : input.value);
    overlay.querySelector('#sudo-pw-cancel').onclick = () => finish(null);
    overlay.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') finish(isWindows ? '' : input.value);
      if (e.key === 'Escape') finish(null);
    });
    setTimeout(() => (input || overlay.querySelector('#sudo-pw-submit')).focus(), 0);
  });
}

// Fire-and-forget: prompts for a password/consent and POSTs the answer.
// Doesn't block the caller's stream-reading loop — the backend just sits
// there awaiting the future until this resolves, so the stream naturally
// stalls until the user responds.
async function handleSudoRequired(data) {
  const password = await requestSudoPassword(data.command, data.os);
  try {
    await fetch(`${API}/api/sudo/${data.request_id}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ password: password || '', cancel: password === null })
    });
  } catch {}
}

// A single tool invocation, rendered Claude-style: one collapsed, inline
// row (icon/name/args preview on one line, monospace, low-key) that expands
// on click to show the full arguments and result — nested inside the
// agent-turn bubble (see renderMessageGroups and runNextTurn's live-streaming
// path) rather than as its own top-level message box. `id`, when given, lets
// the live-streaming path find this exact row again to fill in the result
// once it arrives (see the tool_result handler in runNextTurn).
// Renders a tool result for the collapsed row body. ```diff fences (returned
// by edit_file/write_file) get proper +/-/@@ coloring so file changes read
// like opencode/Claude-Code diffs; everything else is escaped plain text.
function renderToolResultHtml(result, limit = 8000) {
  const full = result || '';
  const text = full.slice(0, limit);
  const parts = text.split(/```diff\n/);
  let html = '';
  parts.forEach((part, i) => {
    if (i === 0) {
      if (part.trim()) html += `<pre><code>${escHtml(part.trim())}</code></pre>`;
      return;
    }
    const endFence = part.indexOf('```');
    const diffBody = endFence === -1 ? part : part.slice(0, endFence);
    const tail = endFence === -1 ? '' : part.slice(endFence + 3);
    html += `<pre class="diff-block"><code>` + diffBody.split('\n').map(line => {
      const cls = line.startsWith('+') ? 'diff-add' : line.startsWith('-') ? 'diff-del'
        : line.startsWith('@@') ? 'diff-hunk' : 'diff-ctx';
      return `<span class="${cls}">${escHtml(line)}</span>`;
    }).join('\n') + `</code></pre>`;
    if (tail.trim()) html += `<pre><code>${escHtml(tail.trim())}</code></pre>`;
  });
  // Only ever cut off pathologically large output (a full file dump, a huge
  // grep) rather than silently hiding it — flag it plainly instead of just
  // stopping mid-output with no indication anything was left out.
  if (full.length > limit) {
    html += `<div class="tool-row-label" style="color:var(--danger)">⚠ truncated — ${(full.length - limit).toLocaleString()} more characters not shown</div>`;
  }
  return html || '<pre><code>(no output)</code></pre>';
}

// todo_write rows render as a live checklist (the agent's plan/progress —
// the same affordance Claude Code's TodoWrite and opencode's task list give).
function renderTodoListHtml(todos) {
  if (!Array.isArray(todos) || !todos.length) return '';
  const icons = { completed: '✓', in_progress: '◐', pending: '○' };
  const done = todos.filter(t => t.status === 'completed').length;
  return `
    <div class="todo-list">
      ${todos.map(t => `
        <div class="todo-item todo-${escHtml(t.status || 'pending')}">
          <span class="todo-icon">${icons[t.status] || '○'}</span>
          <span class="todo-text">${escHtml((t.content || '').slice(0, 160))}</span>
        </div>`).join('')}
      <div class="todo-progress">${done}/${todos.length} done</div>
    </div>`;
}

// Patches a still-open "running…" tool row once its result arrives — used by
// both the Chat and Agent tab streams. Shared so both surfaces render diffs,
// status icons, and todo checklists identically.
function completeToolRow(row, result) {
  if (!row) return;
  const summary = row.querySelector('summary');
  row.querySelectorAll('.tool-row-status, .tool-status-run, .tool-status-ok, .tool-status-err').forEach(el => el.remove());
  if (summary) {
    const failed = /^(error|tool error|refused)/i.test(result || '');
    const span = document.createElement('span');
    span.className = failed ? 'tool-status-err' : 'tool-status-ok';
    span.textContent = failed ? '✗ failed' : '✓';
    summary.appendChild(span);
  }
  // todo_write rows already render their full content (the checklist) from
  // the call arguments — the textual "Task list updated" result adds nothing.
  if (row.classList.contains('tool-row-todo')) return;
  row.querySelector('.tool-row-body')?.insertAdjacentHTML('beforeend',
    `<div class="tool-row-label">Result</div>${renderToolResultHtml(result)}`);
}

function renderToolRow(callMsg, resultMsg, id) {
  const argsPreview = JSON.stringify(callMsg.arguments || {});
  const shortPreview = argsPreview.length > 60 ? argsPreview.slice(0, 60) + '…' : argsPreview;
  const idAttr = id ? ` id="${id}"` : '';
  const isTodo = callMsg.name === 'todo_write';
  let statusHtml;
  if (resultMsg) {
    const r = resultMsg.result || '';
    statusHtml = /^(error|tool error|refused)/i.test(r) ? '<span class="tool-status-err">✗ failed</span>'
      : '<span class="tool-status-ok">✓</span>';
  } else {
    statusHtml = '<span class="tool-status-run">running…</span>';
  }
  if (isTodo) {
    const todos = (callMsg.arguments || {}).todos || [];
    const done = todos.filter(t => t.status === 'completed').length;
    const summary = resultMsg ? `${done}/${todos.length} done` : 'planning…';
    return `
      <details class="tool-row tool-row-todo" open${idAttr}>
        <summary>
          <span class="tool-row-name">📋 plan</span>
          <span class="tool-row-preview">${escHtml(summary)}</span>
          ${statusHtml}
        </summary>
        <div class="tool-row-body">${renderTodoListHtml(todos)}</div>
      </details>`;
  }
  return `
    <details class="tool-row" open${idAttr}>
      <summary>
        <span class="tool-row-name">${escHtml(callMsg.name)}</span>
        <span class="tool-row-preview">${escHtml(shortPreview)}</span>
        ${statusHtml}
      </summary>
      <div class="tool-row-body">
        <div class="tool-row-label">Arguments</div>
        <code>${escHtml(argsPreview)}</code>
        ${resultMsg ? `<div class="tool-row-label">Result</div>${renderToolResultHtml(resultMsg.result)}` : ''}
      </div>
    </details>`;
}

// Groups each agent turn's tool_call/tool_result entries together with the
// narration that follows into one bubble (tool rows first, narration text
// always last/bottom) instead of a separate message row per tool call — a
// saved conversation should read the same way it looked while it happened.
// tool_call is always immediately followed by its own tool_result (see
// _agent_turns in the backend), so they're paired up here into one row.
function renderMessageGroups(messages) {
  const html = [];
  let i = 0;
  while (i < messages.length) {
    const role = messages[i].role;
    if (role === 'tool_call' || role === 'tool_result' || role === 'assistant') {
      let toolsHtml = '', assistantMsg = null, assistantIdx = -1;
      while (i < messages.length && ['tool_call', 'tool_result', 'assistant'].includes(messages[i].role)) {
        if (messages[i].role === 'assistant') {
          assistantMsg = messages[i]; assistantIdx = i; i++;
        } else if (messages[i].role === 'tool_call') {
          const resultMsg = messages[i + 1] && messages[i + 1].role === 'tool_result' ? messages[i + 1] : null;
          toolsHtml += renderToolRow(messages[i], resultMsg);
          i += resultMsg ? 2 : 1;
        } else {
          i++; // stray tool_result with no preceding call — shouldn't happen, skip it
        }
      }
const idxAttr = assistantIdx >= 0 ? ` data-msg-idx="${assistantIdx}"` : '';
       // Shown even for tool-only turns with no narration — addBubbleActions()
       // falls back to the whole bubble's text (tool rows included) when there's
       // no assistant message to resolve via data-msg-idx.
       const bubbleActions = `
         <div class="bubble-actions">
           <button data-action="copy-bubble" title="Copy response">📋 Copy</button>
           <button data-action="download-bubble" title="Download as .md">⬇ Download</button>
         </div>`;
       html.push(`
         <div class="message">
           <div class="avatar ai-av">🤖</div>
           <div class="bubble"${idxAttr}>${bubbleActions}${toolsHtml}<div class="agent-turn-text">${assistantMsg ? renderMarkdown(assistantMsg.content) : ''}</div></div>
         </div>
       `);
    } else {
      html.push(renderMsg(messages[i], i));
      i++;
    }
  }
  return html.join('');
}

function renderMsg(msg, idx) {
  const isUser = msg.role === 'user';
  // Auto-compaction summary (backend _compact_conv): render as an
  // opencode-style context divider, not a fake user bubble.
  if (isUser && typeof msg.content === 'string' && msg.content.startsWith('[Compacted conversation summary')) {
    const body = msg.content.split('\n\n').slice(1).join('\n\n');
    return `
      <div class="compact-notice">
        <span>🗜 context compacted — older turns were summarized to stay within the model's window</span>
        <details><summary>show summary</summary><div>${renderMarkdown(body)}</div></details>
      </div>`;
  }
  // Older saved messages have no displayText/attachments — fall back to the raw content.
  const displayText = isUser && msg.displayText !== undefined ? msg.displayText : msg.content;
  const content = isUser ? escHtml(displayText).replace(/\n/g, '<br>') : renderMarkdown(msg.content);
  const attachmentsHtml = (isUser && msg.attachments && msg.attachments.length)
    ? `<div class="file-attachments" style="padding:0 0 6px">${msg.attachments.map(renderAttachmentPill).join('')}</div>`
    : '';
  // data-msg-idx lets addCopyButtons() offer an Edit button on assistant code
  // blocks (it maps a rendered <pre> back to conv.messages[idx] so edits can
  // be written back into the stored conversation) and lets addBubbleActions()
  // resolve the source message for Copy/Download on every bubble, user or AI.
const idxAttr = ` data-msg-idx="${idx}"`;
   const bubbleActions = `
     <div class="bubble-actions">
       <button data-action="copy-bubble" title="Copy message">📋 Copy</button>
       <button data-action="download-bubble" title="Download as .md">⬇ Download</button>
     </div>`;
   return `
     <div class="message ${isUser ? 'user' : ''}">
       <div class="avatar ${isUser ? 'user-av' : 'ai-av'}">${isUser ? '👻' : '🤖'}</div>
       <div class="bubble"${idxAttr}>${bubbleActions}${attachmentsHtml}${content}</div>
     </div>
   `;
}

function renderAttachmentPill(f) {
  const icon = f.type === 'text' ? '📄' : '📎';
  const sizeLabel = f.size < 1024 ? `${f.size} B` : `${(f.size / 1024).toFixed(1)} KB`;
  return `<span class="file-pill">${icon} ${escHtml(f.filename)} <span style="color:var(--muted);font-size:11px">(${sizeLabel})</span></span>`;
}

function addCopyButtons() {
  document.querySelectorAll('.bubble pre').forEach(pre => {
    if (pre.querySelector('.pre-actions')) return;
    const bubble = pre.closest('.bubble');
    // Edit only makes sense for fences inside the assistant's own narration
    // (.agent-turn-text, which is exactly conv.messages[msgIdx].content) — a
    // tool-row's result <pre> lives in the same bubble now but came from a
    // completely different string, so counting it here would throw off which
    // fence replaceNthCodeBlock() finds and rewrites for a narration edit.
    const textEl = bubble?.querySelector('.agent-turn-text');
    const inNarration = !textEl || textEl.contains(pre);
    const msgIdx = inNarration ? bubble?.dataset.msgIdx : undefined;
    const blockIdx = inNarration ? Array.from((textEl || bubble).querySelectorAll('pre')).indexOf(pre) : -1;

    const actions = document.createElement('div');
    actions.className = 'pre-actions';

    const copyBtn = document.createElement('button');
    copyBtn.textContent = 'Copy';
    copyBtn.onclick = () => {
      navigator.clipboard.writeText(pre.querySelector('code')?.textContent || '');
      copyBtn.textContent = 'Copied!';
      setTimeout(() => copyBtn.textContent = 'Copy', 2000);
    };
    actions.appendChild(copyBtn);

    // Edit only makes sense once a message is actually saved to conv.messages
    // (data-msg-idx is set) — a still-streaming bubble has nothing to write
    // edits back into yet.
    if (msgIdx !== undefined) {
      const editBtn = document.createElement('button');
      editBtn.textContent = 'Edit';
      editBtn.onclick = () => openCodeEditor(pre, parseInt(msgIdx, 10), blockIdx);
      actions.appendChild(editBtn);
    }

pre.style.position = 'relative';
     pre.appendChild(actions);
   });
 }

 function addBubbleActions() {
   document.querySelectorAll('.message .bubble').forEach(bubble => {
     const copyBtn = bubble.querySelector('[data-action="copy-bubble"]');
     const downloadBtn = bubble.querySelector('[data-action="download-bubble"]');
     if (!copyBtn && !downloadBtn) return;
     const msgIdx = bubble.dataset.msgIdx;
     const conv = currentConv();
     const msg = msgIdx !== undefined ? conv?.messages[parseInt(msgIdx, 10)] : null;
     // User messages: prefer the same displayText renderMsg() shows (raw typed
     // text, without attachment file contents appended) over the full content.
     const text = (msg?.role === 'user' ? (msg.displayText ?? msg.content) : msg?.content)
       || bubble.querySelector('.agent-turn-text')?.textContent
       || bubble.textContent.replace(/📋 Copy|⬇ Download/g, '').trim();

     if (copyBtn) {
       copyBtn.onclick = e => {
         e.stopPropagation();
         navigator.clipboard.writeText(text).then(() => {
           copyBtn.textContent = '✅ Copied';
           setTimeout(() => copyBtn.textContent = '📋 Copy', 1500);
         }).catch(() => alert('Could not copy to clipboard.'));
       };
     }
     if (downloadBtn) {
       downloadBtn.onclick = e => {
         e.stopPropagation();
         const blob = new Blob([text], { type: 'text/markdown' });
         const url = URL.createObjectURL(blob);
         const a = document.createElement('a');
         a.href = url;
         a.download = `response-${msgIdx !== undefined ? msgIdx : Date.now()}.md`;
         document.body.appendChild(a); a.click(); a.remove();
         URL.revokeObjectURL(url);
       };
     }
   });
 }

function sendQuick(text) {
  if (!currentConvId) newConversation();
  document.getElementById('chat-input').value = text;
  sendMessage();
}

function stopStreaming() {
  // Stops whichever conversation is currently being viewed — not necessarily
  // the only one streaming, since other chats may be running in the background.
  const stream = activeStreams.get(currentConvId);
  if (stream && stream.abortController) stream.abortController.abort();
}

// convId -> queue of not-yet-sent user turns (plain message-content strings).
// A turn is pushed here (and shown in the transcript) the moment it's typed,
// but only merged into the agent's own history in runNextTurn() right before
// it's actually sent — agentHistory gets wholesale-replaced with the
// server's copy when an in-flight turn finishes, which would silently drop
// anything merged in earlier while that turn was still streaming.
let turnQueues = new Map();

function updateQueueIndicator(convId) {
  if (currentConvId !== convId) return;
  const el = document.getElementById('queue-indicator');
  if (!el) return;
  const n = (turnQueues.get(convId) || []).length;
  el.textContent = n ? `· ${n} queued` : '';
}

// Single source of truth for the small status label next to the chat input —
// "Ready" (yellow) when idle, "Thinking…" (red) while a turn is streaming.
// Previously this element only ever got overwritten with a live token count
// while streaming and nothing ever set it back afterward, so it stayed stuck
// showing a stale count forever with no visible "idle/done" state at all.
function setChatStatus(convId, thinking) {
  if (currentConvId !== convId) return;
  const el = document.getElementById('token-count');
  if (!el) return;
  el.textContent = thinking ? 'Thinking…' : 'Ready';
  el.classList.toggle('token-count-thinking', thinking);
  el.classList.toggle('token-count-ready', !thinking);
}

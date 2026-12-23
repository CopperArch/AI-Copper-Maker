// ── Sending ────────────────────────────────────────────────────────────────────

// Clears the draft — the typed text and any not-yet-sent file attachments —
// without touching the conversation itself. Mirrors the same reset
// sendMessage() does on a successful send (value/height/slash-popup), plus
// pendingFiles/file-attachments since those are part of the same draft.
function clearChatInput() {
  const input = document.getElementById('chat-input');
  input.value = '';
  input.style.height = 'auto';
  closeSlashPopup();
  if (pendingFiles.length) {
    pendingFiles = [];
    const attachEl = document.getElementById('file-attachments');
    attachEl.innerHTML = '';
    attachEl.style.display = 'none';
  }
  input.focus();
}

function sendMessage() {
  const input = document.getElementById('chat-input');
  const text = input.value.trim();
  if (maybeInterceptSlash(text)) {
    input.value = '';
    input.style.height = 'auto';
    closeSlashPopup();
    return;
  }
  if (!currentConvId) newConversation();
  // Captured once — this whole function tracks ITS conversation from here on,
  // even if the user switches to (or starts) a different chat while this one
  // is still streaming. Never rely on the (mutable) currentConvId global below.
  const convId = currentConvId;
  if (!text) return;

  const model = document.getElementById('model-select').value;
  if (!model) { alert('Please select a model first'); return; }
  if (!modelReady(model)) return;
  const game = pendingFiles.length ? '' : gameAskedFor(text);
  if (game) { input.value = ''; recreateGame(game); return; }

  const conv = conversations.find(c => c.id === convId);

  let messageContent = text;
  let attachmentsMeta = [];
  if (pendingFiles.length) {
    const MAX_FILE_CONTENT_CHARS = 20000; // one huge file shouldn't blow up the whole prompt
    const fileContext = pendingFiles.map(f => {
      if (f.type === 'text') {
        const truncated = f.content.length > MAX_FILE_CONTENT_CHARS;
        const content = truncated ? f.content.slice(0, MAX_FILE_CONTENT_CHARS) : f.content;
        const note = truncated ? `\n[... truncated, ${f.content.length.toLocaleString()} chars total]` : '';
        return `[Attached file: ${f.filename}]\n\`\`\`\n${content}${note}\n\`\`\``;
      }
      return `[Attached file: ${f.filename}] (${f.type}, ${f.size} bytes)`;
    }).join('\n\n');
    messageContent = `${fileContext}\n\n${text}`;
    attachmentsMeta = pendingFiles.map(f => ({ filename: f.filename, type: f.type, size: f.size }));
    pendingFiles = [];
    if (currentConvId === convId) {
      document.getElementById('file-attachments').innerHTML = '';
      document.getElementById('file-attachments').style.display = 'none';
    }
  }

  // displayText/attachments drive the chat-bubble preview; content (with the
  // full file text inlined) is what actually gets sent to the model.
  conv.messages.push({ role: 'user', content: messageContent, displayText: text, attachments: attachmentsMeta });
  if (conv.title === 'New Chat' || conv.title === 'New agent task') { conv.title = text.slice(0, 40); conv.titleIsDefault = true; }
  saveConvs();
  renderConvList();

  if (currentConvId === convId) {
    input.value = '';
    input.style.height = 'auto';
    document.getElementById('empty-state')?.remove();
    renderMessages();
  }

  if (!turnQueues.has(convId)) turnQueues.set(convId, []);
  turnQueues.get(convId).push(messageContent);
  updateQueueIndicator(convId);

  runNextTurn(convId);
}

async function runNextTurn(convId) {
  // Something's already streaming for this conversation — it drains the
  // queue itself (see the bottom of this function) once it finishes.
  if (activeStreams.has(convId)) return;
  const queue = turnQueues.get(convId);
  if (!queue || !queue.length) return;
  const conv = conversations.find(c => c.id === convId);
  if (!conv) { turnQueues.delete(convId); return; } // conversation was deleted while this turn waited

  const messageContent = queue.shift();
  updateQueueIndicator(convId);

  const viewingThis = () => currentConvId === convId;
  const model = document.getElementById('model-select').value;

  ensureAgentHistory(conv).push({ role: 'user', content: messageContent });

  // Snapshot before the turn so checkForNewAutoSkills (scheduled on 'done')
  // can tell a genuinely new auto-learned skill apart from pre-existing ones.
  const autoSkillBaseline = await snapshotAutoSkills();

  const streamState = { abortController: new AbortController(), fullText: '', tokenCount: 0 };
  activeStreams.set(convId, streamState);
  renderConvList(); // shows the streaming dot next to this chat right away

  // Renders the streaming bubble for `convId` if (and only if) it's the
  // conversation currently on screen — every DOM touch below goes through
  // this so a background chat's tokens never bleed into whatever the user
  // has switched to looking at. Re-queried every call rather than closed
  // over once, since renderMessages()/loadConversation() recreate the DOM
  // node whenever the user navigates away from and back to this chat.
  function bubbleIfViewing() {
    if (!viewingThis()) return null;
    const think = document.getElementById('thinking-msg');
    return think ? think.querySelector('.bubble') : null;
  }
  // The narration part specifically — always the last child of the bubble
  // (tool rows get inserted before it, never after), so whatever's being
  // typed stays visually pinned to the bottom of the reply the whole turn.
  function textElIfViewing() {
    if (!viewingThis()) return null;
    const think = document.getElementById('thinking-msg');
    return think ? think.querySelector('.agent-turn-text') : null;
  }

  if (viewingThis()) {
    setStreamingUI(true);
    setChatStatus(convId, true);
    insertThinkingBubble(streamState.fullText);
  }

  let pendingToolRowId = null; // set on tool_call, consumed by the tool_result that (per the backend) always immediately follows it
  let receivedTerminalEvent = false; // set by 'done'/'error' — tells the empty-fullText case apart from a stream that just died mid-turn
  let wasAborted = false; // user clicked Stop
  let turnError = ''; // the agent retries after some errors, so only the last word counts
  let renderPending = false;
  function flushRender() {
    renderPending = false;
    const textEl = textElIfViewing();
    if (!textEl) return;
    textEl.innerHTML = streamState.fullText ? renderMarkdown(streamState.fullText) : '<div class="thinking"><span></span><span></span><span></span></div>';
    addCopyButtons(); addBubbleActions();
    const container = document.getElementById('chat-messages');
    container.scrollTop = container.scrollHeight;
  }
  function scheduleRender() {
    if (!renderPending) {
      renderPending = true;
      setTimeout(flushRender, 80);
    }
  }

  try {
    const system = document.getElementById('system-prompt').value;
    let cleanMessages = ensureAgentHistory(conv).filter((m, i, arr) => {
      if (m.role === 'user' && i < arr.length - 1 && arr[i + 1].role === 'user') return false;
      return true;
    });
    // Truncate to last MAX_HISTORY_MESSAGES to prevent OOM on long conversations
    if (cleanMessages.length > MAX_HISTORY_MESSAGES) {
      cleanMessages = cleanMessages.slice(-MAX_HISTORY_MESSAGES);
    }

    // Chat now runs the same real tool-executing agent loop as Agent mode
    // (/api/agent) instead of a talk-only endpoint — so asking it to fix,
    // install, or write something actually does it instead of just
    // describing what it would do.
    const res = await fetch(`${API}/api/agent`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, message: messageContent, conversation: cleanMessages, system, session_id: conv.id, tier: (conv.mode === 'agent' ? agentTier : 'free'), plan: !!conv.plan }),
      signal: streamState.abortController.signal
    });

    for await (const data of readNdjson(res)) {
      if (data.type === 'token') {
        turnError = '';
        streamState.fullText += data.content;
        streamState.tokenCount++;
        if (viewingThis()) document.getElementById('turn-token-count').textContent = `${streamState.tokenCount} tokens Used On Question`;
        scheduleRender();
      } else if (data.type === 'tool_call') {
        // That turn's whole "response so far" was just the tool-call fence,
        // not real narration for the user — don't leave it flashed in the
        // bubble; show it waiting on the tool instead. The row goes in
        // *before* the narration element (never after), so whatever gets
        // typed next stays pinned to the bottom of the bubble.
        streamState.fullText = '';
        conv.messages.push({ role: 'tool_call', name: data.name, arguments: data.arguments });
        if (viewingThis()) {
          const textEl = textElIfViewing();
          if (textEl) {
            pendingToolRowId = 'tool-row-' + Math.random().toString(36).slice(2);
            textEl.insertAdjacentHTML('beforebegin', renderToolRow({ name: data.name, arguments: data.arguments }, null, pendingToolRowId));
            textEl.innerHTML = '<div class="thinking"><span></span><span></span><span></span></div>';
          }
          document.getElementById('chat-messages').scrollTop = document.getElementById('chat-messages').scrollHeight;
        }
      } else if (data.type === 'tool_result') {
        conv.messages.push({ role: 'tool_result', name: data.name, result: data.result });
        if (viewingThis()) {
          // Patches the same collapsed row tool_call just inserted, rather
          // than adding a separate box — always immediately follows it (see
          // _agent_turns in the backend), so pendingToolRowId still points at it.
          const row = pendingToolRowId ? document.getElementById(pendingToolRowId) : null;
           if (row) {
             completeToolRow(row, data.result);
           }
           pendingToolRowId = null;
           document.getElementById('chat-messages').scrollTop = document.getElementById('chat-messages').scrollHeight;
        }
      } else if (data.type === 'sudo_required') {
        if (viewingThis()) {
          const textEl = textElIfViewing();
          if (textEl) textEl.insertAdjacentHTML('beforebegin', `
            <div class="tool-row" style="padding:6px 10px;display:flex;align-items:center;gap:6px;font-family:'JetBrains Mono','Fira Code',monospace;color:var(--muted)">
              🔒 Waiting for your sudo password to run: <code>${escHtml(data.command)}</code>
            </div>`);
          document.getElementById('chat-messages').scrollTop = document.getElementById('chat-messages').scrollHeight;
        }
        handleSudoRequired(data);
      } else if (data.type === 'done') {
        receivedTerminalEvent = true;
        turnError = '';
        streamState.fullText = data.content;
        if (data.conversation) conv.agentHistory = data.conversation;
        // The backend's fire-and-forget skill distillation runs after this
        // event; checkForNewAutoSkills waits a few seconds so it can land,
        // then toasts if the session taught the agent something reusable.
        checkForNewAutoSkills(autoSkillBaseline);
        maybeAutoTitle(convId);
        // Ollama's final chunk carries real token counts — prompt_eval_count
        // is how much context this turn actually used, eval_count is what
        // it generated. Together that's the conversation's current context
        // size, far more accurate than counting streamed chunks. The
        // running weekly/monthly total is real usage regardless of which
        // chat is on screen right now, so it always counts; the visible
        // context-usage bar only updates if this is the chat being viewed.
        if (data.usage) {
          const totalTokens = data.usage.prompt_eval_count + (data.usage.eval_count || 0);
          addToWeeklyTokenUsage(totalTokens);
          if (viewingThis()) updateTokenUsageDisplay(totalTokens, model);
          // Paid models: show the estimated cost of this turn plus the
          // running budget meter right after the token count.
          updateCostDisplay(data.usage);
        }
      } else if (data.type === 'error') {
        receivedTerminalEvent = true;
        turnError = data.content;
        const textEl = textElIfViewing();
        if (textEl) textEl.textContent = 'Error: ' + turnError;
        if (data.conversation) conv.agentHistory = data.conversation;
      }
    }
  } catch (err) {
    if (err.name === 'AbortError') {
      wasAborted = true;
    } else {
      receivedTerminalEvent = true; // a definite (if unhappy) end state, not a silent dropped connection
      turnError = err.message;
    }
  }

  // Final render with syntax highlighting (done once, not on every chunk)
  if (streamState.fullText) {
    conv.messages.push({ role: 'assistant', content: streamState.fullText });
    const extractedProject = extractProjectFilesFromText(streamState.fullText);
    if (extractedProject) {
      captureCodeProject(convId, conv.title, extractedProject.language, extractedProject.files);
    }
    const bubbleEl = bubbleIfViewing();
    const textEl = textElIfViewing();
    if (bubbleEl && textEl) {
      // Set before addCopyButtons() so the Edit button can resolve this message
      // index right away, without needing a full renderMessages() re-render.
      bubbleEl.dataset.msgIdx = conv.messages.length - 1;
      textEl.innerHTML = renderMarkdown(streamState.fullText);
      addCopyButtons(); addBubbleActions();
      bubbleEl.querySelectorAll('pre code').forEach(el => hljs.highlightElement(el));
      document.getElementById('chat-messages').scrollTop = document.getElementById('chat-messages').scrollHeight;
    }
    if (turnError && textEl) textEl.insertAdjacentHTML('beforeend', `<p>Error: ${escHtml(turnError)}</p>`);
  } else {
    const textEl = textElIfViewing();
    if (textEl) {
      if (wasAborted) {
        textEl.textContent = 'Stopped.';
      } else if (turnError) {
        textEl.textContent = 'Error: ' + turnError;
      } else if (receivedTerminalEvent) {
        // The turn ended right after a tool call with no further narration —
        // drop the now-stale "thinking" dots instead of leaving them bouncing
        // forever with nothing left to ever replace them.
        textEl.remove();
      } else {
        // The stream ended without ever reaching a 'done'/'error' event — a
        // dropped connection or backend crash mid-turn, not a normal finish.
        // Leaving the dots bouncing here would look identical to "still
        // working" forever, which is exactly the confusing state to avoid.
        textEl.innerHTML = 'Error: the connection ended before a response was received. Check that the backend is still running, then try again.';
      }
    }
  }

  saveConvs(); // also after Stop or an error: the question and tool results count
  activeStreams.delete(convId);
  renderConvList();
  if (viewingThis()) {
    const think = document.getElementById('thinking-msg');
    if (think) think.id = '';
    setStreamingUI(false);
    setChatStatus(convId, false);
  }

  runNextTurn(convId); // pick up whatever was typed/queued while this turn was in flight
}

// Shows/hides the stop button and activity bar for whichever conversation is
// currently on screen — called both from runNextTurn() (for the chat that's
// actually running) and from loadConversation() (so switching into a chat
// that's streaming in the background immediately reflects that, and
// switching into an idle one immediately looks idle). Send stays visible
// throughout so another message can always be typed and queued.
function setStreamingUI(streaming) {
  document.getElementById('stop-btn').style.display = streaming ? '' : 'none';
  document.getElementById('chat-activity-bar').classList.toggle('active', streaming);
}

function insertThinkingBubble(existingText, toolsHtml) {
  const container = document.getElementById('chat-messages');
  const thinkDiv = document.createElement('div');
  thinkDiv.className = 'message';
  thinkDiv.id = 'thinking-msg';
  thinkDiv.innerHTML = `
    <div class="avatar ai-av">🤖</div>
    <div class="bubble">${toolsHtml || ''}<div class="agent-turn-text">${existingText ? renderMarkdown(existingText) : '<div class="thinking"><span></span><span></span><span></span></div>'}</div></div>
  `;
  container.appendChild(thinkDiv);
  container.scrollTop = container.scrollHeight;
}

// Tool rows already pushed to conv.messages for the turn currently in
// flight (the assistant narration itself isn't pushed until the turn
// finishes) — rebuilt the same paired way renderMessageGroups does, so
// reattaching the streaming bubble after navigating away and back mid-turn
// still shows whatever tool calls already ran.
function renderPendingToolRows(conv) {
  const msgs = conv.messages;
  let start = msgs.length;
  while (start > 0 && (msgs[start - 1].role === 'tool_call' || msgs[start - 1].role === 'tool_result')) start--;
  const trailing = msgs.slice(start);
  let html = '';
  for (let i = 0; i < trailing.length; i++) {
    if (trailing[i].role !== 'tool_call') continue;
    const resultMsg = trailing[i + 1] && trailing[i + 1].role === 'tool_result' ? trailing[i + 1] : null;
    html += renderToolRow(trailing[i], resultMsg);
    if (resultMsg) i++;
  }
  return html;
}

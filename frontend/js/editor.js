// ── Code Editor Panel (CodeMirror 6) ─────────────────────────────────────────────

let editorView = null;
let editorTarget = null; // { preEl, msgIdx, blockIdx }

function ensureCodeMirrorReady() {
  return new Promise(resolve => {
    if (window.__CM) return resolve();
    window.addEventListener('codemirror-ready', () => resolve(), { once: true });
  });
}

async function openCodeEditor(preEl, msgIdx, blockIdx) {
  await ensureCodeMirrorReady();
  const codeEl = preEl.querySelector('code');
  const code = codeEl?.textContent || '';
  const langClass = [...(codeEl?.classList || [])].find(c => c.startsWith('language-'));
  const lang = langClass ? langClass.replace('language-', '') : '';

  const { EditorView, basicSetup, javascript, python, markdown, oneDark } = window.__CM;
  const extensions = [basicSetup, oneDark, EditorView.lineWrapping];
  if (['js', 'javascript', 'jsx', 'ts', 'tsx', 'typescript'].includes(lang)) extensions.push(javascript());
  else if (['py', 'python'].includes(lang)) extensions.push(python());
  else if (['md', 'markdown'].includes(lang)) extensions.push(markdown());

  const body = document.getElementById('edit-panel-body');
  body.innerHTML = '';
  if (editorView) editorView.destroy();
  editorView = new EditorView({ doc: code, extensions, parent: body });

  // Recording which conversation this belongs to lets applyCodeEdit() detect
  // if the user switched conversations while the panel was open — msgIdx
  // alone isn't safe to reuse against a different conversation's messages.
  editorTarget = { preEl, msgIdx, blockIdx, convId: currentConvId };
  document.getElementById('edit-panel-lang').textContent = lang || 'plain text';
  document.getElementById('edit-panel-status').textContent = '';
  document.getElementById('edit-panel').classList.add('open');
}

function closeCodeEditor() {
  document.getElementById('edit-panel').classList.remove('open');
}

function copyCodeEdit() {
  if (!editorView) return;
  navigator.clipboard.writeText(editorView.state.doc.toString());
  const status = document.getElementById('edit-panel-status');
  status.textContent = 'Copied!';
  setTimeout(() => status.textContent = '', 1500);
}

// Fenced code blocks appear in the same order in the markdown source as the
// rendered <pre> elements, so the block's ordinal position is enough to find
// and replace it back in the stored message content without a full parser.
function replaceNthCodeBlock(markdownText, index, newCode) {
  let count = -1;
  return markdownText.replace(/```[a-zA-Z0-9_+-]*\n[\s\S]*?```/g, (match) => {
    count++;
    if (count !== index) return match;
    const firstNewline = match.indexOf('\n');
    const fenceHeader = match.slice(0, firstNewline + 1);
    const codeWithNewline = newCode.endsWith('\n') ? newCode : newCode + '\n';
    return fenceHeader + codeWithNewline + '```';
  });
}

function applyCodeEdit() {
  if (!editorView || !editorTarget) return;
  const newCode = editorView.state.doc.toString();
  const { preEl, msgIdx, blockIdx, convId } = editorTarget;

  if (convId !== currentConvId) {
    document.getElementById('edit-panel-status').textContent = "Can't apply — you switched conversations. Reopen this code block to edit it.";
    return;
  }

  const codeEl = preEl.querySelector('code');
  if (codeEl) {
    codeEl.textContent = newCode;
    codeEl.className = codeEl.className.replace(/\bhljs\b/g, '').trim();
    hljs.highlightElement(codeEl);
  }

  const conv = currentConv();
  if (conv && conv.messages[msgIdx]) {
    conv.messages[msgIdx].content = replaceNthCodeBlock(conv.messages[msgIdx].content, blockIdx, newCode);
    saveConvs();
  }

  const status = document.getElementById('edit-panel-status');
  status.textContent = '✓ Applied';
  setTimeout(() => status.textContent = '', 1500);
}

// ── Code Runner ─────────────────────────────────────────────────────────────────

async function runCode() {
  const code = document.getElementById('runner-code').value.trim();
  if (!code) return;

  const lang = document.getElementById('runner-lang').value;
  const output = document.getElementById('runner-output');
  const status = document.getElementById('runner-status');
  const btn = document.getElementById('run-btn');

  btn.disabled = true;
  btn.textContent = 'Running...';
  output.innerHTML = '';
  status.textContent = 'Running…';

  try {
    const res = await fetch(`${API}/api/execute`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ language: lang, code })
    });

    if (!res.ok) {
      const err = await res.json();
      output.innerHTML = `<span class="stderr">Error: ${escHtml(err.detail || 'Request failed')}</span>`;
      status.textContent = 'Failed to start.';
      return;
    }

    for await (const data of readNdjson(res)) {
      if (data.type === 'stdout') {
        output.innerHTML += `<span class="stdout">${escHtml(data.text)}</span>`;
      } else if (data.type === 'stderr') {
        output.innerHTML += `<span class="stderr">${escHtml(data.text)}</span>`;
      } else if (data.type === 'exit') {
        output.innerHTML += `<div class="exit">⏹ Process exited with code ${data.code}</div>`;
        status.textContent = data.code === 0 ? '✓ Finished' : `✗ Exited with code ${data.code}`;
      } else if (data.type === 'error') {
        output.innerHTML += `<span class="stderr">${escHtml(data.text)}</span>`;
        status.textContent = '✗ Error';
      }
      output.scrollTop = output.scrollHeight;
    }
  } catch (err) {
    output.innerHTML = `<span class="stderr">Connection error: ${escHtml(err.message)}</span>`;
    status.textContent = '✗ Connection error';
  }

  btn.disabled = false;
  btn.textContent = '▶ Run';
}

// ── Code Projects (Chat → Projects tab) ──────────────────────────────────────────
// Auto-capture: every assistant turn in Chat that contains code gets parsed
// and upserted into a project keyed by the conversation it came from, so an
// evolving back-and-forth keeps updating one project instead of spawning a
// new one per message. Manual actions (execute/bugs/improve/features/
// suggest/save/delete) all live in the Projects tab itself.

const CP_LANG_MAP = {
  python: 'python', py: 'python',
  javascript: 'javascript', js: 'javascript',
  c: 'c',
  cpp: 'cpp', 'c++': 'cpp',
  rust: 'rust', rs: 'rust',
  go: 'go', golang: 'go',
  csharp: 'csharp', 'c#': 'csharp', cs: 'csharp',
  sql: 'sql',
};
const CP_EXT_MAP = {
  python: 'py', javascript: 'js', c: 'c', cpp: 'cpp', rust: 'rs', go: 'go',
  csharp: 'cs', sql: 'sql', java: 'java', kotlin: 'kt', html: 'html',
  css: 'css', typescript: 'ts', ts: 'ts', jsx: 'jsx', tsx: 'tsx',
  bash: 'sh', sh: 'sh', json: 'json',
};

// Pulls files out of an assistant reply: prefers the === FILE: === scaffold
// format (full multi-file outputs), else falls back to plain fenced code
// blocks. Returns null if nothing worth tracking as a project was found —
// a stray one-line shell example shouldn't create a project entry.
function extractProjectFilesFromText(text) {
  const fileBlockRe = /===\s*FILE:\s*(.+?)\s*===\n([\s\S]*?)===\s*END FILE\s*===/g;
  let m, files = [];
  while ((m = fileBlockRe.exec(text))) {
    files.push({ path: m[1].trim(), content: m[2].trim() + '\n' });
  }
  if (files.length) return { files, language: 'multi' };

  const fenceRe = /```([a-zA-Z0-9+#]*)\n([\s\S]*?)```/g;
  const blocks = [];
  while ((m = fenceRe.exec(text))) {
    const lang = (m[1] || '').toLowerCase();
    const code = m[2];
    if (code.trim().split('\n').length < 2 && code.trim().length < 40) continue; // skip trivial one-liners
    blocks.push({ lang, code });
  }
  if (!blocks.length) return null;

  files = blocks.map((b, i) => {
    const norm = CP_LANG_MAP[b.lang] || b.lang;
    const ext = CP_EXT_MAP[norm] || CP_EXT_MAP[b.lang] || 'txt';
    return { path: blocks.length > 1 ? `file${i + 1}.${ext}` : `main.${ext}`, content: b.code.trim() + '\n' };
  });
  const language = CP_LANG_MAP[blocks[0].lang] || blocks[0].lang || '';
  return { files, language };
}

// Best-effort — losing an auto-capture shouldn't interrupt the chat it came from.
async function captureCodeProject(conversationId, name, language, files) {
  try {
    await fetch(`${API}/api/code-projects/capture`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ conversation_id: conversationId, name, language, files }),
    });
  } catch {}
}

function toggleSystemPrompt() {
  const box = document.getElementById('system-prompt-box');
  box.style.display = box.style.display === 'block' ? 'none' : 'block';
}

function escHtml(s) {
  return String(s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

// A value as a JavaScript string inside an onclick="..." attribute. escHtml
// alone isn't enough: quotes and the backslashes in Windows paths break it.
function jsArg(value) {
  return escHtml(JSON.stringify(String(value)));
}

marked.setOptions({ breaks: true });

// Sanitize before inserting model/AI output as HTML — marked() passes raw
// HTML in the source straight through, and that source can come from the
// model itself (which can be steered by web search results or file content).
function renderMarkdown(text) {
  return DOMPurify.sanitize(marked.parse(text));
}

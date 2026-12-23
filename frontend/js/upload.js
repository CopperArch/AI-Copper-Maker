// ── Drag & Drop File Upload ───────────────────────────────────────────────────

let pendingFiles = [];

document.addEventListener('DOMContentLoaded', () => {
  const chatMessages = document.getElementById('chat-messages');
  const chatInputArea = document.querySelector('.chat-input-area');

  [chatMessages, chatInputArea].forEach(el => {
    if (!el) return;
    el.addEventListener('dragover', e => {
      e.preventDefault();
      el.classList.add('drag-over');
    });
    el.addEventListener('dragleave', () => {
      el.classList.remove('drag-over');
    });
    el.addEventListener('drop', async e => {
      e.preventDefault();
      el.classList.remove('drag-over');
      const items = e.dataTransfer.items;
      if (items && items.length && items[0].webkitGetAsEntry) {
        // Folder-aware path: walk any dropped directories recursively.
        // Falls back to the flat list below if the browser doesn't support it.
        const entries = Array.from(items).map(it => it.webkitGetAsEntry()).filter(Boolean);
        if (entries.length) {
          const { files, truncated } = await collectFilesFromEntries(entries);
          await maybeConfirmAndUpload(files, truncated);
          return;
        }
      }
      const files = Array.from(e.dataTransfer.files).map(f => ({ file: f, relativePath: f.name }));
      await maybeConfirmAndUpload(files, false);
    });
  });
});

// Directories almost never worth attaching as chat context — a real project
// folder can otherwise explode into hundreds of build-output/vendored files
// (bin/obj, node_modules, .git...) from a single drop.
const DROP_NOISE_DIRS = new Set([
  '.git', '.github', '.vs', '.vscode', 'node_modules', 'bin', 'obj',
  'venv', '.venv', '__pycache__', 'dist', 'build', 'target', 'packages',
  '.idea', '.gradle', 'vendor', '.next', '.nuxt'
]);
// Extensions that are essentially never useful as text context for the model.
const DROP_SKIP_EXTS = new Set([
  '.dll', '.exe', '.pdb', '.obj', '.o', '.so', '.dylib', '.bin', '.class',
  '.png', '.jpg', '.jpeg', '.gif', '.ico', '.bmp', '.webp',
  '.zip', '.tar', '.gz', '.7z', '.rar', '.pyc', '.suo', '.user'
]);
const MAX_DROPPED_FILES = 40;

// Recursively walks dropped FileSystemEntry objects (files and folders) into
// a flat list of {file, relativePath}, pruning noise directories/extensions
// and capping the total count. Browsers cap how many entries a single
// directoryReader.readEntries() call returns, so it must be called
// repeatedly until it comes back empty.
function collectFilesFromEntries(entries) {
  const results = [];
  let truncated = false;

  function readEntry(entry, prefix) {
    return new Promise(resolve => {
      if (results.length >= MAX_DROPPED_FILES) { truncated = true; resolve(); return; }
      if (entry.isFile) {
        const dot = entry.name.lastIndexOf('.');
        const ext = dot === -1 ? '' : entry.name.slice(dot).toLowerCase();
        if (DROP_SKIP_EXTS.has(ext)) { resolve(); return; }
        entry.file(file => {
          if (results.length < MAX_DROPPED_FILES) {
            results.push({ file, relativePath: prefix + entry.name });
          } else {
            truncated = true;
          }
          resolve();
        }, () => resolve());
      } else if (entry.isDirectory) {
        if (DROP_NOISE_DIRS.has(entry.name)) { resolve(); return; }
        const reader = entry.createReader();
        const childPromises = [];
        function readBatch() {
          if (results.length >= MAX_DROPPED_FILES) { truncated = true; resolve(); return; }
          reader.readEntries(async batch => {
            if (!batch.length) {
              await Promise.all(childPromises);
              resolve();
              return;
            }
            for (const child of batch) {
              childPromises.push(readEntry(child, prefix + entry.name + '/'));
            }
            readBatch();
          }, () => resolve());
        }
        readBatch();
      } else {
        resolve();
      }
    });
  }
  return Promise.all(entries.map(e => readEntry(e, ''))).then(() => ({ files: results, truncated }));
}

// Large drops are easy to trigger by accident (a whole project folder) and
// can overwhelm the model with irrelevant context — confirm before attaching
// more than a handful of files.
async function maybeConfirmAndUpload(files, truncated) {
  if (!files.length) return;
  if (files.length > 15) {
    const msg = `This will attach ${files.length} file(s)${truncated ? ` (capped at ${MAX_DROPPED_FILES})` : ''} as context — that's a lot for the model to take in at once. Continue?`;
    if (!confirm(msg)) return;
  } else if (truncated) {
    alert(`Only the first ${MAX_DROPPED_FILES} files were attached.`);
  }
  handleFilesDropped(files);
}

async function handleFilesDropped(items) {
  for (const { file, relativePath } of items) {
    const formData = new FormData();
    formData.append('file', file, relativePath);

    try {
      const res = await fetch(`${API}/api/upload`, {
        method: 'POST',
        body: formData
      });
      const data = await res.json();
      for (const f of data.uploaded) {
        pendingFiles.push(f);
        addFilePill(f);
      }
    } catch (err) {
      console.error('Upload error:', err);
    }
  }
}

function addFilePill(file) {
  const container = document.getElementById('file-attachments');
  container.style.display = 'flex';
  const pill = document.createElement('span');
  pill.className = 'file-pill';
  pill.dataset.filename = file.filename;
  const icon = file.type === 'text' ? '📄' : '📎';
  const preview = file.type === 'text' ? file.content.slice(0, 100) : '';
  pill.innerHTML = `${icon} ${escHtml(file.filename)} <span class="remove-file" onclick="removeFilePill(${jsArg(file.filename)})">×</span>`;
  pill.title = preview;
  container.appendChild(pill);
}

function removeFilePill(filename) {
  pendingFiles = pendingFiles.filter(f => f.filename !== filename);
  const pill = document.querySelector(`.file-pill[data-filename="${CSS.escape(filename)}"]`);
  if (pill) pill.remove();
  const container = document.getElementById('file-attachments');
  if (!container.children.length) container.style.display = 'none';
}

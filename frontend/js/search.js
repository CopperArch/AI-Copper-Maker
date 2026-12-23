// ── Web Search ─────────────────────────────────────────────────────────────────

async function doSearch() {
  const query = document.getElementById('search-query').value.trim();
  if (!query) return;
  const output = document.getElementById('search-results');
  const btn = document.getElementById('search-btn');
  btn.disabled = true; btn.textContent = 'Searching...';
  output.innerHTML = '<div style="color:var(--muted)"><div class="thinking"><span></span><span></span><span></span></div> Searching...</div>';
  try {
    const r = await fetch(`${API}/api/search`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ query, max_results: 8 })
    });
    const data = await r.json();
    if (data.error) {
      output.innerHTML = `<span class="stderr">Error: ${data.error}</span>`;
      return;
    }
    if (!data.results.length) {
      output.innerHTML = '<div style="color:var(--muted);padding:20px;text-align:center">No results found.</div>';
      return;
    }
    output.innerHTML = data.results.map(r => `
      <div style="padding:10px 12px;border:1px solid var(--border);border-radius:8px;margin-bottom:8px;background:var(--surface)">
        <a href="${escHtml(r.url)}" target="_blank" style="color:var(--accent2);text-decoration:none;font-weight:500;font-size:14px" rel="noopener">${escHtml(r.title)}</a>
        <div style="font-size:11px;color:var(--muted);margin-top:2px;word-break:break-all">${escHtml(r.url)}</div>
        <div style="font-size:13px;color:var(--text);margin-top:6px">${escHtml(r.snippet)}</div>
      </div>
    `).join('');
  } catch (err) {
    output.innerHTML = `<span class="stderr">Error: ${escHtml(err.message)}</span>`;
  } finally {
    // Was a plain trailing statement — the early `return`s above (no
    // results / data.error) skipped right past it, leaving the button
    // stuck saying "Searching..." forever, disabled, so no further click
    // ever sent another request. `finally` runs no matter which path
    // above was taken.
    btn.disabled = false; btn.textContent = 'Search';
  }
}

// ── Semantic File Search ──────────────────────────────────────────────────────

let searchIndexCheckedOnce = false;

async function checkSearchIndexStatus() {
  const status = document.getElementById('search-index-status');
  try {
    const r = await fetch(`${API}/api/search/index/status`);
    const d = await r.json();
    status.textContent = d.chunks
      ? `Indexed: ${d.files.length} file(s), ${d.chunks} chunk(s)`
      : 'Not indexed yet';
  } catch {
    status.textContent = 'Not indexed yet';
  }
}

async function indexMyFiles() {
  const btn = document.getElementById('index-files-btn');
  const status = document.getElementById('search-index-status');
  btn.disabled = true; btn.textContent = 'Indexing...';
  status.textContent = 'Reading and embedding files (needs an embedding model, e.g. nomic-embed-text)...';
  try {
    const r = await fetch(`${API}/api/search/index`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path: '' })
    });
    if (!r.ok) { const e = await r.json(); throw new Error(e.detail || 'Failed'); }
    const d = await r.json();
    status.textContent = `✓ Indexed ${d.indexed_files} file(s), ${d.chunks} chunk(s)`;
  } catch (err) {
    status.textContent = 'Error: ' + err.message;
  }
  btn.disabled = false; btn.textContent = 'Index My Files';
}

async function doSemanticSearch() {
  const query = document.getElementById('semantic-query').value.trim();
  if (!query) return;
  const output = document.getElementById('semantic-results');
  const btn = document.getElementById('semantic-search-btn');
  btn.disabled = true; btn.textContent = 'Searching...';
  output.innerHTML = '<div style="color:var(--muted)"><div class="thinking"><span></span><span></span><span></span></div> Searching...</div>';
  try {
    const r = await fetch(`${API}/api/search/semantic`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ query, top_k: 8 })
    });
    if (!r.ok) { const e = await r.json(); throw new Error(e.detail || 'Failed'); }
    const data = await r.json();
    if (data.note) {
      output.innerHTML = `<div style="color:var(--muted);padding:20px;text-align:center">${escHtml(data.note)}</div>`;
      return;
    }
    if (!data.results.length) {
      output.innerHTML = '<div style="color:var(--muted);padding:20px;text-align:center">No results found.</div>';
      return;
    }
    output.innerHTML = data.results.map(r => `
      <div style="padding:10px 12px;border:1px solid var(--border);border-radius:8px;margin-bottom:8px;background:var(--surface)">
        <div style="display:flex;justify-content:space-between;gap:8px">
          <span style="font-weight:500;font-size:13px">${escHtml(r.path)}</span>
          <span style="font-size:11px;color:var(--muted)">score ${r.score}</span>
        </div>
        <div style="font-size:12px;color:var(--text);margin-top:6px;white-space:pre-wrap">${escHtml(r.text)}</div>
      </div>
    `).join('');
  } catch (err) {
    output.innerHTML = `<span class="stderr">Error: ${escHtml(err.message)}</span>`;
  } finally {
    // See the note in doSearch() above — the early `return`s for data.note/
    // no-results used to skip right past this reset, leaving the button
    // stuck disabled on "Searching..." forever.
    btn.disabled = false; btn.textContent = 'Search';
  }
}

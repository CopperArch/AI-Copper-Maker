// ── Trying out a generated page ────────────────────────────────────────────────
// Runs it in a sealed frame that cannot reach this app, presses some keys, and
// reports what went wrong.

const TRY_SECONDS = 5;

function tryPageWatcher(seconds) {
  const seen = new Set();
  const report = what => { if (seen.size < 6) seen.add(String(what).slice(0, 300)); };
  addEventListener('error', e => { if (e.message) report(`${e.message} (${(e.filename || '').startsWith('about:') ? 'index.html' : e.filename || 'index.html'}, line ${e.lineno})`); });
  addEventListener('unhandledrejection', e => report(`Unhandled rejection: ${e.reason?.message || e.reason}`));
  // a sealed frame has no storage of its own
  const kept = new Map();
  const storage = {
    getItem: k => kept.get(String(k)) ?? null, setItem: (k, v) => { kept.set(String(k), String(v)); },
    removeItem: k => { kept.delete(String(k)); }, clear: () => kept.clear(), key: i => [...kept.keys()][i] ?? null,
    get length() { return kept.size; },
  };
  for (const name of ['localStorage', 'sessionStorage']) Object.defineProperty(window, name, { value: storage });
  window.alert = () => {}; window.confirm = () => true; window.prompt = () => '';

  const press = (key, code) => {
    const target = document.activeElement || document.body;
    const send = type => target.dispatchEvent(new KeyboardEvent(type, { key, code, keyCode: { Enter: 13, ' ': 32, ArrowLeft: 37, ArrowUp: 38, ArrowRight: 39, ArrowDown: 40 }[key], bubbles: true }));
    send('keydown'); setTimeout(() => send('keyup'), 120);
  };
  const keys = [['Enter', 'Enter'], [' ', 'Space'], ['ArrowLeft', 'ArrowLeft'], ['ArrowUp', 'ArrowUp'], ['ArrowRight', 'ArrowRight'], ['ArrowDown', 'ArrowDown']];
  addEventListener('load', () => {
    document.querySelector('canvas, button')?.click();
    for (let i = 0; i < (seconds - 1.5) * 4; i++) setTimeout(() => press(...keys[i % keys.length]), 400 + i * 250);
  });
  setTimeout(() => {
    const drawn = [...document.querySelectorAll('canvas')].map(canvas => {
      const pen = canvas.width && canvas.height ? canvas.getContext('2d') : null;
      if (!pen) return true; // drawn with WebGL, or not used
      const dots = new Uint32Array(pen.getImageData(0, 0, canvas.width, canvas.height).data.buffer);
      return dots.some(dot => dot !== dots[0]);
    });
    if (drawn.length && !drawn.includes(true)) report('Nothing is drawn on the canvas');
    if (!drawn.length && !document.body.innerText.trim() && !document.querySelector('img, svg')) report('The page stays empty');
    parent.postMessage({ tryPageErrors: [...seen] }, '*');
  }, seconds * 1000);
}

// One page with its scripts and styles inside, because a sealed frame cannot load files.
function tryPageHtml(files) {
  const page = new DOMParser().parseFromString(files['index.html'], 'text/html');
  const file = link => files[link.replace(/^\.?\//, '').split('?')[0]];
  for (const old of page.querySelectorAll('script[src]')) {
    const code = file(old.getAttribute('src'));
    if (code === undefined) continue;
    const script = page.createElement('script');
    if (old.type) script.type = old.type;
    // so that errors name the file, and `defer` still means after the page
    script.textContent = `${code.replace(/<\/script/gi, '<\\/script')}\n//# sourceURL=${old.getAttribute('src')}`;
    if (old.defer) { old.remove(); page.body.append(script); } else old.replaceWith(script);
  }
  for (const old of page.querySelectorAll('link[rel=stylesheet]')) {
    const css = file(old.getAttribute('href') || '');
    if (css === undefined) continue;
    const style = page.createElement('style');
    style.textContent = css;
    old.replaceWith(style);
  }
  const watcher = page.createElement('script');
  watcher.textContent = `(${tryPageWatcher})(${TRY_SECONDS})`;
  page.head.prepend(watcher);
  return '<!DOCTYPE html>' + page.documentElement.outerHTML;
}

function tryPage(files) {
  return new Promise(resolve => {
    const frame = document.createElement('iframe');
    frame.setAttribute('sandbox', 'allow-scripts');
    frame.setAttribute('aria-hidden', 'true');
    frame.tabIndex = -1;
    // in sight, because browsers stop animating frames that are not
    frame.style.cssText = 'position:fixed;right:12px;bottom:12px;width:320px;height:240px;border:1px solid var(--border);background:#fff;z-index:50;pointer-events:none';
    const finish = errors => { removeEventListener('message', heard); clearTimeout(timer); frame.remove(); resolve(errors); };
    const heard = e => { if (e.source === frame.contentWindow && e.data?.tryPageErrors) finish(e.data.tryPageErrors); };
    const timer = setTimeout(() => finish(['The game hangs: it stopped answering']), TRY_SECONDS * 1000 + 6000);
    addEventListener('message', heard);
    frame.srcdoc = tryPageHtml(files);
    document.body.append(frame);
  });
}

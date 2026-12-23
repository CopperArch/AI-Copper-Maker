// ── Trying out a generated page ────────────────────────────────────────────────
// Runs it in a sealed frame that cannot reach this app, presses some keys, and
// reports what went wrong.

const TRY_SECONDS = 5;

// A sealed frame has no storage of its own, and nobody there to answer questions
function tryPageStubs() {
  const kept = new Map();
  const storage = {
    getItem: k => kept.get(String(k)) ?? null, setItem: (k, v) => { kept.set(String(k), String(v)); },
    removeItem: k => { kept.delete(String(k)); }, clear: () => kept.clear(), key: i => [...kept.keys()][i] ?? null,
    get length() { return kept.size; },
  };
  for (const name of ['localStorage', 'sessionStorage']) Object.defineProperty(window, name, { value: storage });
  window.alert = () => {}; window.confirm = () => true; window.prompt = () => '';
}

function tryPageWatcher(seconds) {
  const seen = new Set();
  const report = what => { if (seen.size < 6) seen.add(String(what).slice(0, 300)); };
  addEventListener('error', e => { if (e.message) report(`${e.message} (${(e.filename || '').startsWith('about:') ? 'index.html' : e.filename || 'index.html'}, line ${e.lineno})`); });
  addEventListener('unhandledrejection', e => report(`Unhandled rejection: ${e.reason?.message || e.reason}`));

  let empty = 0; // pictures drawn that never loaded, which browsers pass over in silence
  const drawImage = CanvasRenderingContext2D.prototype.drawImage;
  CanvasRenderingContext2D.prototype.drawImage = function (picture, ...where) {
    if (picture instanceof HTMLImageElement && !picture.naturalWidth) empty++;
    return drawImage.call(this, picture, ...where);
  };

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
    if (drawn.length && !drawn.includes(true)) report(`Nothing is drawn on the canvas${empty ? ': drawImage gets pictures that do not exist. Draw with shapes instead' : ''}`);
    if (!drawn.length && !document.body.innerText.trim() && !document.querySelector('img, svg')) report('The page stays empty');
    parent.postMessage({ tryPageErrors: [...seen] }, '*');
  }, seconds * 1000);
}

// Plays with a clock and a chance of its own, so that two runs only differ by the keys pressed.
// Sends a small picture after each time a direction was held, or would have been.
function tryPageKeys(steer) {
  let now = 0, seed = 7, last = 0, waiting = [], timers = [];
  const later = window.setTimeout.bind(window), start = Date.now();
  Math.random = () => { seed = (seed * 16807) % 2147483647; return seed / 2147483647; };
  performance.now = () => now;
  Date.now = () => start + now;
  window.requestAnimationFrame = f => { waiting.push([++last, f]); return last; };
  window.cancelAnimationFrame = id => { waiting = waiting.filter(w => w[0] !== id); };
  const timer = every => (f, ms = 0, ...args) => { timers.push({ id: ++last, at: now + ms, every: every ? Math.max(ms, 4) : 0, f, args }); return last; };
  window.setTimeout = timer(false); window.setInterval = timer(true);
  window.clearTimeout = window.clearInterval = id => { timers = timers.filter(t => t.id !== id); };

  const send = (type, key, code, keyCode, repeat = false) => (document.activeElement || document.body).dispatchEvent(new KeyboardEvent(type, { key, code, keyCode, repeat, bubbles: true }));
  const ways = [[['ArrowRight', 'ArrowRight', 39], ['d', 'KeyD', 68]], [['ArrowDown', 'ArrowDown', 40], ['s', 'KeyS', 83]], [['ArrowLeft', 'ArrowLeft', 37], ['a', 'KeyA', 65]], [['ArrowUp', 'ArrowUp', 38], ['w', 'KeyW', 87]]];
  const small = document.createElement('canvas').getContext('2d', { willReadFrequently: true });
  small.canvas.width = 160; small.canvas.height = 100;
  const pictures = [];
  const tick = frame => {
    now += 1000 / 60;
    if (frame === 10) document.querySelector('canvas, button')?.click();
    if (frame === 20) send('keydown', 'Enter', 'Enter', 13);
    if (frame === 26) send('keyup', 'Enter', 'Enter', 13);
    if (frame === 36) send('keydown', ' ', 'Space', 32);
    if (frame === 42) send('keyup', ' ', 'Space', 32);
    const step = frame - 70, way = ways[Math.floor(step / 75) % 4];
    if (step >= 0 && steer && step % 75 < 70 && step % 5 === 0) for (const key of way) send('keydown', ...key, step % 75 > 0);
    if (step >= 0 && steer && step % 75 === 72) for (const key of way) send('keyup', ...key);
    for (const t of timers.filter(t => t.at <= now)) {
      if (t.every) t.at += t.every; else timers = timers.filter(o => o !== t);
      if (typeof t.f === 'function') t.f(...t.args);
    }
    const frames = waiting; waiting = [];
    for (const [, f] of frames) f(now);
    if (step >= 0 && step % 75 === 71) {
      const canvas = [...document.querySelectorAll('canvas')].sort((a, b) => b.width * b.height - a.width * a.height)[0];
      small.fillRect(0, 0, 160, 100);
      if (canvas?.width && canvas.height) small.drawImage(canvas, 0, 0, 160, 100);
      pictures.push(small.getImageData(0, 0, 160, 100).data);
    }
  };
  let frame = 0;
  const run = () => {
    for (let i = 0; i < 15 && frame < 670; i++) try { tick(frame++); } catch {}
    if (frame < 670) later(run, 0); else parent.postMessage({ tryPagePictures: pictures }, '*');
  };
  addEventListener('load', () => later(run, 200));
}

// How much of the picture's width or height the direction keys make a difference to, from 0 to 1.
function tryPageReach(still, steered) {
  let most = 0;
  still.forEach((before, n) => {
    let left = 160, right = -1, top = 100, bottom = -1;
    for (let i = 0; i < before.length; i += 4) {
      if (Math.abs(before[i] - steered[n][i]) + Math.abs(before[i + 1] - steered[n][i + 1]) + Math.abs(before[i + 2] - steered[n][i + 2]) < 24) continue;
      const x = (i / 4) % 160, y = Math.floor(i / 640);
      left = Math.min(left, x); right = Math.max(right, x); top = Math.min(top, y); bottom = Math.max(bottom, y);
    }
    most = Math.max(most, (right - left + 1) / 160, (bottom - top + 1) / 100);
  });
  return most;
}

// One page with its scripts and styles inside, because a sealed frame cannot load files.
function tryPageHtml(files, watch) {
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
  watcher.textContent = `(${tryPageStubs})();${watch}`;
  page.head.prepend(watcher);
  return '<!DOCTYPE html>' + page.documentElement.outerHTML;
}

async function tryPage(files) {
  const errors = await tryPageRun(files, `(${tryPageWatcher})(${TRY_SECONDS})`, 'tryPageErrors', ['The game hangs: it stopped answering'], TRY_SECONDS + 6);
  const code = Object.entries(files).filter(([name]) => /\.(js|html)$/.test(name)).map(f => f[1]).join('\n');
  if (errors.length || !/<canvas|createElement\(['"]canvas/.test(code) || !/ArrowLeft|KeyA|['"]a['"]/.test(code)) return errors;
  const [still, steered] = await Promise.all([false, true].map(steer => tryPageRun(files, `(${tryPageKeys})(${steer})`, 'tryPagePictures', null, 40)));
  const reach = still && steered ? tryPageReach(still, steered) : 1;
  if (reach === 0) errors.push('After the start, holding the arrow keys or WASD changes nothing: the keys are not read, or the game does not start with Enter or Space');
  else if (reach < 0.06) { // it turns around on the spot, no more
    errors.push('The player cannot walk: it is stuck where it starts. The keys do work. Its start position is most likely inside a wall, building or other solid thing. '
      + 'Do not guess another position. Right after the map and the player are made, add a loop that moves the player to the nearest place where the function the game itself uses for collisions finds nothing solid');
  }
  return errors;
}

function tryPageRun(files, watch, answer, otherwise, seconds) {
  return new Promise(resolve => {
    const frame = document.createElement('iframe');
    frame.setAttribute('sandbox', 'allow-scripts');
    frame.setAttribute('aria-hidden', 'true');
    frame.tabIndex = -1;
    // in sight, because browsers stop animating frames that are not
    frame.style.cssText = 'position:fixed;right:12px;bottom:12px;width:1100px;height:750px;transform:scale(.29);transform-origin:right bottom;border:3px solid var(--border);background:#fff;z-index:50;pointer-events:none';
    const finish = result => { removeEventListener('message', heard); clearTimeout(timer); frame.remove(); resolve(result); };
    const heard = e => { if (e.source === frame.contentWindow && e.data?.[answer]) finish(e.data[answer]); };
    const timer = setTimeout(() => finish(otherwise), seconds * 1000);
    addEventListener('message', heard);
    frame.srcdoc = tryPageHtml(files, watch);
    document.body.append(frame);
  });
}

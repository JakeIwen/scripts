// Loads a built page's scripts into a vm with a stub DOM and drives the BTT lifecycle hooks.
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const html = fs.readFileSync(process.argv[2], 'utf8');
const scripts = [...html.matchAll(/<script(?: id="([^"]*)" type="application\/json")?>([\s\S]*?)<\/script>/g)];
const config = scripts.find(match => match[1] === 'scrub-config')[2];
const code = scripts.filter(match => !match[1]).map(match => match[2]);

const listeners = {};
const shell = [];
const document = {hidden: false, getElementById: id => (id === 'scrub-config' ? {textContent: config} : root),
  addEventListener: (name, fn) => { listeners[name] = fn; }};
function element(tag) {
  return {tag, children: [], textContent: '', ownerDocument: document, attributes: {}, listeners: {},
    append(...kids) { this.children.push(...kids); },
    setAttribute(name, value) { this.attributes[name] = value; },
    getAttribute(name) { return this.attributes[name]; },
    addEventListener(name, fn) { this.listeners[name] = fn; }};
}
document.createElement = element;
const root = element();
const timers = new Map();
let timerId = 0;
const context = vm.createContext({document, console, Uint8Array, btoa, TextEncoder, Promise,
  crypto: {getRandomValues: bytes => bytes.fill(7)},
  setTimeout: (fn, ms) => { const id = ++timerId; timers.set(id, ms); return id; },
  clearTimeout: id => timers.delete(id),
  requestAnimationFrame: () => 1, cancelAnimationFrame() {},
  runShellScript: options => new Promise(resolve => shell.push({script: options.script, resolve}))});
context.globalThis = context;
for (const source of code) vm.runInContext(source, context);
const turn = () => new Promise(resolve => setImmediate(resolve));
const answer = async (reply = {}) => {
  shell.shift().resolve(JSON.stringify({ok: true, source: 'none', state: 'IDLE', title: '', position: 0,
    duration: 0, rate: 1, media_id: null, seekable: false, age: 0, seek_ack: null, error: null, ...reply}));
  await turn();
};

async function exerciseBar() {
  assert.equal(root.children.length, 1);
  const [summary, row] = root.children[0].children;
  const [state, title, total] = summary.children;
  const [elapsed, range, remaining] = row.children;
  assert.equal(title.textContent, 'Connecting…');
  assert.equal(range.disabled, true);
  assert.equal(range.type, 'range');
  await answer({source: 'vlc', state: 'PAUSED', title: 'Film', duration: 10751, position: 3610,
    media_id: 'vlc:item:1', seekable: true});
  assert.deepEqual(summary.children.map(n => n.textContent), ['Paused', 'Film', '2:59:11']);
  assert.equal(elapsed.textContent, '1:00:10');
  assert.equal(remaining.textContent, '-1:59:01');
  assert.equal(range.disabled, false);
  range.value = '5400';
  range.listeners.input();
  assert.equal(shell.length, 0, 'dragging does not run the CLI');
  assert.equal(elapsed.textContent, '1:30:00');
  assert.equal(remaining.textContent, '-1:29:11');
  range.listeners.change();
  assert.equal(shell.length, 1);
  const token = / seek --b64 '([^']+)'$/.exec(shell[0].script)[1];
  const seek = JSON.parse(Buffer.from(token, 'base64').toString());
  assert.deepEqual([seek.seq, seek.position, seek.media_id], [1, 5400, 'vlc:item:1']);
  await answer({ok: false, message: 'Seek refused'});
  assert.equal(title.textContent, 'Seek refused');
  assert.equal(state.textContent, '');
  assert.equal(total.textContent, '2:59:11');
  assert.equal(elapsed.textContent, '1:00:10', 'the failed seek restores the sampled position');
}

(async () => {
  assert.equal(shell.length, 0, 'nothing runs before BTTInitialize');
  document.hidden = true;
  context.BTTInitialize();
  assert.equal(shell.length, 0, 'a page that loads hidden builds but does not poll');
  document.hidden = false;
  context.BTTWindowWillBecomeVisible();
  assert.equal(shell.length, 1);
  assert.match(shell[0].script, /^\/usr\/bin\/python3 -B '.*media_scrub\.py' status$/);
  context.BTTWindowWillBecomeVisible();
  listeners.visibilitychange();
  assert.equal(shell.length, 1, 'repeated starts never overlap a status call');
  await exerciseBar();
  assert.equal([...timers.values()].filter(ms => ms === 500).length, 1, 'one next poll alongside the expiry timer');
  const stops = [() => context.BTTWillHideWindow(), () => context.BTTWillCloseWindow(),
    () => { document.hidden = true; listeners.visibilitychange(); }];
  for (const stop of stops) {
    document.hidden = false;
    context.BTTWindowWillBecomeVisible();
    stop();
    assert.equal(timers.size, 0, 'no poll timer survives a stop');
    while (shell.length) await answer();
    assert.equal(timers.size, 0, 'a reply that lands after the stop schedules nothing');
  }
  document.hidden = false;
  listeners.visibilitychange();
  assert.equal(shell.length, 1, 'becoming visible again resumes polling');
  console.log('ok');
})().catch(error => { console.error(error); process.exit(1); });

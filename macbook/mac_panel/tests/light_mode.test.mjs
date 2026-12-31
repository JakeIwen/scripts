import assert from 'node:assert/strict';
import test from 'node:test';
import {section} from './dom_fixture.mjs';

document.addEventListener ??= () => {};
globalThis.Node ??= class {};
const overview = await import('../static/section_overview.mjs');
const {register, redraw, refresh, state} = await import('../static/panel_sections.mjs');
const root = section('overview');
register([{id: 'overview', title: 'Overview', ...overview}]);
const walk = (element, result = []) => {
  if (typeof element !== 'object' || !element) return result;
  result.push(element);
  element.childNodes?.forEach(child => walk(child, result));
  return result;
};
const switchOf = node => walk(node).find(item => item.attributes?.['aria-label'] === 'Light mode');
const settle = () => new Promise(resolve => setImmediate(resolve));
const response = (value, ok = true) => ({ok, status: ok ? 200 : 500, json: async () => value});
const daytime = {enabled: false, until: 1900000000, source: 'city', error: null};

test('renders named switch, estimate, basis and help; nighttime prevents enabling', () => {
  let view = overview.render({lightMode: daytime}).node;
  assert.equal(switchOf(view).attributes['aria-checked'], 'false');
  assert.match(view.textContent, /Sunset .*time-zone city estimate/);
  assert.match(view.textContent, /system-following editors/);
  view = overview.render({lightMode: {...daytime, until: null, source: 'clock'}}).node;
  assert.equal(switchOf(view).disabled, true);
  assert.match(view.textContent, /Available from sunrise to sunset/);
  view = overview.render({lightMode: {...daytime, enabled: true, error: 'Restore pending: retry'}}).node;
  assert.equal(switchOf(view).disabled, false);
  assert.match(view.textContent, /Restore pending: retry/);
});

test('load failure stays in the row', async () => {
  globalThis.fetch = async () => response({error: 'offline'}, false);
  const payload = await overview.load();
  const view = overview.render(payload).node;
  assert.match(view.textContent, /Unavailable: offline/);
  assert.match(view.textContent, /Quick controls/);
});

test('posts exact reversible request and guards duplicate actions across refresh', async () => {
  const calls = [];
  let finish;
  let enabled = false;
  globalThis.fetch = (path, init) => {
    calls.push({path, init});
    if (init.method === 'POST') return new Promise(resolve => {
      finish = () => {
        enabled = JSON.parse(init.body).enabled;
        resolve(response({...daytime, enabled}));
      };
    });
    return Promise.resolve(response({...daytime, enabled}));
  };
  await refresh('overview');
  const first = switchOf(root.parts['.content']);
  first.click();
  assert.equal(calls[1].init.body, JSON.stringify({enabled: true}));
  await refresh('overview');
  const another = switchOf(overview.render({lightMode: daytime}).node);
  another.click();
  assert.equal(calls.filter(call => call.init.method === 'POST').length, 1);
  assert.equal(switchOf(root.parts['.content']), first);
  assert.equal(first.disabled, true);
  finish();
  await settle();
  const on = switchOf(root.parts['.content']);
  assert.equal(on.attributes['aria-checked'], 'true');
  on.click();
  assert.equal(calls.filter(call => call.init.method === 'POST').at(-1).init.body, JSON.stringify({enabled: false}));
  finish();
  await settle();
  const {notice} = await import('../static/panel_dom.mjs');
  notice('overview', '');
  assert.equal(switchOf(root.parts['.content']).attributes['aria-checked'], 'false');
});

test('redrawing from the registry reads Light mode zero times and keeps its freshness', async () => {
  const calls = [];
  globalThis.fetch = async path => {
    calls.push(path);
    return response(daytime);
  };
  await refresh('overview');
  const loaded = state.overview.updatedAt;
  const before = switchOf(root.parts['.content']);
  redraw('overview');
  assert.equal(calls.length, 1);
  assert.equal(state.overview.updatedAt, loaded);
  assert.notEqual(switchOf(root.parts['.content']), before);
  assert.equal(switchOf(root.parts['.content']).attributes['aria-checked'], 'false');
});

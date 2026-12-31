// An option run with Enter lands focus on a real control while the key is still down. Each path is driven with real
// key sequences through the search box, with the section redrawn mid-hold, and nothing may be sent until a new press.
import assert from 'node:assert/strict';
import test from 'node:test';
import {highlight, page, press, send, until} from './page_fixture.mjs';

const sent = [];
globalThis.fetch = async (path, init) => {
  const body = init?.body ? JSON.parse(init.body) : null;
  if (body && body.action !== 'preview') sent.push(body.action);
  return {ok: true, status: 200, json: async () => ({message: 'ok', report: 'report'})};
};

const {register, refresh, state} = await import('../static/panel_sections.mjs');
const {buildShell, goTo} = await import('../static/shell.mjs');
const {setupSearch} = await import('../static/search_ui.mjs');
const {anchor, button, info, node} = await import('../static/panel_dom.mjs');
const metered = await import('../static/section_metered.mjs');
const services = await import('../static/section_services.mjs');
const restore = await import('../static/section_restore.mjs');

const serviceData = {services: [{label: 'com.example.svc', kind: 'agent', loaded: true, pid: 7, last_exit: 0, actions: ['restart']}]};
const meteredData = {config: {metered_ssids: ['CafeNet']}, registry: []};
const saved = name => ({name, path: `/s/${name}.sh`, saved_at: 10, sessions: 1});
const restoreData = names => ({enabled: true, installed: true, up_to_date: true, last_snapshot: 1780000000,
  sessions_open: 1, saved: names.map(saved)});
let listing = restoreData(['alpha', 'beta']);

// A section reduced to what staging touches: the anchored row, its info icon and one two-click button.
const stub = (id, searchItems, data, key, verb) => ({
  id, searchItems, load: () => data, render: () => {
    const [{anchor: anchorId}] = searchItems(data).filter(item => item.title.match(/CafeNet|com\.example/));
    const row = anchor(node('div'), anchorId);
    if (id === 'services') row.append(info('About this row'));
    row.append(button(verb, () => sent.push(verb), {confirm: `Confirm: ${verb}`, key}));
    return {node: row, summary: '', level: 'idle'};
  },
});

register([
  stub('services', services.searchItems, serviceData, 'restart-com.example.svc', 'Restart'),
  stub('metered', metered.searchItems, meteredData, 'remove-CafeNet', 'Remove'),
  {id: 'llm-restore', searchItems: restore.searchItems, load: () => listing, render: restore.render},
]);
buildShell({ids: ['overview', 'services', 'metered', 'usage', 'llm-restore'], onOpen: () => {}, onRefresh: () => {}, fallback: 'overview'});
setupSearch();
// The usage section normally mounts and shows the hosted frame.
document.getElementById('llm-restore').hidden = false;
for (const id of ['services', 'metered', 'llm-restore']) await refresh(id);

const focused = () => document.activeElement;
const repeats = () => { for (let n = 0; n < 4; n++) send('keydown', 'Enter', {repeat: true}); };

/** Holds Enter on an option until its control has focus, redraws the section, and keeps holding. */
async function holdOn(section, query, label, key) {
  sent.length = 0;
  highlight(query, label);
  send('keydown', 'Enter');
  await until(() => focused().dataset.key === key, key);
  const first = focused();
  repeats();
  assert.deepEqual(sent, [], 'a held Enter sends nothing');
  await refresh(section);
  assert.notEqual(focused(), first, 'the redraw replaced the control');
  assert.equal(focused().dataset.key, key);
  repeats();
  assert.deepEqual(sent, [], 'a held Enter sends nothing');
  send('keyup', 'Enter');
}

test('holding Enter on "Remove" for a metered SSID neither arms nor removes', async () => {
  await holdOn('metered', 'cafenet', 'Remove: CafeNet', 'remove-CafeNet');
  assert.equal(focused().classList.contains('armed'), false);
  press('Enter');
  press('Enter');
  await until(() => sent.length, 'the confirmed removal');
  assert.deepEqual(sent, ['Remove']);
});

test('holding Enter on a staged restart survives a redraw without restarting', async () => {
  await holdOn('services', 'com.example.svc', 'Restart: com.example.svc', 'restart-com.example.svc');
  press('Enter');
  press('Enter');
  await until(() => sent.length, 'the confirmed restart');
  assert.deepEqual(sent, ['Restart']);
});

test('holding Enter on "Name snapshot" does not take one', async () => {
  await holdOn('llm-restore', 'name snapshot', 'Name snapshot', 'snapshot-name');
  press('Enter');
  await until(() => sent.length, 'the snapshot');
  assert.deepEqual(sent, ['save']);
});

test('leaving the window releases Enter, whose keyup will never arrive', async () => {
  highlight('name snapshot', 'Name snapshot');
  send('keydown', 'Enter');
  await until(() => focused().dataset.key === 'snapshot-name', 'the name field');
  sent.length = 0;
  page.dispatchEvent(new Event('blur'));
  press('Enter');
  await until(() => sent.length, 'the snapshot');
});

test('a search result for a set that has gone arms nothing, not the set still selected', async () => {
  listing = restoreData(['alpha', 'beta']);
  await refresh('llm-restore');
  const frame = document.getElementById('llm-restore');
  const notice = () => frame.querySelector('.notice').textContent;
  for (const [verb, label] of [['delete', 'Delete'], ['overwrite', 'Overwrite'], ['restore', 'Select to restore']]) {
    listing = restoreData(['alpha', 'beta']);
    await refresh('llm-restore');
    highlight(`${verb === 'restore' ? 'restore snapshot' : verb} alpha`, `${label}: alpha`);
    listing = restoreData(['beta']);
    await refresh('llm-restore');
    frame.querySelector('[data-target="saved:beta"]').click();
    frame.querySelector('.notice').textContent = '';
    press('Enter');
    await until(() => /alpha is no longer there/.test(notice()), `the ${verb} notice`);
    assert.equal(frame.querySelector('button.armed'), null);
  }
  assert.ok(state['llm-restore'].payload);
});

test('selecting another set before the button is reached arms neither', async () => {
  const frame = document.getElementById('llm-restore');
  const notice = () => frame.querySelector('.notice').textContent;
  listing = restoreData(['alpha', 'beta']);
  await refresh('llm-restore');
  frame.querySelector('.notice').textContent = '';
  highlight('delete alpha', 'Delete: alpha');
  press('Enter');
  frame.querySelector('[data-target="saved:beta"]').click();
  await until(() => /alpha .*no longer selected/.test(notice()), 'the notice');
  assert.equal(frame.querySelector('button.armed'), null);
  assert.ok(frame.querySelector('[data-key="delete-saved:beta"]'), 'beta stays selected');
});

test('a bookmark that asks for focus lands on the control, and on the info icon only without one', async () => {
  const row = () => document.getElementById('services').querySelector('[data-anchor]');
  const control = () => row().querySelector('[data-key="restart-com.example.svc"]');
  await refresh('services');
  goTo('services', row().dataset.anchor, {focus: true});
  assert.equal(focused(), control());
  control().blur();
  control().disabled = true;
  goTo('services', row().dataset.anchor, {focus: true});
  assert.equal(focused().className, 'info-button');
});

import assert from 'node:assert/strict';
import test from 'node:test';
import {Element} from './dom_fixture.mjs';

Element.prototype.scrollIntoView = () => {};
Element.prototype.removeAttribute = function (name) { delete this.attributes?.[name]; };
const input = new Element('input');
input.value = '';
input.blur = () => input.dispatchEvent(new Event('blur'));
const list = new Element();
list.querySelectorAll = () => list.childNodes.filter(row => row.className?.split(' ').includes('search-result'));
const byId = {search: input, 'search-results': list};
document.getElementById = id => byId[id];
const keys = [];
document.addEventListener = (type, listener) => { if (type === 'keydown') keys.push(listener); };
document.body = new Element('body');
globalThis.addEventListener = () => {};

const {register, state} = await import('../static/panel_sections.mjs');
const {setupSearch} = await import('../static/search_ui.mjs');

const ran = [];
register([{id: 'services', title: 'Services', searchItems: () => [{
  title: 'com.example.alpha', anchor: 'alpha',
  actions: ['Restart', 'Stop'].map(label => ({label, run: () => ran.push(label)})),
}]}]);
state.services = {payload: {}};
setupSearch();

const press = (key, extra = {}) => {
  const event = Object.assign(new Event('keydown', {cancelable: true}), {key, ...extra});
  input.dispatchEvent(event);
  return event;
};
const type = text => { input.value = text; input.dispatchEvent(new Event('input')); };
const options = () => list.querySelectorAll();
const highlighted = () => options().find(row => row.attributes['aria-selected'] === 'true');

test('each action is its own option, reached with the arrows and run with Enter', () => {
  type('alpha');
  assert.deepEqual(options().map(row => row.childNodes[0].childNodes[0].textContent),
    ['com.example.alpha', 'Restart: com.example.alpha', 'Stop: com.example.alpha']);
  assert.ok(options().every(row => row.attributes.role === 'option'));
  assert.ok(options().every(row => row.childNodes.every(child => child.tagName !== 'BUTTON')), 'no button nested in an option');
  press('ArrowDown');
  press('ArrowDown');
  assert.equal(highlighted().textContent, 'Stop: com.example.alpha');
  press('ArrowUp');
  assert.equal(highlighted().textContent, 'Restart: com.example.alpha');
  assert.deepEqual(ran, [], 'moving the highlight runs nothing');
  press('Enter');
  assert.deepEqual(ran, ['Restart']);
  assert.equal(list.hidden, true);
  assert.equal(input.value, '');
});

test('clicking an action option runs that action', () => {
  ran.length = 0;
  type('alpha');
  const click = new Event('click');
  const row = options()[2];
  Object.defineProperty(click, 'target', {value: {closest: () => row}});
  list.dispatchEvent(click);
  assert.deepEqual(ran, ['Stop']);
});

test('a closed list runs nothing', () => {
  ran.length = 0;
  type('alpha');
  press('Escape');
  press('ArrowDown');
  press('ArrowDown');
  press('Enter');
  assert.deepEqual(ran, []);
});

test('results that share a title keep their subtitle on the action', () => {
  register([{id: 'logs', title: 'Logs', searchItems: () => ['scan', 'cron'].map(source => ({
    title: 'twin.log', subtitle: source, actions: [{label: 'Rotate now', run: () => {}}]}))}]);
  state.logs = {payload: {}};
  type('twin');
  const actions = options().filter(row => row.textContent.startsWith('Rotate now:')).map(row => row.textContent);
  assert.deepEqual(actions.sort(), ['Rotate now: twin.logcron', 'Rotate now: twin.logscan']);
});

test('Cmd-K closes an open drawer first, since the search box behind it is inert', () => {
  const behind = {header: {inert: true}, main: {inert: true}};
  document.querySelector = selector => behind[selector];
  const byName = {backdrop: new Element(), menu: new Element('button')};
  document.getElementById = id => byName[id];
  let open = true;
  document.body.classList = {contains: () => open, toggle: (name, force) => { open = force; }};
  input.select = () => {};
  const event = Object.assign(new Event('keydown', {cancelable: true}), {key: 'k', metaKey: true});
  keys.forEach(listener => listener(event));
  assert.equal(open, false);
  assert.deepEqual([behind.header.inert, behind.main.inert], [false, false]);
  assert.equal(document.activeElement, input);
});

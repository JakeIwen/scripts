// The page entry itself, booted on a DOM small enough to read, against a panel that restarts while the tab is hidden.
import assert from 'node:assert/strict';
import test from 'node:test';
import {Element} from './dom_fixture.mjs';

const walk = (element, found = []) => {
  for (const child of element.childNodes) if (child instanceof Element) walk(child, (found.push(child), found));
  return found;
};
const byClass = (element, name) => walk(element).find(child => child.className?.split(' ').includes(name)) ?? null;
Object.assign(Element.prototype, {
  removeAttribute(name) { delete this.attributes?.[name]; },
  scrollTo() {},
  querySelector(selector) { return byClass(this, selector.split(',')[0].trim().slice(1)); },
});
globalThis.Node = Element;

const make = (tag, id) => Object.assign(new Element(tag), {id});
const body = new Element('body');
const [header, main] = [make('header'), make('main')];
const connection = make('div', 'connection');
body.append(header, main, connection, ...['nav', 'backdrop', 'menu', 'theme', 'current-title', 'refresh', 'search', 'search-results']
  .map(id => make('div', id)));
const events = new EventTarget();
const byId = id => walk(body).find(element => element.id === id);
Object.assign(document, {
  body,
  hidden: false,
  documentElement: new Element('html'),
  addEventListener: events.addEventListener.bind(events),
  getElementById: byId,
  querySelectorAll: () => [],
  querySelector(selector) {
    if (selector.startsWith('meta')) return {content: 'fixture-token'};
    if (selector === 'header') return header;
    if (selector === 'main') return main;
    if (selector === 'main > section:not([hidden])') return main.childNodes.find(section => !section.hidden);
    const part = /^#(\S+) \.([\w-]+)$/.exec(selector);
    return part ? byClass(byId(part[1]), part[2]) : null;
  },
});
globalThis.matchMedia = () => Object.assign(new EventTarget(), {matches: false});
globalThis.addEventListener = () => {};
globalThis.location = {hash: '#settings'};
globalThis.history = {replaceState: () => {}};
globalThis.localStorage = {getItem: () => null, setItem: () => {}};
globalThis.DOMParser = class { parseFromString() { return {querySelector: () => ({content: 'new-token'})}; } };

const panel = {instance: 'first', renewFails: false, renewals: 0, gets: []};
const reply = (value, ok = true) => ({ok, status: ok ? 200 : 503, json: async () => value, text: async () => ''});
globalThis.fetch = async path => {
  if (path === '/healthz') return reply({instance: panel.instance, source_changed: false});
  if (path === '/') {
    panel.renewals += 1;
    return reply({}, !panel.renewFails);
  }
  panel.gets.push(path);
  return reply({});
};

async function until(condition, what) {
  for (let turn = 0; turn < 1000; turn += 1) {
    if (condition()) return;
    await new Promise(resolve => setImmediate(resolve));
  }
  assert.fail(`never happened: ${what}`);
}
const setHidden = hidden => {
  document.hidden = hidden;
  events.dispatchEvent(new Event('visibilitychange'));
};
// ntfy does not poll and is not open, so only a refresh of every section loads it.
const ntfyLoads = () => panel.gets.filter(path => path === '/api/ntfy').length;

test('a restart whose token renewal fails once is retried until every section reloads', async context => {
  context.mock.timers.enable({apis: ['setInterval']});
  await import('../static/app.mjs');
  await until(() => ntfyLoads() === 1 && connection.dataset.kind === '', 'start-up');

  setHidden(true);
  panel.instance = 'second';
  panel.renewFails = true;
  setHidden(false);
  await until(() => connection.dataset.kind === 'error', 'the failed renewal');
  assert.equal(ntfyLoads(), 1);

  panel.renewFails = false;
  setHidden(true);
  setHidden(false);
  await until(() => ntfyLoads() === 2, 'the reload after a good renewal');
  assert.equal(panel.renewals, 2);
});

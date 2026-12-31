// The narrow-screen drawer, driven through buildShell with a DOM small enough to read: focus() honours inert.
import assert from 'node:assert/strict';
import test from 'node:test';
import {Element} from './dom_fixture.mjs';

const walk = (element, found = []) => {
  for (const child of element.childNodes) if (child instanceof Element) walk(child, (found.push(child), found));
  return found;
};
Object.assign(Element.prototype, {
  removeAttribute(name) { delete this.attributes?.[name]; },
  scrollTo() {},
  contains(other) { return this === other || walk(this).includes(other); },
  focus() {
    const blocked = walk(document.body).concat(document.body).some(element => element.inert && element.contains(this));
    if (!blocked) document.activeElement = this;
  },
});

const body = new Element('body');
body.classList.toggle = (name, force) => (force ? body.classes.add(name) : body.classes.delete(name));
const make = (tag, id) => Object.assign(new Element(tag), {id});
const header = make('header');
const [menu, theme, connection] = [make('button', 'menu'), make('select', 'theme'), make('div', 'connection')];
header.append(menu, theme, connection, make('span', 'current-title'));
const [nav, backdrop, main] = [make('nav', 'nav'), make('div', 'backdrop'), make('main')];
body.append(header, nav, backdrop, main);

const links = () => walk(nav).filter(element => element.tagName === 'A');
const keys = [];
Object.assign(document, {
  body,
  documentElement: new Element('html'),
  addEventListener: (type, listener) => { if (type === 'keydown') keys.push(listener); },
  getElementById: id => walk(body).find(element => element.id === id),
  querySelectorAll: selector => (selector === '#nav a' ? links() : []),
  querySelector(selector) {
    if (selector.startsWith('meta')) return {content: 'fixture-token'};
    if (selector === 'header') return header;
    if (selector === 'main') return main;
    if (selector === 'main > section:not([hidden])') return main.childNodes.find(section => !section.hidden);
    const nav_ = /data-nav="(.*)"/.exec(selector);
    return nav_ ? links().find(link => link.dataset.nav === nav_[1]) : null;
  },
});

const narrow = Object.assign(new EventTarget(), {matches: true});
globalThis.matchMedia = () => narrow;
const page = new EventTarget();
globalThis.addEventListener = page.addEventListener.bind(page);
let hash = '';
globalThis.location = {
  get hash() { return hash; },
  set hash(value) { hash = `#${value}`; page.dispatchEvent(new Event('hashchange')); },
};
globalThis.history = {replaceState: (state, title, url) => { hash = url; }};
globalThis.localStorage = {getItem: () => null, setItem: () => {}};

const {buildShell} = await import('../static/shell.mjs');
buildShell({ids: ['overview', 'services', 'logs'], onOpen: () => {}, onRefresh: () => {}, fallback: 'overview'});

const startFocus = document.activeElement;
const press = (key, shiftKey = false) => {
  const event = Object.assign(new Event('keydown', {cancelable: true}), {key, shiftKey});
  keys.forEach(listener => listener(event));
  return event;
};
const openDrawer = () => { menu.focus(); menu.click(); };
const inert = () => [header.inert, main.inert].map(Boolean);
const resize = matches => { narrow.matches = matches; narrow.dispatchEvent(new Event('change')); };
const heading = id => document.getElementById(`${id}-title`);
const select = id => {
  const link = links().find(item => item.dataset.nav === id);
  link.dispatchEvent(new Event('click', {cancelable: true}));
};

test('start-up and plain hash changes move no focus', () => {
  assert.equal(startFocus, null);
  location.hash = 'logs';
  assert.equal(document.activeElement, null);
});

test('an open drawer makes the page inert and keeps Tab and Shift+Tab inside', () => {
  openDrawer();
  assert.deepEqual(inert(), [true, true]);
  const [first, , last] = links();
  last.focus();
  assert.equal(press('Tab').defaultPrevented, true);
  assert.equal(document.activeElement, first);
  press('Tab', true);
  assert.equal(document.activeElement, last);
  press('Tab', true);
  assert.equal(document.activeElement, links()[1]);
  document.activeElement = body;
  press('Tab', true);
  assert.equal(document.activeElement, last);
  press('Escape');
});

test('Escape and the backdrop clear inert and return focus to Menu', () => {
  for (const dismiss of [() => press('Escape'), () => backdrop.click()]) {
    openDrawer();
    dismiss();
    assert.deepEqual(inert(), [false, false]);
    assert.equal(document.activeElement, menu);
  }
  assert.equal(press('Tab').defaultPrevented, false, 'a closed drawer leaves Tab alone');
});

test('choosing a section from the drawer focuses its heading, current section included', () => {
  for (const id of ['services', 'services']) {
    openDrawer();
    select(id);
    assert.deepEqual(inert(), [false, false]);
    assert.equal(document.activeElement, heading(id));
    assert.equal(heading(id).tabIndex, -1);
  }
});

test('growing past 900 px clears the modal state; wide navigation leaves focus on the link', () => {
  openDrawer();
  resize(false);
  assert.deepEqual(inert(), [false, false]);
  assert.equal(body.classList.contains('nav-open'), false);
  assert.equal(backdrop.hidden, true);
  const link = links()[2];
  link.focus();
  select('logs');
  assert.equal(document.activeElement, link);
  resize(true);
  assert.equal(document.activeElement, menu, 'the sidebar holding focus is now hidden');
});

// Enough of a page to drive the header search into real controls: a tree with selectors, focus and blur, and a
// keyboard whose events pass the window's capture listeners first, then the focused element, then Enter's default click.
import {Element} from './dom_fixture.mjs';

const kids = element => element.childNodes.filter(child => child instanceof Element);
const descendants = element => kids(element).flatMap(child => [child, ...descendants(child)]);
const classesOf = element => [...String(element.className ?? '').split(' '), ...element.classes];
const camel = name => name.replace(/-(\w)/g, (all, letter) => letter.toUpperCase());

function attribute(element, name) {
  if (name.startsWith('data-')) return element.dataset[camel(name.slice(5))];
  if (name === 'hidden') return element.hidden ? '' : undefined;
  return element.attributes?.[name] ?? element[name];
}

const PART = /:not\(([^()]*(?:\([^)]*\))?[^()]*)\)|:disabled|\.([\w-]+)|#([\w-]+)|\[([\w-]+)(?:="([^"]*)")?\]|^([a-z][\w-]*)/g;

function fits(element, compound) {
  return [...compound.matchAll(PART)].every(([part, not, name, id, key, value, tag]) => {
    if (not !== undefined) return !fits(element, not);
    if (part === ':disabled') return Boolean(element.disabled);
    if (name) return classesOf(element).includes(name);
    if (id) return element.id === id;
    if (tag) return element.tagName === tag.toUpperCase();
    const found = attribute(element, key);
    return found !== undefined && (value === undefined || String(found) === value);
  });
}

function matches(element, selector) {
  return selector.split(',').some(one => {
    const chain = one.trim().split(/\s*>\s*|\s+/);
    if (!fits(element, chain.pop())) return false;
    let up = element.parentElement;
    for (const compound of chain.reverse()) {
      while (up && !fits(up, compound)) up = up.parentElement;
      if (!up) return false;
      up = up.parentElement;
    }
    return true;
  });
}

const adopt = (parent, children) => children.forEach(child => {
  if (child instanceof Element) Object.assign(child, {parentElement: parent, isConnected: true});
});
const {append, replaceChildren} = Element.prototype;
Object.assign(Element.prototype, {
  value: '',
  append(...children) { adopt(this, children); append.apply(this, children); },
  replaceChildren(...children) {
    kids(this).flatMap(child => [child, ...descendants(child)]).forEach(child => { child.isConnected = false; });
    adopt(this, children);
    replaceChildren.apply(this, children);
  },
  removeAttribute(name) { delete this.attributes?.[name]; },
  scrollIntoView() {},
  scrollTo() {},
  getBoundingClientRect: () => ({left: 0, top: 0, bottom: 0}),
  contains(other) { return this === other || descendants(this).includes(other); },
  matches(selector) { return matches(this, selector); },
  closest(selector) { return this.matches(selector) ? this : this.parentElement?.closest(selector) ?? null; },
  querySelectorAll(selector) { return descendants(this).filter(element => element.matches(selector)); },
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; },
  focus() {
    const previous = document.activeElement;
    if (previous === this) return;
    document.activeElement = this;
    previous?.dispatchEvent(new Event('blur'));
    this.dispatchEvent(new Event('focus'));
  },
  blur() {
    if (document.activeElement !== this) return;
    document.activeElement = document.body;
    this.dispatchEvent(new Event('blur'));
  },
});
globalThis.Node ??= Element;
// The info popover, shown when its icon takes focus, measures the viewport.
globalThis.getComputedStyle = () => ({getPropertyValue: () => ''});
Object.assign(globalThis, {innerWidth: 1440, innerHeight: 900});

const make = (tag, id) => Object.assign(new Element(tag), {id});
const body = make('body');
const header = make('header');
const input = Object.assign(make('input', 'search'), {value: '', select() {}});
const list = make('div', 'search-results');
header.append(make('button', 'menu'), make('select', 'theme'), make('div', 'connection'), make('span', 'current-title'), input, list);
body.append(header, make('nav', 'nav'), make('div', 'backdrop'), make('main'));
const all = () => [body, ...descendants(body)];

Object.assign(document, {
  body, activeElement: body,
  documentElement: make('html'),
  addEventListener: () => {},
  getElementById: id => all().find(element => element.id === id),
  querySelectorAll: selector => all().filter(element => element.matches(selector)),
  querySelector: selector => (selector.startsWith('meta') ? {content: 'fixture-token'} : document.querySelectorAll(selector)[0] ?? null),
});

const captured = {};
export const page = new EventTarget();
globalThis.addEventListener = (type, listener, capture) => {
  if (capture) (captured[type] ??= []).push(listener);
  else page.addEventListener(type, listener);
};
globalThis.matchMedia = () => Object.assign(new EventTarget(), {matches: false});
let hash = '';
globalThis.location = {
  get hash() { return hash; },
  set hash(value) { hash = `#${value}`; page.dispatchEvent(new Event('hashchange')); },
};
globalThis.history = {replaceState: (state, title, url) => { hash = url; }};
globalThis.localStorage = {getItem: () => null, setItem: () => {}};

/** One key event, as the browser orders it. */
export function send(type, key, {repeat = false} = {}) {
  let stopped = false;
  const event = Object.assign(new Event(type, {cancelable: true}), {key, code: key, repeat});
  event.stopImmediatePropagation = () => { stopped = true; };
  captured[type]?.forEach(listener => listener(event));
  if (stopped) return;
  const target = document.activeElement;
  target.dispatchEvent(event);
  if (type === 'keydown' && key === 'Enter' && !event.defaultPrevented && target.tagName === 'BUTTON') target.click();
}
export const press = key => { send('keydown', key); send('keyup', key); };

export async function until(check, what) {
  const deadline = Date.now() + 5000;
  while (!check()) {
    if (Date.now() > deadline) throw new Error(`timed out waiting for ${what}`);
    await new Promise(resolve => setTimeout(resolve, 10));
  }
}

/** Types into the search box and arrows to the option whose text starts with `label`, leaving it highlighted. */
export function highlight(query, label) {
  input.focus();
  input.value = query;
  input.dispatchEvent(new Event('input'));
  const chosen = () => list.querySelector('[aria-selected="true"]')?.textContent ?? '';
  for (let step = 0; step < 40 && !chosen().startsWith(label); step++) send('keydown', 'ArrowDown');
  if (!chosen().startsWith(label)) throw new Error(`no option ${label} for ${query}`);
}

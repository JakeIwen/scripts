// Shared UI parts for every section: one toggle, one labelled-control row, one tag, one time, one info icon.
import {PLACEHOLDER, armed, button, confirmText, node} from './dom_core.mjs';
import {absoluteText, parseStamp, relativeText} from './relative_time.mjs';

const textOf = value => value instanceof Node ? value : document.createTextNode(String(value ?? PLACEHOLDER));

export function anchor(element, id) {
  element.dataset.anchor = id;
  return element;
}

export function tag(text, level) {
  return node('span', text, level ? `tag level-${level}` : 'tag');
}

// Times show relative text with the exact local time as a tooltip; `placeholder` words a missing one ("never").
export function timeNode(value, options = {}) {
  const placeholder = typeof options === 'string' ? options : options.placeholder ?? PLACEHOLDER;
  const ms = parseStamp(value);
  if (ms === null) return node('span', value ? String(value) : placeholder, 'muted');
  const result = node('time', relativeText(ms));
  result.dateTime = new Date(ms).toISOString();
  result.dataset.ms = ms;
  result.title = absoluteText(ms);
  return result;
}

export function timeWithAbsolute(value) {
  const ms = parseStamp(value);
  const result = node('div');
  result.append(timeNode(value));
  if (ms !== null) result.append(node('div', absoluteText(ms), 'muted small'));
  return result;
}

export function refreshTimes(root = document) {
  root.querySelectorAll('time[data-ms]').forEach(element => {
    element.textContent = relativeText(Number(element.dataset.ms));
  });
}

export function emptyState(text) {
  return node('p', text, 'empty');
}

export function fieldError(message) {
  const result = node('p', message, 'field-error');
  result.setAttribute('role', 'alert');
  return result;
}

export function loadError(message, retry) {
  const result = node('div', null, 'load-error');
  result.setAttribute('role', 'alert');
  result.append(node('span', message));
  if (retry) result.append(button('Retry', retry, {key: 'retry'}));
  return result;
}

export function kv(rows) {
  const list = node('dl', null, 'kv');
  rows.forEach(([term, value]) => {
    if (value === undefined) return;
    const definition = node('dd');
    definition.append(textOf(value));
    list.append(node('dt', term), definition);
  });
  return list;
}

export function card({title, level, summary, body, actions, anchor: id}) {
  const result = node('article', null, 'card');
  const head = node('div', null, 'card-head');
  const heading = node('h3');
  if (level) heading.append(node('span', null, `dot level-${level}`));
  heading.append(title instanceof Node ? title : document.createTextNode(String(title)));
  head.append(heading);
  if (summary) head.append(node('span', summary, 'muted card-summary'));
  if (actions) head.append(actions);
  result.append(head);
  if (body) result.append(body);
  return id ? anchor(result, id) : result;
}

// ---- info icon: one fixed-position popover, shown on hover or keyboard focus and pinned by a click, which also serves touch ----

const openInfos = new Set();
let infoListeners = false;

function positionInfo({root, pop}) {
  const gutter = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--space-3')) || 12;
  const bounds = root.getBoundingClientRect();
  const left = Math.max(gutter, Math.min(bounds.left, innerWidth - pop.offsetWidth - gutter));
  const top = Math.max(gutter, Math.min(bounds.bottom + 6, innerHeight - pop.offsetHeight - gutter));
  // Viewport coordinates: the popover is position: fixed so a table's overflow cannot clip it at a card edge.
  pop.style.setProperty('--popover-left', `${left}px`);
  pop.style.setProperty('--popover-top', `${top}px`);
}

function positionOpenInfos() {
  openInfos.forEach(item => {
    if (!item.root.isConnected) openInfos.delete(item);
    else positionInfo(item);
  });
}

// A note is visible while it is hovered, focused or pinned by a click; aria-expanded follows that one rule.
function syncInfo(item) {
  const shown = item.pinned || item.hover || item.focus;
  item.pop.hidden = !shown;
  item.button.setAttribute('aria-expanded', String(shown));
  if (shown) {
    openInfos.add(item);
    positionInfo(item);
  } else {
    openInfos.delete(item);
  }
}

function closeInfos(except) {
  [...openInfos].filter(item => item !== except).forEach(item => {
    Object.assign(item, {pinned: false, hover: false, focus: false});
    syncInfo(item);
  });
}

function listenForDismissal() {
  if (infoListeners) return;
  infoListeners = true;
  globalThis.window?.addEventListener('resize', positionOpenInfos);
  globalThis.window?.addEventListener('scroll', positionOpenInfos, true);
  document.addEventListener('click', event => {
    if (![...openInfos].some(item => item.root.contains(event.target))) closeInfos(null);
  });
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || !openInfos.size) return;
    const [first] = openInfos;
    first.button.focus();
    closeInfos(null);
  });
}

// `label` is the accessible name, for an icon whose purpose the text beside it does not give away.
export function info(text, {label = 'More information'} = {}) {
  listenForDismissal();
  const root = node('span', null, 'info');
  const trigger = node('button', 'i', 'info-button');
  trigger.type = 'button';
  trigger.setAttribute('aria-label', label);
  trigger.setAttribute('aria-expanded', 'false');
  trigger.dataset.tip = text;
  const pop = node('span', text, 'info-pop');
  pop.setAttribute('role', 'note');
  pop.hidden = true;
  const item = {root, button: trigger, pop, hover: false, focus: false, pinned: false};
  const show = reason => {
    closeInfos(item);
    item[reason] = true;
    syncInfo(item);
  };
  // The popover stands in for a CSS tooltip, which a table's overflow would clip at the card edge. Keyboard focus shows
  // it as hover does; a click (or Enter) pins it, which also serves touch.
  root.addEventListener('mouseenter', () => show('hover'));
  root.addEventListener('mouseleave', () => { item.hover = false; syncInfo(item); });
  trigger.addEventListener('focus', () => show('focus'));
  trigger.addEventListener('blur', () => { item.focus = false; syncInfo(item); });
  trigger.addEventListener('click', event => {
    // A row's <summary> toggles its <details> on a bubbled click; cancelling it keeps the row as it was.
    event.preventDefault();
    if (item.pinned) {
      Object.assign(item, {pinned: false, hover: false, focus: false});
      syncInfo(item);
    } else {
      show('pinned');
    }
  });
  root.append(trigger, pop);
  return root;
}

// ---- toggle: the one on/off control; `confirm` (true, or a verb phrase) makes it two-click ----

export function toggle({label, on, confirm, onChange, key, disabled = false, title}) {
  const result = node('button', null, 'toggle');
  result.type = 'button';
  result.setAttribute('role', 'switch');
  result.setAttribute('aria-checked', String(on));
  result.disabled = disabled;
  if (key) result.dataset.key = key;
  if (title) result.title = title;
  const track = node('span', null, 'toggle-track');
  track.append(node('span', null, 'toggle-thumb'));
  const words = node('span', label, 'toggle-label');
  result.append(track, words);
  if (confirm) armed(result, confirmText(typeof confirm === 'string' ? confirm : `turn ${on ? 'off' : 'on'}`), words);
  result.addEventListener('click', async () => {
    result.disabled = true;
    try { await onChange(!on); } finally { result.disabled = disabled; }
  });
  return result;
}

// ---- setting row: label (+ info) on the left, control (+ unit, marker) on the right ----

export function settingRow({label, info: help, control, unit, marker, anchor: id, description}) {
  const row = node('div', null, 'setting');
  const text = node('div', null, 'setting-text');
  const name = node('label');
  const target = control.id ? control : control.querySelector?.('[id]');
  if (target) name.htmlFor = target.id;
  name.append(node('strong', label));
  text.append(name);
  if (help) text.append(info(help));
  if (description) text.append(node('small', description));
  const controls = node('div', null, 'control');
  controls.append(control);
  if (unit) controls.append(node('span', unit, 'muted'));
  if (marker !== undefined && marker !== null) controls.append(marker instanceof Node ? marker : node('span', marker, 'marker'));
  row.append(text, controls);
  return id ? anchor(row, id) : row;
}

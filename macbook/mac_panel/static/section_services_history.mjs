// Service health timelines: one history request per range feeds every service's strip.
import {RANGES, rangeToggle, rangeWindow, stateStrip} from './charts.mjs';
import {api} from './panel_api.mjs';
import {emptyState, node} from './panel_dom.mjs';
import {whenShown} from './shown_section.mjs';

const SECTION = 'services';
const CACHE_MS = 60000;
const cache = new Map();
let range = '24h';

function load(key) {
  const hit = cache.get(key);
  if (hit && Date.now() - hit.at < CACHE_MS) return hit.promise;
  const {from, to} = rangeWindow(key, Date.now() / 1000);
  const promise = api(`/api/history?section=services&since=${from}&until=${to}`).then(body => ({from, to, series: body.series, spacing: body.spacing}));
  cache.set(key, {at: Date.now(), promise});
  promise.catch(() => { if (cache.get(key)?.promise === promise) cache.delete(key); });
  return promise;
}

/** Draws every `.history-slot` under `root` for the current range, once the Services section is on screen. */
export const fillSlots = root => whenShown(SECTION, () => drawSlots(root));

function drawSlots(root) {
  const slots = [...root.querySelectorAll('.history-slot')];
  const asked = range;
  slots.forEach(slot => { slot.dataset.range = asked; });
  load(asked).then(({from, to, series, spacing}) => {
    slots.forEach(slot => {
      if (slot.dataset.range !== asked) return;
      const samples = series[slot.dataset.label] ?? [];
      slot.replaceChildren(samples.length ? stateStrip({samples, from, to, spacing: spacing?.[slot.dataset.label], axis: true})
        : emptyState('No history recorded for this range yet'));
    });
  }).catch(() => {
    slots.forEach(slot => {
      if (slot.dataset.range === asked) slot.replaceChildren(node('p', 'History is unavailable', 'muted small'));
    });
  });
}

export const historySlot = label => {
  const slot = node('div', null, 'history-slot');
  slot.dataset.label = label;
  return slot;
};

/** The shared 24 h / 7 d choice; changing it redraws every strip inside `container()`. */
export const historyToggle = container => rangeToggle({
  ranges: Object.keys(RANGES), value: range,
  onChange(next) { range = next; fillSlots(container()); },
});

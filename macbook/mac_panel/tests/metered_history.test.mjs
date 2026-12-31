import assert from 'node:assert/strict';
import test from 'node:test';
import {Element} from './dom_fixture.mjs';

document.addEventListener ??= () => {};
// details() appends a body only when it is a Node; the consumer strips sit inside one.
globalThis.Node = Element;
document.createElementNS = (_, tag) => new Element(tag);
// And they are added only when their holder has element children.
Object.defineProperty(Element.prototype, 'childElementCount', {get() { return this.childNodes.length; }});
const {drawHistory} = await import('../static/section_metered.mjs');

const walk = (element, result = []) => {
  if (typeof element !== 'object' || !element) return result;
  result.push(element);
  element.childNodes?.forEach(child => walk(child, result));
  return result;
};
// The spacing a 7-day response is thinned to, and its samples over one day with an optional hole.
const SPACING = 36 * 60;
const DAY = 86400;
const samples = hole => Array.from({length: DAY / SPACING + 1}, (_, n) => n * SPACING)
  .filter(ts => !hole || ts < hole[0] || ts >= hole[1])
  .map(ts => ({ts, level: 'ok', value: 1, text: 'unmetered'}));
const drawn = hole => {
  const rows = samples(hole);
  const spacing = {verdict: SPACING, low_data_mode: SPACING, 'consumer:sync': SPACING};
  const nodes = drawHistory({registry: []}, {verdict: rows, low_data_mode: rows, 'consumer:sync': rows},
    {from: 0, to: DAY}, spacing).flatMap(node => walk(node));
  const classed = name => nodes.filter(item => item.attributes?.class?.split(' ').includes(name));
  return {outages: classed('level-nodata').length, lines: classed('spark-line').length};
};

test('thinned metered history draws as continuous', () => {
  assert.deepEqual(drawn(), {outages: 0, lines: 1});
});

test('a real outage longer than the gap limit still shows in every strip and breaks the line', () => {
  assert.deepEqual(drawn([DAY / 4, DAY / 2]), {outages: 2, lines: 2});
});

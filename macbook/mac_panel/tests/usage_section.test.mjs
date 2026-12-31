import assert from 'node:assert/strict';
import test from 'node:test';
import {Element} from './dom_fixture.mjs';

// info() registers document-level dismissal listeners the shared fixture does not provide.
document.addEventListener ??= () => {};
globalThis.Node = Element;
Object.defineProperty(Element.prototype, 'childElementCount', {get() { return this.childNodes.length; }});
document.createElementNS ??= (_namespace, tag) => new Element(tag);

const {attentionItems, cardExtra, render} = await import('../static/section_usage.mjs');

const base = {availability: {claude: 'ok', gpt: 'ok'}, age_minutes: 1, lean: 'balanced-burn', budget_settings: null,
  fetched_at: '2026-11-05T12:00:00+00:00', reasons: []};
const usedUp = {used: null, left: null, resets_at: null};

test('a used-up Codex week is said in words everywhere, with no percentage', () => {
  const data = {...base, codex_weekly: usedUp};
  const result = render(data);
  assert.equal(result.summary, 'Claude n/a · Codex used up · balanced-burn');
  assert.equal(result.level, 'warn');
  assert.match(result.node.textContent, /Codex, this week: used up or nearly so/);
  assert.match(cardExtra(data).textContent, /used up or nearly so/);
  assert.deepEqual(attentionItems(data).map(item => item.text), ['Codex, this week: used up or nearly so, now spending credits']);
});

test('typed Fable and credit-expiry data light up their gauge and row', () => {
  const data = {...base, fable_weekly: {used: 11, left: 89, resets_at: null},
    credits: {left: 6100, expires: '2027-01-01', days_left: 0.5}};
  const text = render(data).node.textContent;
  assert.match(text, /Fable, this week/);
  assert.match(text, /Expires2027-01-01/);
});

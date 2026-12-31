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

const models = extra => ({line: 'sol 6.2; no newer model', candidates: [], mismatched: [], ...extra});
const note = 'models: sol 6.2; no newer model';
const count = (text, part) => text.split(part).length - 1;

test('the Models row replaces the models note, and only when there is a row', () => {
  const shown = render({...base, lines: [note], models: models()}).node.textContent;
  assert.equal(count(shown, 'sol 6.2; no newer model'), 1);
  assert.ok(!shown.includes(note));
  assert.ok(render({...base, lines: [note]}).node.textContent.includes(note));
});

test('a candidate or a mismatched agent marks the row; only a candidate asks for attention', () => {
  const marked = extra => {
    const stack = [render({...base, models: models(extra)}).node];
    while (stack.length) {
      const element = stack.pop();
      if (typeof element !== 'object') continue;
      if (element.textContent === 'sol 6.2; no newer model' && element.tagName === 'SPAN') return element.className === 'warning';
      stack.push(...element.childNodes);
    }
    throw new Error('no Models row');
  };
  assert.equal(marked({}), false);
  assert.equal(marked({mismatched: ['sol']}), true);
  assert.equal(marked({candidates: ['gpt-7-sol']}), true);
  assert.deepEqual(attentionItems({...base, models: models({mismatched: ['sol']})}), []);
  assert.match(attentionItems({...base, models: models({candidates: ['gpt-7-sol']})})[0].text, /gpt-7-sol/);
});

test('typed Fable and credit-expiry data light up their gauge and row', () => {
  const data = {...base, fable_weekly: {used: 11, left: 89, resets_at: null},
    credits: {left: 6100, expires: '2027-01-01', days_left: 0.5}};
  const text = render(data).node.textContent;
  assert.match(text, /Fable, this week/);
  assert.match(text, /Expires2027-01-01/);
});

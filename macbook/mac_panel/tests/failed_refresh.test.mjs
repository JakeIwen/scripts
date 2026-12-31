import assert from 'node:assert/strict';
import test from 'node:test';
import {Element, section} from './dom_fixture.mjs';

document.addEventListener ??= () => {};
globalThis.Node = Element;
// Class selectors over the real tree, so the page's own placeholders can be found.
const find = (element, classes) => element.childNodes.filter(child => child instanceof Element)
  .reduce((found, child) => found ?? (classes.some(name => child.className?.split(' ').includes(name)) ? child : find(child, classes)), null);
Element.prototype.querySelector = function (selector) {
  return find(this, selector.split(',').map(part => part.trim().slice(1)));
};
// The history request never answers, so the chart keeps its own loading placeholder.
globalThis.fetch = () => new Promise(() => {});

const {register, refresh} = await import('../static/panel_sections.mjs');
const {historyPanel} = await import('../static/history_panel.mjs');

const parts = id => section(id).parts;
const placeholder = () => Object.assign(new Element('p'), {className: 'loading'});

test('a failed refresh keeps a loaded section and the edit in it, chart still loading', async () => {
  const {'.content': content, '.notice': notice} = parts('logs');
  const field = new Element('input');
  let fail = false;
  register([{id: 'logs', load: async () => { if (fail) throw new Error('logs are busy'); },
    render: () => {
      const root = new Element();
      root.append(field, historyPanel({id: 'logs', section: 'logs', draw: () => [], emptyText: 'none'}));
      return {node: root, summary: '', level: 'ok'};
    }}]);
  await refresh('logs');
  assert.ok(content.querySelector('.loading'), 'the chart is still loading');
  const shown = content.childNodes[0];
  field.value = 'typed, not saved';
  fail = true;
  await refresh('logs');
  assert.equal(content.childNodes[0], shown);
  assert.match(notice.textContent, /logs are busy/);
});

test('a section that never loaded shows the failure in place of its placeholder', async () => {
  const {'.content': content} = parts('ntfy');
  content.append(placeholder());
  register([{id: 'ntfy', load: async () => { throw new Error('down'); }}]);
  await refresh('ntfy');
  assert.match(content.textContent, /Could not load this section/);
  await refresh('ntfy');
  assert.match(content.textContent, /Could not load this section/);
});

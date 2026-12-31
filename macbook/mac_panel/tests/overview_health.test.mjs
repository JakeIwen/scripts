import assert from 'node:assert/strict';
import test from 'node:test';
import {section} from './dom_fixture.mjs';

document.addEventListener ??= () => {};
globalThis.Node ??= class {};
const overview = await import('../static/section_overview.mjs');
const {register, refresh} = await import('../static/panel_sections.mjs');
const {Level} = await import('../static/status_cell.mjs');

const next = {};
const fake = id => {
  section(id);
  return {id, title: id, endpoint: null, render: () => {
    if (next[id] === 'fail') throw new Error(`${id} broke`);
    return {node: {childNodes: []}, summary: `${id} summary`, level: next[id]};
  }};
};
register([{id: 'overview', title: 'Overview', ...overview}, fake('one'), fake('two')]);
const load = async (id, level) => { next[id] = level; await refresh(id); };
const view = () => {
  const result = overview.render({});
  return {summary: result.summary, level: result.level, text: result.node.textContent};
};

test('Overview claims health only once every section has reported it', async () => {
  assert.equal(view().summary, 'checking sections');
  assert.equal(view().level, Level.UNKNOWN);
  assert.match(view().text, /Checking sections…/);
  assert.doesNotMatch(view().text, /Everything is healthy/);

  await load('one', Level.OK);
  assert.equal(view().summary, 'checking sections');

  await load('two', Level.UNKNOWN);
  assert.deepEqual([view().summary, view().level], ['health unverified', Level.UNKNOWN]);
  assert.match(view().text, /could not be determined for two/);

  await load('two', Level.IDLE);
  assert.deepEqual([view().summary, view().level], ['all healthy', Level.OK]);
  assert.match(view().text, /Everything is healthy/);
});

test('a warning or error shows at once, ahead of sections still unreported', async () => {
  register([fake('late')]);
  await load('one', Level.WARN);
  assert.deepEqual([view().summary, view().level], ['1 needs attention', Level.WARN]);
  await load('two', 'fail');
  assert.deepEqual([view().summary, view().level], ['2 need attention', Level.ERROR]);
  assert.match(view().text, /two broke/);
});

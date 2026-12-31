import assert from 'node:assert/strict';
import test from 'node:test';
import './dom_fixture.mjs';

document.addEventListener = () => {};
const {pathCell} = await import('../static/section_logs_table.mjs');

const about = entry => {
  const [name, , icon] = pathCell(entry).childNodes;
  const [trigger, pop] = icon.childNodes;
  return {name: name.textContent, label: trigger.attributes['aria-label'], pop: pop.textContent,
    icons: pathCell(entry).childNodes.filter(child => child.className === 'info').length};
};
const path = '/Users/someone/Library/Logs/a/very/long/folder/service.stderr.log';

test('every log row has one named control giving the full path', () => {
  assert.deepEqual(about({path}), {name: 'service.stderr.log', label: 'Full path for service.stderr.log', pop: path, icons: 1});
});

test('a note shares that control, after the path', () => {
  assert.deepEqual(about({path, note: 'Rotated by its own job.'}), {name: 'service.stderr.log',
    label: 'Full path and note for service.stderr.log', pop: `${path}\nRotated by its own job.`, icons: 1});
});

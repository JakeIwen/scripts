import assert from 'node:assert/strict';
import test from 'node:test';
import {refreshTargets, startPolling, tickTargets} from '../static/polling.mjs';

test('a hidden tab does no timed work and catches up once on return', context => {
  context.mock.timers.enable({apis: ['setInterval']});
  const page = Object.assign(new EventTarget(), {hidden: false});
  globalThis.document = page;
  const count = {poll: 0, stamp: 0};
  startPolling({poll: () => { count.poll += 1; }, stamp: () => { count.stamp += 1; }});
  const show = hidden => { page.hidden = hidden; page.dispatchEvent(new Event('visibilitychange')); };

  context.mock.timers.tick(15000);
  assert.deepEqual(count, {poll: 1, stamp: 3});
  show(true);
  context.mock.timers.tick(10 * 60000);
  assert.deepEqual(count, {poll: 1, stamp: 3});
  show(false);
  assert.deepEqual(count, {poll: 2, stamp: 4});
});

test('Overview is loaded only while shown, or on the reader\'s own Refresh all', () => {
  const entries = [{id: 'overview', auto: false}, {id: 'services', auto: true}, {id: 'logs', auto: false}];
  const ids = list => list.map(entry => entry.id);
  // Overview may hold a deferred reload from an edit; being off screen still wins.
  const pending = id => id === 'overview';
  assert.deepEqual(ids(tickTargets(entries, 'settings', pending)), ['services']);
  assert.deepEqual(ids(tickTargets(entries, 'overview', () => false)), ['overview', 'services']);
  assert.deepEqual(ids(refreshTargets(entries, 'settings')), ['services', 'logs']);
  assert.deepEqual(ids(refreshTargets(entries, 'overview')), ['overview', 'services', 'logs']);
  assert.deepEqual(ids(refreshTargets(entries, 'settings', {manual: true})), ['overview', 'services', 'logs']);
});

import assert from 'node:assert/strict';
import test from 'node:test';
import {startPolling} from '../static/polling.mjs';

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

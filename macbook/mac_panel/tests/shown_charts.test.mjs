import assert from 'node:assert/strict';
import test from 'node:test';
import {Element, section} from './dom_fixture.mjs';

document.addEventListener ??= () => {};
document.createElementNS = (_, tag) => new Element(tag);
const asked = [];
globalThis.fetch = async path => {
  asked.push(String(path));
  return {ok: true, status: 200, json: async () => ({series: {}, spacing: {}})};
};
const {historyPanel} = await import('../static/history_panel.mjs');
const {fillSlots, historySlot, historyToggle} = await import('../static/section_services_history.mjs');
const {drawParked} = await import('../static/shown_section.mjs');
const settle = () => new Promise(resolve => setImmediate(resolve));

test('a hidden section fetches no history until it is opened, and reopening uses the cache', async () => {
  const root = section('logs');
  root.hidden = true;
  const panel = () => historyPanel({id: 'logs', section: 'logs', draw: () => [], emptyText: 'nothing yet'});
  panel();
  const latest = panel();
  assert.deepEqual(asked, []);
  root.hidden = false;
  drawParked('logs');
  await settle();
  assert.equal(asked.length, 1);
  assert.match(latest.textContent, /nothing yet/);
  root.hidden = true;
  const again = panel();
  root.hidden = false;
  drawParked('logs');
  assert.equal(asked.length, 1);
  assert.match(again.textContent, /nothing yet/);
});

test('service strips wait for the Services section to be on screen', async () => {
  asked.length = 0;
  const root = section('services');
  root.hidden = true;
  const slot = historySlot('com.example.one');
  const page = {querySelectorAll: () => [slot]};
  fillSlots(page);
  assert.deepEqual(asked, []);
  root.hidden = false;
  drawParked('services');
  await settle();
  assert.equal(asked.length, 1);
  assert.match(slot.textContent, /No history recorded/);
});

test('a failed request for a range no longer selected leaves the selected one alone', async () => {
  const replies = [];
  globalThis.fetch = () => new Promise(resolve => replies.push(resolve));
  const reply = (ok, body) => ({ok, status: ok ? 200 : 503, json: async () => body});
  const slot = historySlot('com.example.one');
  const page = {querySelectorAll: () => [slot]};
  const toggle = historyToggle(() => page);
  const choose = label => toggle.childNodes.find(button => button.textContent === label).click();
  // Expire the previous test's cached 24 h reply.
  const now = Date.now;
  Date.now = () => now() + 3600000;
  try {
    fillSlots(page);
    choose('7 d');
    replies[1](reply(true, {series: {}, spacing: {}}));
    await settle();
    replies[0](reply(false, {error: 'busy'}));
    await settle();
    assert.match(slot.textContent, /No history recorded/);
  } finally {
    Date.now = now;
  }
});

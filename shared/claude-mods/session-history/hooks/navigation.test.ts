import { expect, test } from 'claude-code/testing'
import { box, Composer, gate, parent, row } from './composer-fixture'

const rows = row('old') + row('other', parent) + row('new')

// protects: exact key registration and off switch; fails_when: typing or another binding is taken; no_claim: terminal batching.
test('disabled adds no hooks; only prompt history gestures navigate', async () => {
  expect(new Composer('', false).hooks).toEqual([])
  const c = new Composer(rows)
  await c.start()
  for (const key of ['p', 'n', 'a', 'left', 'down']) expect(await c.press(key)).toBe('native')
  for (const flags of [{ shift: true }, { ctrl: true }, { meta: true }, { action: 'autocomplete:previous' }] as const) {
    expect(await c.press('up', flags)).toBe('native')
  }
  expect(await c.press('p', { ctrl: true, meta: true })).toBe('native')
  expect(await c.press('up', { action: 'history:previous' })).toBe('new')
  expect(await c.press('p', { ctrl: true })).toBe('old')
  expect(await c.press('n', { ctrl: true })).toBe('new')
  expect(await c.press('down', { action: 'history:next' })).toBe('')
})

// protects: session boundary and memory-only keys; fails_when: exhaustion calls native or does I/O; no_claim: real disk speed.
test('empty Up sees newest first and never exhausts into another session', async () => {
  const c = new Composer(rows)
  await c.start()
  c.log = []; c.reads = []
  expect(await c.press()).toBe('new')
  expect(await c.press()).toBe('old')
  expect(await c.press()).toBe('old')
  expect(c.fills.length).toBe(2)
  expect([...c.reads, ...c.log]).toEqual([])
})

// protects: logical line and exact caret; fails_when: a later-line Up browses or Down loses a draft; no_claim: visual rows.
test('only the first logical line enters history; multiline plain text round-trips at the original caret', async () => {
  const c = new Composer(rows)
  await c.start()
  const text = 'café\t字\nnext line'
  c.draft = box(text)
  expect(await c.press()).toBe('native')
  const original = c.draft = box(text, 3)
  expect(await c.press()).toBe('new')
  await c.change({ kind: 'plugin', name: 'session-history' })
  expect(await c.press('down')).toBe(text)
  expect(c.draft).toEqual(original)
  expect(await c.press('down')).toBe('native')
})

// protects: no destructive draft replacement; fails_when: a chip, non-NFC, hidden or long draft is lost; no_claim: all future chips.
test('unsafe first-line drafts consume Up unchanged', async () => {
  const c = new Composer(rows)
  await c.start()
  for (const text of ['[Pasted text #1 +9 lines]', 'foo [Image #2]', '[Document #4]', 'a\r', 'a​', 'é', 'x'.repeat(1001)]) {
    c.draft = box(text)
    expect(await c.press()).toBe(text)
  }
  expect(c.fills).toEqual([])
})

// protects: only committed fills advance; fails_when: a refused or transformed result desynchronizes; no_claim: real engine transforms.
test('refusals preserve position, transformations become expected, changed restoration warns', async () => {
  const c = new Composer(rows)
  await c.start()
  c.draft = box('draft')
  c.refuse = true
  expect(await c.press()).toBe('draft')
  c.refuse = false
  c.transform = text => text.toUpperCase()
  expect(await c.press()).toBe('NEW')
  expect(await c.press()).toBe('OLD')
  c.refuse = true
  expect(await c.press('down')).toBe('OLD')
  c.refuse = false
  expect(await c.press('down')).toBe('NEW')
  expect(await c.press('down')).toBe('DRAFT')
  expect(c.warnings.length).toBe(1)
})

// protects: foreign writes cancel browsing even on identical text; fails_when: Down overwrites them; no_claim: identical unreported edits.
test('undo, clear, native search and another plugin invalidate the old run', async () => {
  const c = new Composer(rows)
  await c.start()
  for (const origin of [{ kind: 'undo' }, { kind: 'history' }, { kind: 'clear' }, { kind: 'plugin', name: 'another' }] as const) {
    c.draft = box('draft')
    await c.press()
    await c.change(origin)
    expect(await c.press('down')).toBe('native')
    expect(c.draft.text).toBe('new')
  }
})

// protects: trust the live box, not a delayed event; fails_when: a late write is clobbered; no_claim: editing into identical text.
test('a changed box is a fresh draft even before prompt.change', async () => {
  const c = new Composer(rows)
  await c.start()
  await c.press()
  c.draft = box('edit', 1)
  expect(await c.press('down')).toBe('native')
  expect(c.draft).toEqual(box('edit', 1))
  await c.press()
  c.draft = box('fresh edit', 2)
  expect(await c.press()).toBe('new')
  await c.press('down')
  expect(c.draft).toEqual(box('fresh edit', 2))
})

// protects: stale-result rejection; fails_when: old reads fill or late results commit; no_claim: a landed but unacknowledged fill or timeout.
test('rapid keys invalidate a pending read and a late Up completion', async () => {
  const c = new Composer(rows)
  await c.start()
  c.draft = box('draft')
  const read = gate()
  c.beforeRead = () => read.waiting
  const slow = c.press()
  c.beforeRead = undefined
  await c.press()
  read.release(); await slow
  expect(c.fills.length).toBe(1)
  const fill = gate(), started = gate()
  c.beforeFill = () => { started.release(); return fill.waiting }
  const late = c.press()
  await started.waiting
  c.beforeFill = undefined
  c.draft = box('new') // The engine still shows the last committed entry.
  expect(await c.press('down')).toBe('draft')
  fill.release(); await late
  expect(await c.press('down')).toBe('native')
})

// protects: submission origin; fails_when: a notification discards a draft or a person keeps an old run; no_claim: queue recovery.
test('a worker, scheduler or plugin delivery preserves the draft; composer submission cancels', async () => {
  const c = new Composer(rows)
  await c.start()
  c.draft = box('draft')
  await c.press()
  for (const kind of ['task-notification', 'scheduled-trigger', 'plugin'] as const) await c.submit('delivery', kind)
  expect(await c.press('down')).toBe('draft')
  await c.press(); await c.submit('typed')
  expect(await c.press('down')).toBe('native')
})

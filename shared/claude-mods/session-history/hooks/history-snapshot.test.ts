import { expect, test } from 'claude-code/testing'
import { box, Composer, current, gate, parent, row } from './composer-fixture'
import { MiB } from './read-range'

// protects: empty, loading and unreadable scopes fail closed; fails_when: native leaks or warnings repeat; no_claim: disk permissions.
test('no matches, initial loading and load failures are consumed; only one warning per session', async () => {
  const c = new Composer(row('unrelated', parent))
  const blocked = gate()
  c.beforeFile = () => blocked.waiting
  const loading = c.start()
  expect(await c.press()).toBe('')
  blocked.release(); await loading
  expect(await c.press()).toBe('')
  c.history = undefined
  await c.poll!(); await c.poll!()
  expect(await c.press()).toBe('')
  expect(c.warnings.length).toBe(1)
  expect(c.fills).toEqual([])
  const headless = new Composer()
  await headless.start(false)
  expect(headless.poll).toBeUndefined()
})

// protects: an immutable browsing snapshot; fails_when: a submit-triggered refresh shifts the index; no_claim: exact append timing.
test('a delayed submit refresh publishes only for the next run', async () => {
  const c = new Composer(row('old') + row('new'))
  await c.start(); await c.submit('pending')
  c.draft = box('draft')
  await c.press()
  c.set(row('old') + row('new') + row('pending'))
  await c.delayed!()
  expect(await c.press()).toBe('old')
  expect(await c.press('down')).toBe('new')
  expect(await c.press('down')).toBe('draft')
  expect(await c.press()).toBe('pending')
})

// protects: same-scope publication during churn; fails_when: appends blank recall or warn; no_claim: eventual stability of a busy file.
test('an append retries once, retains the published list through further churn and recovers on the next tick', async () => {
  const c = new Composer(row('prior'))
  await c.start()
  let history = row('prior') + row('new')
  c.set(history)
  let reads = 0
  c.beforeFile = () => {
    reads++
    if (reads <= 2) c.set(history += row('another session', parent))
  }
  await c.poll!()
  expect(reads).toBe(2)
  expect(await c.press()).toBe('prior')
  expect(c.warnings).toEqual([])
  await c.press('down')
  await c.poll!()
  expect(await c.press()).toBe('new')
  expect(c.warnings).toEqual([])
})

// protects: synchronous invalidation on resume; fails_when: a previous scope publishes while the new scan waits; no_claim: cross-process events.
test('refresh A completes before blocked B; no A entry remains visible after the swap', async () => {
  const c = new Composer(row('A') + row('B', parent))
  await c.start(); await c.press()
  c.set(row('A2') + row('B', parent))
  const first = gate(), second = gate(), started = gate(), swapped = gate()
  c.beforeFile = () => { started.release(); return first.waiting }
  const old = c.poll!()
  await started.waiting
  c.beforeFile = () => { swapped.release(); return second.waiting }
  const resume = c.load(parent)
  await swapped.waiting
  first.release(); await old
  c.draft = box('')
  expect(await c.press()).toBe('')
  expect(await c.press('down')).toBe('native')
  second.release(); await resume
  expect(await c.press()).toBe('B')
  await c.load(current, true)
  expect(await c.press('down')).toBe('')
})

// protects: sequence numbers within one scope; fails_when: a delayed older scan replaces a newer publication; no_claim: mtime accuracy.
test('overlapping same-scope refreshes keep the newest publication', async () => {
  const c = new Composer(row('first'))
  await c.start()
  const hold = gate(), started = gate()
  c.set(row('older'))
  c.beforeFile = () => { started.release(); return hold.waiting }
  const old = c.poll!()
  await started.waiting
  c.beforeFile = undefined
  const revision = c.revision
  c.set(row('newer')); c.revision = revision
  await c.poll!()
  hold.release(); await old
  expect(await c.press()).toBe('newer')
  expect(c.warnings).toEqual([])
})

// protects: rotation and tail sampling; fails_when: stale text survives shrink or same-size replacement; no_claim: identical suffixes and stat.
test('truncation and replacement rebuild, including with unchanged size and mtime', async () => {
  const c = new Composer(row('first') + row('later'))
  await c.start()
  c.set(row('small')); await c.poll!()
  expect(await c.press()).toBe('small')
  await c.press('down')
  const revision = c.revision
  c.set(row('other')); c.revision = revision
  await c.poll!()
  expect(await c.press()).toBe('other')
})

// protects: byte-aligned backward scanning; fails_when: split UTF-8 is decoded early or fragments are parsed; no_claim: external file locks.
test('split UTF-8, malformed JSON, incomplete tails and oversized lines', async () => {
  const split = row('字')
  const tail = row('truncated').trimEnd()
  const suffix = new TextEncoder().encode(split.slice(split.indexOf('字')) + tail).length - 1
  const padding = 4 * MiB - suffix
  const c = new Composer(row('before') + 'not json\n' + split + 'x'.repeat(padding - 1) + '\n' + tail)
  await c.start()
  expect(c.reads.length).toBe(2)
  expect(await c.press()).toBe('字')
  expect(await c.press()).toBe('before')
  expect(await c.press()).toBe('before')
  c.set(row('valid') + row('too large', current, { pad: 'z'.repeat(MiB) }))
  await c.poll!(); await c.change({ kind: 'clear' })
  expect(await c.press()).toBe('valid')
})

// protects: bounded memory and scan windows; fails_when: entry 501 or a prefix beyond 16 MiB appears; no_claim: OS cache usage.
test('keeps 500 entries and scans no more than four ranges', async () => {
  const c = new Composer(row('beyond') + 'x'.repeat(16 * MiB) + '\n' + row('last'))
  await c.start()
  expect(c.reads.length).toBe(4)
  expect(await c.press()).toBe('last')
  expect(await c.press()).toBe('last')
  const many = new Composer(Array.from({ length: 501 }, (_, n) => row(String(n))).join(''))
  await many.start()
  for (let n = 0; n < 501; n++) await many.press()
  expect(many.draft.text).toBe('1')
  expect(many.fills.length).toBe(500)
})

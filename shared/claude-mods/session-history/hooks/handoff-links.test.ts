// Launch and eviction cases adapted from clean-output/hooks/handoff-parent.test.ts.
import { expect, mock, test } from 'claude-code/testing'
import { Composer, copy, current, link, parent, root, row, session } from './composer-fixture'

const grand = session(3)
const rows = row('first') + row('parent old', parent) + row('last') + row('parent new', parent) + row('grand', grand)

// protects: real host lifecycle, byte reads and versioned storage; fails_when: IDs are bound after next increments turns; no_claim: terminal key dispatch.
test('the plugin engine observes a first-prompt handoff and reuses the scope on timer ticks', async ($, on) => {
  const clock = mock.clock(on)
  const visits: string[] = [], writes: unknown[] = []
  let turns = 0
  mock.env(on, { HOME: '/fixture', CLAUDE_HANDOFF_FROM: parent })
  on('store.set', { key: /./ }, (_, e, next) => { writes.push(e.value); return next(e) })
  mock.store(on)
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('session.id', () => ({ value: current }))
  on('session.turns', () => ({ value: turns }))
  on('session.info', () => ({ value: { transcriptPath: '/fixture/transcript' } }))
  on('session.messages', (_, e) => { visits.push(e.id!); return { value: [] } })
  on('prompt.submit', (_, e) => { turns++; return { text: e.text } })
  on('fs.stat', { path: `${root}/history.jsonl` }, () => ({ value: { kind: 'file', size: rows.length, mtimeMs: 1, isLink: false } }))
  on('fs.read', { path: `${root}/history.jsonl` }, (_, e) => ({ value: { base64: btoa(rows.slice(e.offset, (e.offset ?? 0) + e.length!)) } }))
  await $.session.start({ isInteractive: true, surface: 'terminal', cwd: '/same' })
  await $.prompt.submit({ text: copy, origin: { kind: 'composer' }, wait: false })
  await clock.advance(31_000)
  expect(writes).toEqual([[link(current, parent)]])
  expect(visits).toEqual([parent])
})

// protects: ordered and cached chain; fails_when: groups interleave, cycle repeats or timer rereads transcripts; no_claim: native project matching.
test('current, nearest parent and older ancestors each newest first, stopping at the first cycle', async () => {
  const c = new Composer(rows)
  c.saved = [link(current, parent), link(parent, grand), link(grand, current)]
  await c.start(); await c.poll!()
  expect(c.ancestors).toEqual([parent, grand])
  const seen: string[] = []
  for (let i = 0; i < 6; i++) seen.push(await c.press())
  expect(seen).toEqual(['last', 'first', 'parent new', 'parent old', 'grand', 'grand'])
})

// protects: ancestry stops before denied projects and at five hops; fails_when: a denied or sixth ancestor leaks; no_claim: project ID policy.
test('a denied transcript stops the walk; no more than five parents are accessed', async () => {
  const c = new Composer(rows)
  c.saved = Array.from({ length: 6 }, (_, i) => link(session(i + 1), session(i + 2)))
  c.denied.add(parent)
  await c.start(); await c.press(); await c.press()
  expect(await c.press()).toBe('first')
  expect(c.ancestors).toEqual([parent])
  c.ancestors = []; c.denied.clear()
  await c.start()
  expect(c.ancestors).toEqual([2, 3, 4, 5, 6].map(session))
})

// protects: launcher argument and pre-next turn count; fails_when: stale, look-alike or rejected launches bind; no_claim: nonstandard HOME.
test('only the exact accepted first argument with a distinct UUID qualifies', async () => {
  for (const text of [` ${copy}`, `${copy} extra`, copy.replace('ab12', 'AB12'), copy.replace('ab12', 'abc'),
    copy.replace('.md', '.txt'), copy.replace(root, '/elsewhere'), copy.replace('handoff-', '../handoff-')]) {
    const c = new Composer(rows)
    c.from = parent
    await c.start(); await c.submit(text)
    expect(c.saved).toEqual([])
  }
  for (const from of [current, '../invalid', undefined, parent]) {
    const c = new Composer(rows)
    c.from = from
    await c.start()
    if (from === parent) { c.block = true; await c.submit(copy); c.block = false; await c.submit('first') }
    await c.submit(copy)
    expect(c.saved).toEqual([])
    expect(c.ancestors).toEqual([])
  }
})

// protects: exact path, sibling successors and ifVersion retries; fails_when: a second launch displaces its sibling; no_claim: store durability.
test('custom config handoff accepts trailing whitespace, coexists with a sibling and retries two conflicts', async () => {
  const c = new Composer(rows)
  c.saved = [link(grand, parent)]
  c.config = '/custom [config]'; c.from = parent; c.conflicts = 2
  await c.start(); await c.submit(copy.replace(root, c.config) + '  \n')
  expect(c.saved).toEqual([link(current, parent), link(grand, parent)])
  await c.load(grand); await c.press()
  expect(await c.press()).toBe('parent new')
})

// protects: in-memory fallback only for its session; fails_when: persistence-disabled links are written or inherited by clear; no_claim: process restarts.
test('no transcript keeps the accepted link in memory only, and a new session has no implicit predecessor', async () => {
  const c = new Composer(rows)
  c.noTranscript = true; c.from = parent
  await c.start(); await c.submit(copy)
  expect(c.saved).toEqual([])
  await c.press(); await c.press()
  expect(await c.press()).toBe('parent new')
  await c.load(grand)
  expect(await c.press()).toBe('grand')
  expect(await c.press()).toBe('grand')
})

// protects: eviction and reload; fails_when: an old environment marker binds a resumed session; no_claim: more than 25 stored sessions.
test('only 25 recent links survive; a reload after eviction cannot bind a later prompt', async () => {
  const c = new Composer(rows)
  c.from = parent
  await c.start(); await c.submit(copy)
  for (let n = 4; n < 29; n++) {
    await c.load(session(n)); c.turns = 0; await c.submit(copy)
  }
  expect(c.saved.length).toBe(25)
  expect(c.saved.at(-1)).toEqual(link(session(4), parent))
  const reloaded = new Composer(rows)
  reloaded.saved = c.saved; reloaded.from = parent; reloaded.turns = 1
  await reloaded.start(); await reloaded.submit(copy)
  expect(reloaded.ancestors).toEqual([])
})

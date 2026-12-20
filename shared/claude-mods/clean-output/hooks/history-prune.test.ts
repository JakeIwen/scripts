import { expect, mock, test } from 'claude-code/testing'
import type { FsEntry, On } from 'claude-code'
import { isSessionFolder, pruneOrder } from './history-prune'

const day = 86_400_000
const now = 1_800_000_000_000
const MiB = 1024 * 1024
const current = 'aaaaaaaa-0123-4567-8901-abcdef012345'
const old = 'bbbbbbbb-0123-4567-8901-abcdef012345'
const fresh = 'cccccccc-0123-4567-8901-abcdef012345'
const config = '/custom config [test]'
const root = `${config}/clean-output/history`
const startup = { cwd: '/project', surface: 'terminal', isInteractive: true } as const
const dir = (name: string): FsEntry => ({ name, kind: 'dir', isLink: false, size: 0, mtimeMs: 0 })
const file = (mtimeMs: number, size = 1024): FsEntry => ({
  name: `${String(mtimeMs).padStart(15, '0')}.json`, kind: 'file', isLink: false, size, mtimeMs,
})

test('only direct UUID directories qualify, not files, links or paths', () => {
  const entries: FsEntry[] = [dir(old), dir(`../${old}`), dir('notes'), dir(`${old}/nested`),
    { ...dir(current), kind: 'other', isLink: true }, { ...file(now), name: fresh }]
  expect(entries.filter(isSessionFolder)).toEqual([dir(old)])
  expect(pruneOrder([], current, now)).toEqual([])
})

test('the 30-day boundary stays; expired bytes come off before testing the 64 MiB limit', () => {
  const expired = { name: old, newest: now - 30 * day - 1, bytes: MiB }
  const boundary = { name: fresh, newest: now - 30 * day, bytes: 32 * MiB }
  const open = { name: current.toUpperCase(), newest: now - 50 * day, bytes: 32 * MiB }
  expect(pruneOrder([boundary, open, expired], current, now)).toEqual([expired])
  expect(pruneOrder([{ ...open, bytes: 80 * MiB }, boundary], current, now)).toEqual([boundary])
})

test('an over-budget month loses only the oldest sessions needed, counting the current one', () => {
  const oldest = { name: old, newest: now - day, bytes: 2 * MiB }
  const recent = { name: fresh, newest: now, bytes: 60 * MiB }
  const open = { name: current, newest: now, bytes: 3 * MiB }
  expect(pruneOrder([recent, open, oldest], current, now)).toEqual([oldest])
})

const staleDir = `${root}/${old}`
const stale = file(now - 31 * day)
const stalePath = `${staleDir}/${stale.name}`

function world(on: On) {
  const clock = mock.clock(on, { now })
  mock.store(on)
  mock.env(on, { HOME: '/home/test', CLAUDE_CONFIG_DIR: config })
  on('session.id', () => ({ value: current }))
  on('command.register', () => ({ value: { command: 'clean' } }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  const lists: string[] = []
  const removed: string[] = []
  const entries = new Map<string, FsEntry[]>([
    [root, [dir(old), dir(current), dir(fresh), dir('other')]],
    [staleDir, [stale]],
    [`${root}/${current}`, [file(now - 35 * day)]],
    [`${root}/${fresh}`, [file(now - 32 * day), file(now)]],
  ])
  const parentOf = (path: string) => entries.get(path.slice(0, path.lastIndexOf('/')))
  const named = (path: string) => parentOf(path)?.find(row => path.endsWith(`/${row.name}`))
  on('fs.stat', (_, e) => {
    const entry = e.path === config || e.path === root ? dir('') : named(e.path)
    return entry ? { value: { ...entry, realPath: e.path, version: 7 } } : { deny: 'missing' }
  })
  on('fs.list', (_, e) => {
    lists.push(e.path)
    const value = entries.get(e.path)
    return value ? { value } : { deny: 'missing or unreadable' }
  })
  on('fs.remove', (_, e) => {
    const row = named(e.path)
    if (!row || entries.get(e.path)?.length) return { deny: 'missing or not empty' }
    if (e.ifVersion !== 7) return { value: { isDeleted: false, version: 7 } }
    removed.push(e.path)
    const siblings = parentOf(e.path)!
    siblings.splice(siblings.indexOf(row), 1)
    entries.delete(e.path)
    return { value: { isDeleted: true, version: 0 } }
  })
  return { clock, lists, removed, entries }
}

test('session.start resolves while the history scan is still waiting', async ($, on) => {
  let scanning = false
  on('fs.list', { path: root }, async (_, e, next) => {
    scanning = true
    await clock.sleep(1)
    return next(e)
  })
  const { clock, removed } = world(on)
  let started = false
  const pending = $.session.start(startup).then(() => { started = true })
  await clock.settle()
  expect([scanning, started, removed.length]).toEqual([true, true, 0])
  await clock.advance(1)
  await pending
  expect(removed).toEqual([stalePath, staleDir])
})

test('concurrent starts claim once, prune only stale sessions and run again at 24 hours', async ($, on) => {
  const { clock, lists, removed, entries } = world(on)
  await Promise.all([$.session.start(startup), $.session.start(startup)])
  await clock.settle()
  expect(removed).toEqual([stalePath, staleDir])
  entries.get(root)!.push(dir(old))
  entries.set(staleDir, [stale])
  await clock.advance(day - 1)
  await $.session.start(startup)
  await clock.settle()
  expect(removed).toEqual([stalePath, staleDir])
  expect(lists.filter(path => path === root)).toEqual([root])
  expect(lists.includes(`${root}/other`)).toBe(false)
  await clock.advance(1)
  await $.session.start(startup)
  await clock.advance(0)
  expect(removed).toEqual([stalePath, staleDir, stalePath, staleDir])
})

test('a compaction arriving at unlink survives with its session directory', async ($, on) => {
  const late = file(now)
  on('fs.remove', { path: stalePath }, (_, e, next) => {
    entries.get(staleDir)!.push(late)
    return next(e)
  })
  const { clock, removed, entries } = world(on)
  await $.session.start(startup)
  await clock.settle()
  expect(removed).toEqual([stalePath])
  expect(entries.get(staleDir)).toEqual([late])
})

test('non-chunk files and links named like chunks spare their folders', async ($, on) => {
  const { clock, entries, removed } = world(on)
  const note = { ...stale, name: 'keep.json' }
  const link: FsEntry = { ...stale, kind: 'other', isLink: true }
  entries.set(staleDir, [stale, note])
  entries.set(`${root}/${fresh}`, [file(now - 33 * day), link])
  await $.session.start(startup)
  await clock.settle()
  expect(removed).toEqual([])
  expect(entries.get(staleDir)).toEqual([stale, note])
  expect(entries.get(`${root}/${fresh}`)).toEqual([file(now - 33 * day), link])
})

test('a swapped ancestor or link in place of a chunk prevents unlink after listing', async ($, on) => {
  const other = `${config}/projects/project/${old}/${stale.name}`
  const checks: boolean[] = []
  on('fs.stat', { path: stalePath }, () => {
    const isLink = checks.length > 0
    checks.push(isLink)
    return { value: { ...stale, isLink, realPath: other, version: 7 } }
  })
  const { clock, removed } = world(on)
  await $.session.start(startup)
  await clock.advance(day)
  await $.session.start(startup)
  await clock.settle()
  expect(checks).toEqual([false, true])
  expect(removed).toEqual([])
})

test('a lost versioned claim never scans or deletes', async ($, on) => {
  let claims = 0
  on('store.set', { key: 'history-prune-at' }, (_, e) => {
    if (e.ifVersion === 0) claims++
    return { value: { isSet: false, version: 1 } }
  })
  const { clock, lists, removed } = world(on)
  await $.session.start(startup)
  await clock.advance(0)
  expect(claims).toBe(1)
  expect(lists).toEqual([])
  expect(removed).toEqual([])
})

test('a redirected root or a new compaction during the scan prevents deletion', async ($, on) => {
  let redirect = true
  on('fs.stat', { path: root }, (_, e, next) => redirect
    ? { value: { ...dir(''), realPath: '/elsewhere', isLink: true, version: 1 } }
    : next(e))
  let reads = 0
  on('fs.list', { path: `${root}/${old}` }, (_, e, next) => ++reads === 2
    ? { value: [file(now - 31 * day), file(now)] } : next(e))
  const { clock, lists, removed } = world(on)
  await $.session.start(startup)
  await clock.advance(day)
  expect(lists).toEqual([])
  redirect = false
  await $.session.start(startup)
  await clock.advance(0)
  expect(reads).toBe(2)
  expect(removed).toEqual([])
})

test('a missing or empty root and a folder with unexpected contents are left alone', async ($, on) => {
  const { clock, lists, removed, entries } = world(on)
  entries.delete(root)
  await $.session.start(startup)
  await clock.advance(day)
  entries.set(root, [])
  await $.session.start(startup)
  await clock.advance(day)
  entries.set(root, [dir(old)])
  entries.get(`${root}/${old}`)!.push(dir('not a chunk'))
  await $.session.start(startup)
  await clock.advance(0)
  expect(lists).toEqual([root, root, root, `${root}/${old}`])
  expect(removed).toEqual([])
})

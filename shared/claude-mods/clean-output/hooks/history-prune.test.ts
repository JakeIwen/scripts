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

function world(on: On) {
  const clock = mock.clock(on, { now })
  mock.store(on)
  mock.env(on, { HOME: '/home/test', CLAUDE_CONFIG_DIR: config })
  on('session.id', () => ({ value: current }))
  on('command.register', () => ({ value: { command: 'clean' } }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  const lists: string[] = []
  const commands: (readonly string[])[] = []
  const entries = new Map<string, FsEntry[]>([
    [root, [dir(old), dir(current), dir(fresh), dir('other'), { ...dir(old), kind: 'other', isLink: true }]],
    [`${root}/${old}`, [file(now - 31 * day)]],
    [`${root}/${current}`, [file(now - 35 * day)]],
    [`${root}/${fresh}`, [file(now - 32 * day), file(now)]],
  ])
  on('fs.stat', (_, e) => ({ value: { ...dir(''), realPath: e.path, version: 1 } }))
  on('fs.list', (_, e) => {
    lists.push(e.path)
    const value = entries.get(e.path)
    return value ? { value } : { deny: 'missing or unreadable' }
  })
  on('process.run', (_, e) => {
    commands.push(e.argv)
    return { value: { exitCode: 0, stdout: '', stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  return { clock, lists, commands, entries }
}

test('concurrent starts claim once, prune only stale sessions and run again at 24 hours', async ($, on) => {
  const { clock, lists, commands } = world(on)
  await Promise.all([$.session.start(startup), $.session.start(startup)])
  await clock.advance(day - 1)
  await $.session.start(startup)
  await clock.advance(0)
  const remove = ['rm', '-rf', '--', `${root}/${old}`]
  expect(commands).toEqual([remove])
  expect(lists.filter(path => path === root)).toEqual([root])
  expect(lists.includes(`${root}/other`)).toBe(false)
  await clock.advance(1)
  await $.session.start(startup)
  await clock.advance(0)
  expect(commands).toEqual([remove, remove])
})

test('a lost versioned claim never scans or deletes', async ($, on) => {
  let claims = 0
  on('store.set', { key: 'history-prune-at' }, (_, e) => {
    if (e.ifVersion === 0) claims++
    return { value: { isSet: false, version: 1 } }
  })
  const { clock, lists, commands } = world(on)
  await $.session.start(startup)
  await clock.advance(0)
  expect(claims).toBe(1)
  expect(lists).toEqual([])
  expect(commands).toEqual([])
})

test('a redirected root or a new compaction during the scan prevents deletion', async ($, on) => {
  let redirect = true
  on('fs.stat', { path: root }, (_, e, next) => redirect
    ? { value: { ...dir(''), realPath: '/elsewhere', isLink: true, version: 1 } }
    : next(e))
  let reads = 0
  on('fs.list', { path: `${root}/${old}` }, (_, e, next) => ++reads === 2
    ? { value: [file(now - 31 * day), file(now)] } : next(e))
  const { clock, lists, commands } = world(on)
  await $.session.start(startup)
  await clock.advance(day)
  expect(lists).toEqual([])
  redirect = false
  await $.session.start(startup)
  await clock.advance(0)
  expect(reads).toBe(2)
  expect(commands).toEqual([])
})

test('a missing or empty root and a folder with unexpected contents are left alone', async ($, on) => {
  const { clock, lists, commands, entries } = world(on)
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
  expect(commands).toEqual([])
})

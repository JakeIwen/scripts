import { expect, mock, test } from 'claude-code/testing'
import type { On, SessionMessage } from 'claude-code'
import type { PromptRecord } from '../types'
import { boundedSessions } from './handoff-store'
import { assistant, user } from './test-messages'

const session = (n: number) => `${String(n).padStart(8, '0')}-aaaa-4aaa-baaa-000000000000`
const current = session(1)
const parent = session(2)
const startup = { cwd: '/project', surface: 'terminal', isInteractive: true } as const
const command = (args = 'copy') => ({
  command: 'clean', args, origin: { kind: 'composer' }, presentation: { isFullscreen: true, columns: 120 },
} as const)
const exchange = (word: string) => [user(`${word}?`), assistant(`${word}!`)]
const link = (id: string, from: string) => ({ id, from, records: [] })
const home = '/home/test'
const copy = `${home}/.claude/claude-restart/handoff-${'ab12'.repeat(8)}.md`
const prompt = (text = copy) => ({ text, origin: { kind: 'composer' }, wait: false } as const)

function world(on: On, entries: unknown[] | null = []) {
  const w = {
    id: current,
    transcriptPath: '/project/session.jsonl',
    turns: 0,
    config: undefined as string | undefined,
    from: undefined as string | undefined,
    rows: exchange('Current'),
    saved: new Map<string, SessionMessage[]>([[parent, exchange('Parent')]]),
    read: [] as string[],
    copies: [] as string[],
  }
  if (entries) mock.store(on, { 'handoff-sessions': entries })
  else on('store.get', () => ({ deny: 'store offline' }))
  on('env.get', (_, e) => {
    const env: Record<string, string | undefined> = { HOME: home, CLAUDE_HANDOFF_FROM: w.from, CLAUDE_CONFIG_DIR: w.config }
    return { value: env[e.name] }
  })
  on('fs.list', { path: /^\/home\/test\// }, () => ({ value: [] }))
  on('session.id', () => ({ value: w.id }))
  on('session.info', () => ({ value: { transcriptPath: w.transcriptPath } }))
  on('session.turns', () => ({ value: w.turns }))
  on('session.root', () => ({ value: startup.cwd }))
  on('session.messages', (_, e) => {
    if (!e.id) return { value: w.rows }
    w.read.push(e.id)
    return { value: w.saved.get(e.id) ?? { deny: 'not in this project' } }
  })
  on('ui.copy', (_, e) => {
    w.copies.push(e.text)
    return { value: { isCopied: true } }
  })
  on('ui.scroll', () => ({}))
  on('prompt.submit', (_, e) => ({ text: e.text }))
  on('turn.complete', () => ({ text: '' }))
  on('command.register', () => ({ value: { command: 'clean' } }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  return w
}

test('without a link /clean still reads only the current session', async ($, on) => {
  const w = world(on)
  await $.session.start(startup)
  await $.command.run(command())
  expect(w.copies).toEqual(['❯ Current?\nCurrent!'])
  expect(w.read).toEqual([])
})

test('a launch marker survives a later start without the variable; the divider is not an exchange', async ($, on) => {
  const writes: unknown[] = []
  on('store.set', { key: /./ }, async (_, e, next) => {
    writes.push(e.value)
    return next(e)
  })
  on('prompt.submit', { text: /handoff-/ }, (_, e) => {
    w.turns++ // The submitted prompt counts once it has entered.
    return { text: e.text }
  })
  const w = world(on)
  w.from = parent
  await $.session.start(startup)
  await $.prompt.submit(prompt(`${copy}  \n`))
  expect(writes).toEqual([[{ id: current, from: parent, records: [{ head: copy, kind: 'composer' }] }]])
  await $.command.run(command())
  w.from = undefined
  await $.session.start(startup)
  await $.command.run(command())
  await $.command.run(command('1 copy'))
  const both = '❯ Parent?\nParent!\n\n── handed off from session 00000002 ──\n\n❯ Current?\nCurrent!'
  expect(w.copies).toEqual([both, both, '❯ Current?\nCurrent!'])
  expect(w.read).toEqual([parent, parent, parent])
})

test('eviction followed by /clear, reload and a typed first prompt cannot reuse the old marker', async ($, on) => {
  const w = world(on)
  w.from = parent
  await $.session.start(startup)
  await $.prompt.submit(prompt())
  for (let n = 4; n < 29; n++) {
    w.id = session(n)
    await $.prompt.submit(prompt('ordinary session'))
  }
  w.id = session(3)
  await $.session.start(startup)
  await $.command.run(command())
  await $.prompt.submit(prompt('Current?'))
  w.from = undefined
  await $.session.start(startup)
  await $.command.run(command())
  expect(w.read).toEqual([])
  expect(w.copies).toEqual(['❯ Current?\nCurrent!', '❯ Current?\nCurrent!'])
})

test('a reload in an existing conversation cannot claim an evicted launch marker', async ($, on) => {
  const w = world(on)
  w.turns = 1
  w.from = parent
  await $.session.start(startup)
  await $.prompt.submit(prompt())
  await $.command.run(command())
  expect(w.read).toEqual([])
})

test('a second handoff from a resumed parent coexists with its first successor', async ($, on) => {
  const w = world(on, [link(session(3), parent)])
  w.from = parent
  w.config = '/custom [config]'
  on('fs.list', { path: /^\/custom/ }, () => ({ value: [] }))
  await $.session.start(startup)
  await $.prompt.submit(prompt(copy.replace(`${home}/.claude`, w.config)))
  await $.command.run(command())
  w.id = session(3)
  await $.command.run(command())
  expect(w.read).toEqual([parent, parent])
  expect(w.copies[0]).toContain('Parent!')
})

test('only the launcher’s exact first argument plus a different valid parent id binds a handoff', async ($, on) => {
  const w = world(on)
  const cases = [
    [parent, ` ${copy}`], [parent, `${copy} extra`], [parent, copy.slice(1)],
    [parent, copy.replace('/.claude/', '/other/')], [parent, copy.replace('ab12', 'AB12')],
    [parent, copy.replace('ab12', 'ab1')], [parent, copy.replace('ab12', 'ab123')],
    [parent, copy.replace('.md', '.txt')], [parent, copy.replace('handoff-', '../handoff-')],
    [undefined, copy], ['../invalid', copy],
  ] as const
  for (const [i, [from, text]] of cases.entries()) {
    w.from = from
    w.id = session(10 + i)
    await $.session.start(startup)
    await $.prompt.submit(prompt(text))
    await $.command.run(command())
  }
  w.from = w.id = current
  await $.session.start(startup)
  await $.prompt.submit(prompt())
  await $.command.run(command())
  expect(w.read).toEqual([])
})

test('a blocked first argument never leaves a link', async ($, on) => {
  on('prompt.submit', { text: /handoff-/ }, () => ({ drop: 'blocked' }))
  const w = world(on)
  w.from = parent
  await $.session.start(startup)
  await $.prompt.submit(prompt())
  await $.command.run(command())
  expect(w.read).toEqual([])
})

test('a resumed chain is oldest first, stops before a cycle, and supports N, tools and markdown', async ($, on) => {
  const oldest = session(3)
  const w = world(on, [link(current, parent), link(parent, oldest), link(oldest, current)])
  w.saved.set(oldest, exchange('Oldest'))
  w.saved.set(parent, [user('Parent?'), assistant('Parent!', 'pwd')])
  await $.command.run(command())
  expect(w.read).toEqual([parent, oldest])
  expect(w.copies[0]).toBe('❯ Oldest?\nOldest!\n\n── handed off from session 00000003 ──\n\n' +
    '❯ Parent?\nParent!\n\n── handed off from session 00000002 ──\n\n❯ Current?\nCurrent!')
  await $.command.run(command('2 copy tools md'))
  expect(w.copies[1]).toBe('> Parent?\n\nParent!\n\n> `Bash` pwd\n\n_── handed off from session 00000002 ──_' +
    '\n\n---\n\n> Current?\n\nCurrent!')
})

test('an inaccessible parent stops the chain before even its compaction files are read', async ($, on) => {
  const denied = session(3)
  const w = world(on, [link(current, parent), link(parent, denied), link(denied, session(4))])
  w.config = '/config'
  const dirs: string[] = []
  on('fs.list', (_, e) => {
    dirs.push(e.path)
    return { value: [] }
  })
  await $.command.run(command())
  expect(w.read).toEqual([parent, denied])
  expect(dirs).toEqual([current, parent].map(id => `/config/clean-output/history/${id}`))
  expect(w.copies[0]).toContain('Parent!')
  expect(w.copies[0]).toContain('Current!')
})

function compactedParent(on: On, records: PromptRecord[]) {
  const w = world(on, [link(current, parent), { id: parent, records }])
  w.config = '/config'
  const directory = `/config/clean-output/history/${parent}`
  const file = { name: '000000000000001.json', kind: 'file', size: 128, mtimeMs: 1, isLink: false } as const
  on('fs.list', (_, e) => ({ value: e.path === directory ? [file] : [] }))
  on('fs.read', () => ({ value: JSON.stringify({
    rows: exchange('Old'), kept: 1, records: [{ head: 'Old?', kind: 'composer' }],
  }) }))
  w.saved.set(parent, [user('This session is being continued from a previous conversation.'),
    assistant('Old!'), ...exchange('Parent')])
  return w
}

test('a gap between chunk and saved origins cannot hide a typed parent exchange', async ($, on) => {
  const w = compactedParent(on, [{ head: 'Latest?', kind: 'composer' }])
  w.saved.get(parent)!.push(...exchange('Latest'))
  await $.command.run(command())
  expect(w.copies[0]).toContain('❯ Old?\nOld!\n\n❯ Parent?\nParent!\n\n❯ Latest?\nLatest!')
})

test('pre-handoff compactions keep old prompts, without repeating the rows the summary kept', async ($, on) => {
  const w = compactedParent(on, [])
  await $.command.run(command())
  expect(w.copies[0]).toBe('❯ Old?\nOld!\n\n❯ Parent?\nParent!\n\n── handed off from session 00000002 ──\n\n❯ Current?\nCurrent!')
})

test('a parent’s unmarked scheduled prompt uses its saved origin, without changing turns in the successor', async ($, on) => {
  const w = world(on)
  w.id = parent
  await $.prompt.submit({ text: 'Parent?', origin: { kind: 'composer' }, wait: false })
  await $.prompt.submit({ text: 'Alarm', origin: { kind: 'scheduled-trigger' }, wait: false })
  w.saved.set(parent, [...exchange('Parent'), user('Alarm'), assistant('Update.')])
  w.id = current
  w.from = parent
  await $.session.start(startup)
  await $.prompt.submit(prompt())
  await $.command.run(command('turns copy'))
  expect(w.read).toEqual([])
  expect(w.copies[0]).toBe('❯ Turn 1 of 1 · after your prompt\n  Current?\nCurrent!')
  await $.command.run(command())
  expect(w.copies[1]).toContain('Parent!\n\nafter a scheduled wake-up\n\nUpdate.')
})

test('the shared store never receives a dropped prompt or the original of a masked prompt', async ($, on) => {
  const writes: unknown[] = []
  on('store.set', { key: /./ }, async (_, e, next) => {
    writes.push(e.value)
    return next(e)
  })
  on('prompt.submit', { text: /./ }, (_, e) => e.text === 'blocked' ? { drop: 'blocked' } : { text: 'masked' })
  world(on)
  for (const text of ['blocked', 'private']) await $.prompt.submit({ text, origin: { kind: 'composer' }, wait: false })
  expect(writes).toEqual([[{ id: current, records: [{ head: 'masked', kind: 'composer' }] }]])
})

test('no transcript means no stored link or prompt, but the atom still groups this session', async ($, on) => {
  const writes: unknown[] = []
  on('store.set', { key: /./ }, async (_, e, next) => {
    writes.push(e.value)
    return next(e)
  })
  const w = world(on)
  w.from = parent
  w.transcriptPath = ''
  await $.session.start(startup)
  await $.prompt.submit(prompt())
  await $.prompt.submit({ text: 'Current?', origin: { kind: 'composer' }, wait: false })
  await $.prompt.submit({ text: 'Alarm', origin: { kind: 'scheduled-trigger' }, wait: false })
  w.rows.push(user('Alarm'), assistant('Update.'))
  await $.command.run(command())
  expect(w.copies[0]).toContain('Current!\n\nafter a scheduled wake-up\n\nUpdate.')
  expect(writes).toEqual([])
})

test('the pane gets the keyboard back before a shared-store write can stall it', async ($, on) => {
  const order: string[] = []
  on('store.set', { key: /./ }, async (_, e, next) => {
    order.push('store')
    return next(e)
  })
  world(on)
  on('ui.open', () => {
    order.push('focus')
    return { value: { isPlaced: true } }
  })
  on('ui.panes', () => ({ value: [{ id: 'clean', title: 'Clean', isShown: true, isFocused: true, isPlaced: true }] }))
  await $.command.run({ ...command(''), presentation: { isFullscreen: false, columns: 120 } })
  await $.prompt.submit({ text: 'update', origin: { kind: 'peer' }, wait: false })
  expect(order).toEqual(['focus', 'focus', 'store'])
})

test('denied storage never blocks submission and the launch fallback does not follow a /clear', async ($, on) => {
  const w = world(on, null)
  w.from = parent
  await $.session.start(startup)
  await $.prompt.submit(prompt())
  const result = await $.prompt.submit({ text: 'Current?', origin: { kind: 'composer' }, wait: false })
  expect(result.text).toBe('Current?')
  await $.command.run(command())
  expect(w.copies[0]).toContain('Parent!')
  w.id = session(3)
  await $.command.run(command())
  expect(w.copies[1]).toBe('❯ Current?\nCurrent!')
})

test('invalid ids are never used for transcript or history reads; a saved link beats a new marker', async ($, on) => {
  const w = world(on, [link(current, '../bad'), link(parent, session(3))])
  w.from = `../${parent}`
  await $.session.start(startup)
  await $.prompt.submit(prompt())
  await $.command.run(command())
  expect(w.read).toEqual([])
  w.id = parent
  w.from = current
  await $.session.start(startup)
  await $.prompt.submit(prompt())
  await $.command.run(command())
  expect(w.read).toEqual([session(3)])
  expect(w.copies[1]).toBe('❯ Current?\nCurrent!')
})

test('at most five parents are read; a turn refresh reuses the pane’s parent sections', async ($, on) => {
  const ids = [1, 2, 3, 4, 5, 6, 7].map(session)
  const w = world(on, ids.slice(1).map((id, i) => link(ids[i]!, id)))
  for (const id of ids.slice(1)) w.saved.set(id, exchange(id))
  await $.command.run(command(''))
  expect(w.read).toEqual(ids.slice(1, 6))
  w.rows = [...w.rows, ...exchange('Newest')]
  await $.turn.complete({ answer: '', durationMs: 0, isAborted: false, turnId: 't1', reason: 'answer' })
  expect(w.read).toEqual(ids.slice(1, 6))
  const ui = await $.ui.mount({
    plugin: 'clean-output', surface: 'terminal', component: 'AbovePrompt', requestId: 'band',
    props: { hasSurvey: false, isCollapsed: false, isWorking: false, maxRows: 20, bodyColumns: 80,
      scroll: { offset: 0, bodyRows: 19 }, view: {} },
  })
  expect(await ui.find({ type: 'Text', text: /7 of 7 exchanges across sessions/ })).toBeDefined()
  await ui.unmount()
})

test('byte pressure drops older prompt origins before links; only the newest 25 sessions remain', () => {
  const record = { head: '字'.repeat(160), kind: 'composer' }
  const entries = Array.from({ length: 26 }, (_, i) => ({
    ...link(session(i), session(i + 1)), records: Array(200).fill(record),
  }))
  const saved = boundedSessions(entries)
  expect(saved.map(e => e.id)).toEqual(entries.slice(0, 25).map(e => e.id))
  expect(saved[0]?.records.length).toBe(200)
  expect(saved.at(-1)).toEqual(link(session(24), session(25)))
  expect(new TextEncoder().encode(JSON.stringify(saved)).length <= 1024 * 1024).toBe(true)
})

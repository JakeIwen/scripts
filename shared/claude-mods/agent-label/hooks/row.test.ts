import type { On, RenderPropsOf } from 'claude-code'
import { type Engine, expect, mock, test } from 'claude-code/testing'

import { rowBody } from './row'

type Row = RenderPropsOf['AgentRow']
const NOW = 1_800_000_000_000
const DESCRIPTION = '[sonnet 5.5 · medium] Read the logs'
const RIGHT = '1m 05s · 12.3k tokens'

function task(overrides: Partial<Row> = {}): Row {
  return {
    id: 'a1', name: 'general-purpose', type: 'general-purpose', kind: 'local_agent',
    description: DESCRIPTION, label: 'Inspecting logs', status: 'running', taskStatus: 'running',
    startTime: NOW - 65_000, tokenCount: 12_340, tokenSamples: [], cwd: '/',
    hasRow: true, isHidden: false, rowIds: ['a1'], columns: 70,
    ...overrides,
  }
}

test('a tagged row drops the type, collapses whitespace and right-aligns time and tokens', () => {
  const description = '  [sonnet 5.5 · medium]\n Read\t the \x1b logs  '
  expect(rowBody(task({ description }), NOW)).toBe(DESCRIPTION.padEnd(70 - RIGHT.length) + RIGHT)
})

test('numbered, absent and normalized names count as the type, but only with the exact base', () => {
  for (const [name, type] of [
    ['sol-2', 'sol'], [undefined, 'Explore'], ['', 'Explore'], ['example-reviewer-3', 'example:reviewer'],
    ['agent', '::'], ['x'.repeat(64) + '-10', 'x'.repeat(80)], ['sol-3-2', 'sol-3'],
  ] as const) expect(rowBody(task({ name, type }), NOW)).toContain(DESCRIPTION)
  for (const name of ['log-reader', 'sol-2-more', 'sol-1-2', 'solar', 'sol-']) {
    expect(rowBody(task({ name, type: 'sol' }), NOW)).toBeUndefined()
  }
  expect(rowBody(task({ description: 'Read the logs' }), NOW)).toBeUndefined()
})

test('finished statuses replace elapsed time; an empty token count leaves no separator', () => {
  for (const [status, word] of [['completed', 'done'], ['failed', 'failed'], ['killed', 'stopped']] as const) {
    expect(rowBody(task({ status, tokenCount: 0 }), NOW)).toBe(DESCRIPTION.padEnd(70 - word.length) + word)
  }
})

test('a running clock switches units, and token counts trim a trailing decimal zero', () => {
  for (const [seconds, tokenCount, suffix] of [
    [45, 950, '45s · 950 tokens'], [60, 1_000, '1m 00s · 1k tokens'], [60, 1_250, '1m 00s · 1.2k tokens'],
    [3725, 1_234_567, '1h 02m · 1.2m tokens'], [0, 0, '0s'],
  ] as const) {
    expect(rowBody(task({ startTime: NOW - seconds * 1000, tokenCount }), NOW)).toBe(DESCRIPTION.padEnd(70 - suffix.length) + suffix)
  }
})

test('an implausible start leaves only the tokens', () => {
  for (const startTime of [1, NOW - 7 * 86400_000, NOW + 60_000, NaN, null, 'soon']) {
    expect(rowBody(task({ startTime: startTime as number }), NOW)).toBe(DESCRIPTION.padEnd(58) + '12.3k tokens')
  }
})

test('a long description is cut with an ellipsis only if it overflows', () => {
  const room = 50 - 1 - RIGHT.length
  const text = '[haiku 5.5 · medium] '.padEnd(room, 'x')
  expect(rowBody(task({ columns: 50, description: text }), NOW)).toBe(`${text} ${RIGHT}`)
  expect(rowBody(task({ columns: 50, description: text + 'x'.repeat(200) }), NOW)).toBe(`${text.slice(0, -1)}… ${RIGHT}`)
  expect(rowBody(task({ columns: 20 }), NOW)).toBe(DESCRIPTION)
})

test('wide, emoji-presentation and combining characters fit without clipping the right edge', () => {
  const prefix = '[sol] '
  const columns = prefix.length + 10 + 1 + RIGHT.length
  for (const glyph of ['界', '\u{20000}', '\u{1f600}', '❤️', 'Ａ']) {
    const description = prefix + glyph.repeat(20)
    expect(rowBody(task({ description, columns }), NOW)).toBe(prefix + glyph.repeat(4) + `…  ${RIGHT}`)
  }
  for (const accent of ['é', 'e〮', 'e\u{1d165}', 'e\u{1171e}']) {
    expect(rowBody(task({ columns, description: prefix + accent.repeat(20) }), NOW)).toBe(prefix + accent.repeat(9) + `… ${RIGHT}`)
  }
})

test('an absent ancestor or a cycle does not claim extra connector space', () => {
  const child = task({ parentId: 'b', rowIds: ['a1', 'b'] })
  for (const parentId of ['gone', 'a1', 'b']) {
    expect(rowBody(child, NOW, [task({ id: 'b', parentId })])).toBe(DESCRIPTION.padEnd(68 - RIGHT.length) + RIGHT)
  }
})

function panel($: Engine, on: On) {
  mock.clock(on, { now: NOW })
  let drawn: Row | undefined
  on('ui.render', { component: 'AgentRow' }, ($, e, next) => {
    drawn = e.props
    return next(e)
  })
  return async (props: Row): Promise<Row | undefined> => {
    drawn = undefined
    await $.ui.mount({ plugin: 'agent-label', component: 'AgentRow', surface: 'terminal', props })
    return drawn
  }
}

test('the render hook replaces an existing body and budgets two cells per ancestor, even three levels down', async ($, on) => {
  const draw = panel($, on)
  const ancestors = [task({ id: 'b', parentId: 'c' }), task({ id: 'c', parentId: 'd' }), task({ id: 'd' })]
  const props = task({ body: 'from settings', parentId: 'b', rowIds: ['d', 'c', 'b', 'a1'] })
  on('agent.list', () => ({ value: ancestors }))
  expect(await draw(props)).toEqual({ ...props, body: DESCRIPTION.padEnd(64 - RIGHT.length) + RIGHT })
})

test('the render hook passes named and untagged rows on unchanged, including bodies supplied by settings', async ($, on) => {
  const draw = panel($, on)
  for (const props of [task({ name: 'log-reader', body: 'existing' }), task({ description: 'Read the logs' })]) {
    expect(await draw(props)).toEqual(props)
  }
})

test('a failed agent lookup keeps the original row', async ($, on) => {
  const draw = panel($, on)
  const props = task({ parentId: 'b', rowIds: ['a1', 'b'] })
  on('agent.list', () => ({ deny: 'agents unavailable' }))
  expect(await draw(props)).toEqual(props)
})

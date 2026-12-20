import type { AgentInfo, AgentStatus, RenderPropsOf } from 'claude-code'

import { TAG } from './label'

type Row = RenderPropsOf['AgentRow']
const FINISHED: Partial<Record<AgentStatus, string>> = { completed: 'done', failed: 'failed', killed: 'stopped' }
const MAX_RUN_MS = 7 * 24 * 3600 * 1000
const CONNECTOR_CELLS = 2

/** The engine normalizes a type such as `example:reviewer` before numbering names. */
function hasTypeName({ name, type }: Row): boolean {
  if (!name) return true
  const base = type.replace(/[^A-Za-z0-9_-]+/g, '-').replace(/^-+/, '').slice(0, 64) || 'agent'
  return name === base || (name.startsWith(base) && /^-\d+$/.test(name.slice(base.length)))
}

function depth(row: Row, agents: readonly AgentInfo[]): number {
  if (!row.parentId) return 0
  const parents = new Map(agents.map(agent => [agent.id, agent.parentId]))
  // Only ancestors still in the panel take space. Consuming each id also bounds a stale or cyclic chain.
  const remaining = new Set(row.rowIds)
  remaining.delete(row.id)
  let levels = 0
  let id: string | undefined = row.parentId
  while (id && remaining.delete(id)) {
    levels++
    id = parents.get(id)
  }
  return levels
}

function elapsed(ms: number): string {
  if (!(ms >= 0 && ms < MAX_RUN_MS)) return ''
  const seconds = Math.floor(ms / 1000)
  if (seconds < 60) return `${seconds}s`
  const minutes = Math.floor(seconds / 60)
  if (minutes < 60) return `${minutes}m ${String(seconds % 60).padStart(2, '0')}s`
  return `${Math.floor(minutes / 60)}h ${String(minutes % 60).padStart(2, '0')}m`
}

function tokens(count: number): string {
  if (!(count > 0)) return ''
  if (count < 1000) return `${count} tokens`
  const [value, unit] = count < 1_000_000 ? [count / 1000, 'k'] : [count / 1_000_000, 'm']
  // Keep the command's ties-to-even rounding: .25 is the only exact binary tenth tie that rounds down.
  const rounded = value % 1 === 0.25 ? `${Math.floor(value)}.2` : value.toFixed(1).replace(/\.0$/, '')
  return `${rounded}${unit} tokens`
}

// JS has no East_Asian_Width property. Unicode 15.1 W/F ranges, bridging unassigned gaps;
// Emoji_Presentation covers the remaining wide symbols except that individual flag letters are narrow.
const WIDE = /[ᄀ-ᅟ〈-〉⺀-〾ぁ-㉇㉐-䶿一-꓆ꥠ-ꥼ가-힣豈-龎︐-︙︰-﹫！-｠￠-￦]/u
const WIDE_SUPPLEMENT = /[\u{16fe0}-\u{1b2fb}\u{1f200}-\u{1f265}\u{20000}-\u{323af}]/u

// Unicode 15.1 spacing marks with a nonzero combining class are also zero-width here.
const COMBINING = /[\p{Mn}\p{Me}\p{Cf}᜕᜴᭄᮪᯲᯳꥓꧀〮〯]/u
// Keep U+1171E zero-width too: Unicode 16 reclassified it from Mn to Mc.
const COMBINING_SUPPLEMENT = /[\u{111c0}\u{11235}\u{1134d}\u{116b6}\u{1171e}\u{1193d}\u{11f41}\u{16ff0}\u{16ff1}\u{1d165}\u{1d166}\u{1d16d}-\u{1d172}]/u

function cells(char: string, following?: string): number {
  if (COMBINING.test(char) || COMBINING_SUPPLEMENT.test(char)) return 0
  if (following === '️' || WIDE.test(char) || WIDE_SUPPLEMENT.test(char)) return 2
  return /\p{Emoji_Presentation}/u.test(char) && !/\p{Regional_Indicator}/u.test(char) ? 2 : 1
}

/** Keep a cut point one cell short for the ellipsis, but only use it if the text actually overflows. */
function fit(text: string, room: number): string {
  const chars = Array.from(text)
  let used = 0
  let cut = 0
  let kept = 0
  for (const [index, char] of chars.entries()) {
    used += cells(char, chars[index + 1])
    if (used > room) return chars.slice(0, cut).join('') + '…' + ' '.repeat(room - kept - 1)
    if (used < room) {
      cut = index + 1
      kept = used
    }
  }
  return text + ' '.repeat(room - used)
}

/** A replacement body only when the name would repeat the tag. `label` can be a progress summary. */
export function rowBody(row: Row, now: number, agents: readonly AgentInfo[] = []): string | undefined {
  // Body accepts terminal escapes; a description is plain text, never a source of styling or links.
  const text = row.description.replace(/[\s\p{Cc}]+/gu, ' ').trim()
  if (!TAG.test(text) || !hasTypeName(row)) return undefined
  const clock = FINISHED[row.status] ?? elapsed(typeof row.startTime === 'number' ? now - row.startTime : NaN)
  const right = [clock, tokens(row.tokenCount)].filter(Boolean).join(' · ')
  const columns = (row.columns ?? 80) - CONNECTOR_CELLS * depth(row, agents)
  const room = columns - right.length - 1
  // A very narrow panel is better spent on the task; the engine clips its body at the edge.
  return room < 8 ? text : `${fit(text, room)} ${right}`
}

import type { EngineInterface } from 'claude-code'
import { rebuild, type HistoryRow } from './pasted-text'
import { decode, MiB, readRange } from './read-range'

const RANGE = 4 * MiB
const SCAN = 16 * MiB
const MAX_ENTRIES = 500
// On 2.1.348 a longer fill reports the original text, then silently becomes
// a truncation chip. A later read would treat it as an edit and lose the draft.
const MAX_RECALL_UNITS = 10_000
const END_SAMPLE = 128
export type Revision = { size: number; mtimeMs: number; end: Uint8Array }
export type Scope = { root: string; ids: readonly string[] }

function join(left: Uint8Array, right?: Uint8Array) {
  // Undefined means the end has no newline, or this line is already too long.
  if (!right || left.length + right.length > MiB) return undefined
  if (!right.length) return left
  const combined = new Uint8Array(left.length + right.length)
  combined.set(left)
  combined.set(right, left.length)
  return combined
}

function collect(groups: Map<string, HistoryRow[]>, line?: Uint8Array) {
  if (!line?.length) return
  const raw = decode(line)
  if (!raw) return
  let row
  try { row = JSON.parse(raw) } catch { return }
  if (typeof row?.sessionId === 'string' && typeof row.display === 'string') {
    groups.get(row.sessionId.toLowerCase())?.push(row)
  }
}

async function scan($: EngineInterface, path: string, size: number, ids: readonly string[]) {
  const groups = new Map(ids.map(id => [id, [] as HistoryRow[]]))
  let carry: Uint8Array | undefined
  let end = new Uint8Array()
  const start = Math.max(0, size - SCAN)
  for (let high = size; high > start;) {
    const low = Math.max(start, high - RANGE)
    const block = await readRange($, path, low, high - low)
    if (high === size) end = block.slice(-END_SAMPLE)
    let stop = block.length
    for (let nl = block.lastIndexOf(10); nl >= 0; nl = stop ? block.lastIndexOf(10, stop - 1) : -1) {
      collect(groups, join(block.subarray(nl + 1, stop), carry))
      stop = nl
      carry = new Uint8Array()
    }
    carry = join(block.subarray(0, stop), carry)
    high = low
  }
  // The 16 MiB cut may land in a valid-looking suffix of a longer line.
  if (!start) collect(groups, carry)
  return { groups, end }
}

async function entriesFor($: EngineInterface, root: string, groups: Map<string, HistoryRow[]>) {
  const entries: string[] = []
  const budget = { reads: 4 * MiB, remaining: 4 * MiB }
  for (const rows of groups.values()) {
    for (const row of rows) {
      if (entries.length === MAX_ENTRIES || !budget.remaining) return entries
      const entry = await rebuild($, root, row, budget)
      if (!entry?.text || entry.text.length > MAX_RECALL_UNITS || entry.text === entries.at(-1)) continue
      budget.remaining -= entry.bytes
      entries.push(entry.text)
    }
  }
  return entries
}

async function historyStat($: EngineInterface, path: string) {
  const stat = await $.fs.stat(path)
  if (stat.kind !== 'file' || !Number.isSafeInteger(stat.size) || stat.size < 0) throw new Error('Unreadable history')
  return stat
}

export async function snapshot($: EngineInterface, scope: Scope, previous?: Revision) {
  const path = `${scope.root}/history.jsonl`
  let stat = await historyStat($, path)
  let remaining = SCAN
  for (let attempt = 0; attempt < 2; attempt++) {
    const { size, mtimeMs } = stat
    let result
    try {
      // Even a same-size replacement can inherit the mtime on a coarse clock.
      if (previous && previous.size === size && previous.mtimeMs === mtimeMs) {
        if (!size) return undefined
        const end = await readRange($, path, size - previous.end.length, previous.end.length)
        if (end.every((b, i) => b === previous.end[i])) return undefined
      }
      // A retry shares this refresh's 16 MiB cap. Never publish a partial
      // window just to fit it: the next scheduled refresh gets a fresh budget.
      const bytes = Math.min(size, SCAN)
      if (bytes > remaining) return undefined
      remaining -= bytes
      result = await scan($, path, size, scope.ids)
    } catch (error) {
      // A rotation can shorten a range between stat and read. Only suppress
      // the error if we can establish the revision actually changed.
      stat = await historyStat($, path)
      if (stat.size === size && stat.mtimeMs === mtimeMs) throw error
      continue
    }
    stat = await historyStat($, path)
    if (stat.size !== size || stat.mtimeMs !== mtimeMs) continue
    // Only a stable scan spends the paste budget. Later appends don't affect
    // these already-captured bytes and will be picked up on the next tick.
    const entries = await entriesFor($, scope.root, result.groups)
    return { entries, revision: { size, mtimeMs, end: result.end } }
  }
  // Continuous revision churn, not a read failure: keep the last good list.
  return undefined
}

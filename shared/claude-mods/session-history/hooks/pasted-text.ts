import type { EngineInterface } from 'claude-code'
import { decode, MiB, readRange, utf8 } from './read-range'

const ENTRY_BYTES = MiB / 4
const PLACEHOLDER = /\[Pasted text #(\d+)(?: \+\d+ lines?)?\]/g
export const hasChip = (text: string) => /\[(?:(?:Pasted text|Image) #|[^\[\]\n]* #\d+)/.test(text)

// Fill drops invisible code points: checking only the raw command prefix
// could promote a pasted or typed prompt to a slash or shell command.
export const losesTextOnFill = (text: string) =>
  /[\p{Cc}\p{Cf}\p{Cs}\p{Default_Ignorable_Code_Point}]/u.test(text.replace(/[\n\t]/g, ''))

export type HistoryRow = { display: string; pastedContents?: unknown; inlinePastes?: unknown }
export type Budget = { reads: number; remaining: number }

function placeholders(row: HistoryRow) {
  const counts = new Map<string, number>()
  for (const match of row.display.matchAll(PLACEHOLDER)) {
    const id = match[1]!
    counts.set(id, (counts.get(id) ?? 0) + 1)
  }
  // Don't turn an unknown chip into literal text, even beside a valid paste.
  if (hasChip(row.display.replace(PLACEHOLDER, ''))) return undefined
  const hashes = new Map<string, string>()
  const items = row.pastedContents ?? {}
  if (typeof items !== 'object' || Array.isArray(items)) return undefined
  for (const [id, item] of Object.entries(items)) {
    if (item?.type !== 'text' || !Number.isSafeInteger(item.id) || String(item.id) !== id || !counts.has(id) ||
        typeof item.contentHash !== 'string' || !/^[0-9a-f]{16,64}$/.test(item.contentHash)) return undefined
    hashes.set(id, item.contentHash)
  }
  return hashes.size === counts.size ? { counts, hashes } : undefined
}

async function expand($: EngineInterface, root: string, row: HistoryRow, budget: Budget, cap: number) {
  const pastes = placeholders(row)
  if (!pastes) return undefined
  let bytes = utf8.encode(row.display.replace(PLACEHOLDER, '')).length
  if (bytes > cap) return undefined
  if (!pastes.counts.size) return { text: row.display, bytes }
  const dir = `${root}/paste-cache`
  const folder = await $.fs.stat(dir, { resolve: true })
  if (folder.kind !== 'dir' || folder.isLink || !folder.realPath) return undefined
  const values = new Map<string, string>()
  for (const [id, hash] of pastes.hashes) {
    const name = `${hash}.txt`
    const path = `${dir}/${name}`
    const stat = await $.fs.stat(path, { resolve: true })
    if (stat.kind !== 'file' || stat.isLink || stat.realPath !== `${folder.realPath}/${name}` ||
        !Number.isSafeInteger(stat.size) || stat.size < 0 || stat.size > budget.reads) return undefined
    bytes += stat.size * pastes.counts.get(id)!
    if (bytes > cap) return undefined
    budget.reads -= stat.size
    const content = stat.size ? decode(await readRange($, path, 0, stat.size)) : ''
    if (content === undefined) return undefined
    values.set(id, content)
  }
  // The callback treats $& literally; never rescan pasted text for chips.
  const text = row.display.replace(PLACEHOLDER, (_, id: string) => values.get(id)!)
  if (/^\s*[!/]/.test(text) && !/^\s*[!/]/.test(row.display)) return undefined
  return { text, bytes }
}

export async function rebuild($: EngineInterface, root: string, row: HistoryRow, budget: Budget) {
  const inline = row.inlinePastes
  if (inline != null && (typeof inline !== 'object' || Object.keys(inline).length)) return undefined
  const cap = Math.min(ENTRY_BYTES, budget.remaining)
  // A missing or denied cache file costs this entry only, not the whole history.
  const entry = await expand($, root, row, budget, cap).catch(() => undefined)
  return entry && !losesTextOnFill(entry.text) ? entry : undefined
}

import type { EngineInterface, SessionMessage } from 'claude-code'
import type { CleanOptions, CleanSection, CleanView, PromptRecord } from '../types'
import { withHistory } from './compaction-history'
import { cleanExchanges } from './exchanges'
import { handoffIndex } from './handoff-store'
import { loadHistory } from './history-store'
import { classifyRows, UNKNOWN_KIND } from './prompt-kinds'

const MAX_PARENTS = 5
// Keep only cleaned sections, never raw tool results. Recheck access on each
// explicit /clean; turn.complete can reuse the last matching pane's parents.
let cached: { key: string; sections: CleanSection[] } | undefined

async function parentSections(
  $: EngineInterface,
  id: string,
  origins: readonly PromptRecord[],
  opts: CleanOptions,
): Promise<CleanSection[] | undefined> {
  // Access to a same-project transcript gates even the locally saved chunks.
  const rows = await $.session.messages({ id })
  if ('deny' in rows) return undefined
  const chunks = await loadHistory($, id).catch(() => [])
  const { messages, records } = withHistory(chunks, rows, origins)
  // An unmatched row after a recorded one is normally injected. In a saved
  // parent it may instead be a typed prompt lost to a gap in the store. Check
  // actual coverage across chunk boundaries and prefer an extra prompt to a lost one.
  const hasGap = !origins.length || classifyRows(messages, records).includes(UNKNOWN_KIND)
  const view = cleanExchanges(messages, hasGap ? [] : records, opts)
  const sections = view?.sections ?? []
  const last = sections.at(-1)
  if (last) last.reply += `\n\n_── handed off from session ${id.slice(0, 8)} ──_`
  return sections
}

async function ancestors($: EngineInterface, opts: CleanOptions, refresh: boolean): Promise<CleanSection[]> {
  const current = (await $.session.id()).toLowerCase()
  const index = await handoffIndex($, current)
  let id = index.get(current)?.from
  if (!id) return []
  const key = JSON.stringify([await $.session.root(), current, id, opts.tools])
  if (refresh && cached?.key === key) return cached.sections

  const seen = new Set([current])
  const parents: CleanSection[][] = []
  while (id && !seen.has(id) && parents.length < MAX_PARENTS) {
    seen.add(id)
    const entry = index.get(id)
    const sections = await parentSections($, id, entry?.records ?? [], opts).catch(() => undefined)
    if (!sections) break
    parents.unshift(sections)
    id = entry?.from
  }
  cached = { key, sections: parents.flat() }
  return cached.sections
}

/** Group each session separately so repeated prompt heads cannot cross a handoff. */
export async function handoffExchanges(
  $: EngineInterface,
  messages: readonly SessionMessage[],
  records: readonly PromptRecord[],
  opts: CleanOptions,
  refresh: boolean,
): Promise<CleanView | undefined> {
  const all = { ...opts, count: 'all' } as const
  const parents = await ancestors($, all, refresh).catch(() => [])
  if (!parents.length) return cleanExchanges(messages, records, opts)
  const current = cleanExchanges(messages, records, all)
  const combined = [...parents, ...(current?.sections ?? [])]
  const sections = opts.count === 'all' ? combined : combined.slice(-opts.count)
  return { label: `${sections.length} of ${combined.length} exchanges across sessions`, sections }
}

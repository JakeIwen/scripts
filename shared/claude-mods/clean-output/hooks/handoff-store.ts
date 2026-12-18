// The launcher names the previous session only on the first launch. Keep that
// link and the prompt origins a successor cannot get from the saved transcript.
import type { EngineInterface } from 'claude-code'
import type { PromptRecord } from '../types'

export const MAX_PROMPTS = 200
const MAX_SESSIONS = 25
const MAX_BYTES = 1024 * 1024
const STORE_KEY = 'handoff-sessions'
const ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const sessionId = (value: unknown): string | undefined =>
  typeof value === 'string' && ID.test(value) ? value.toLowerCase() : undefined

type Entry = { id: string; from?: string; records: PromptRecord[] }
// A /clear or an in-process resume changes the session id but not the environment.
let launch: { id: string; from: string } | undefined

function sessions(value: unknown): Entry[] {
  if (!Array.isArray(value)) return []
  const entries: Entry[] = []
  for (const item of value.slice(0, MAX_SESSIONS)) {
    const id = sessionId(item?.id)
    if (!id) continue
    const records: PromptRecord[] = []
    if (Array.isArray(item.records)) {
      for (const record of item.records.slice(-MAX_PROMPTS)) {
        if (typeof record?.head === 'string' && typeof record.kind === 'string') {
          records.push({ head: record.head, kind: record.kind })
        }
      }
    }
    entries.push({ id, from: sessionId(item.from), records })
  }
  return entries
}

/** Newest first. Sacrifice old classifications before links under byte pressure. */
export function boundedSessions(entries: Entry[]): Entry[] {
  const recent = entries.slice(0, MAX_SESSIONS)
  const bytes = (value: unknown) => new TextEncoder().encode(JSON.stringify(value)).length
  let size = bytes(recent)
  for (let i = recent.length - 1; i >= 0 && size > MAX_BYTES; i--) {
    const entry = recent[i]!
    size -= bytes(entry.records) - 2 // An empty JSON array still takes two bytes.
    recent[i] = { ...entry, records: [] }
  }
  return recent
}

/** A reload after /clear can see the original launch variable under a new id.
 * Check on every versioned attempt, including a retry after a competing claim. */
function launchParent(id: string, entries: readonly Entry[]): string | undefined {
  if (launch?.id !== id) return undefined
  const { from } = launch
  if (!entries.some(entry => entry.id !== id && entry.from === from)) return from
  launch = undefined
  return undefined
}

/** Share one bounded index without concurrent sessions overwriting one another's entries. */
async function remember($: EngineInterface, id: string, record?: PromptRecord): Promise<void> {
  if (!(await $.session.info()).transcriptPath) return
  for (let attempt = 0; attempt < 3; attempt++) {
    const held = await $.store.get(STORE_KEY, { isVersioned: true })
    const entries = sessions(held.value)
    const entry = entries.find(e => e.id === id) ?? { id, records: [] }
    const from = launchParent(id, entries)
    if (!record && (!from || entry.from)) return
    if (from) entry.from ??= from
    if (record) entry.records = [...entry.records, record].slice(-MAX_PROMPTS)
    const next = boundedSessions([entry, ...entries.filter(e => e.id !== id)])
    if ((await $.store.set(STORE_KEY, next, { ifVersion: held.version })).isSet) return
  }
}

/** session.start runs once per process or mod reload, not for subagents. */
export async function rememberHandoff($: EngineInterface): Promise<void> {
  launch = undefined
  const from = sessionId(await $.env.get('CLAUDE_HANDOFF_FROM'))
  const id = from && sessionId(await $.session.id())
  // session.start precedes the first prompt; an existing conversation must
  // rely on its saved link, even when the launch marker's owner was evicted.
  if (!id || !from || id === from || (await $.session.turns()) !== 0) return
  launch = { id, from }
  await remember($, id)
}

export async function rememberPrompt($: EngineInterface, record: PromptRecord): Promise<void> {
  const id = sessionId(await $.session.id())
  if (id) await remember($, id, record)
}

export async function handoffIndex($: EngineInterface, id: string): Promise<Map<string, Entry>> {
  const saved = await $.store.get(STORE_KEY).catch(() => undefined)
  const entries = sessions(saved)
  const index = new Map(entries.map(entry => [entry.id, entry]))
  const from = launchParent(id, entries)
  if (from && !index.get(id)?.from) index.set(id, { id, from, records: [] })
  return index
}

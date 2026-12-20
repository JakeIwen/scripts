// The launcher names the previous session only on the first launch. Keep that
// link and the prompt origins a successor cannot get from the saved transcript.
import type { EngineInterface } from 'claude-code'
import type { PromptRecord } from '../types'
import { configDirs } from './history-store'

export const MAX_PROMPTS = 200
const MAX_SESSIONS = 25
const MAX_BYTES = 1024 * 1024
const STORE_KEY = 'handoff-sessions'
const ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
export const sessionId = (value: unknown): string | undefined =>
  typeof value === 'string' && ID.test(value) ? value.toLowerCase() : undefined

type Entry = { id: string; from?: string; records: PromptRecord[] }
type Launch = { id: string; from: string }
// If the shared store is unavailable, the accepted launch still belongs to this id alone.
let launch: Launch | undefined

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

/** Check the launcher's argument before next() counts it. The variable alone
 * survives /clear, and a resumed parent can make another handoff copy. */
export async function handoffPrompt($: EngineInterface, text: string): Promise<Launch | undefined> {
  const root = /^(\/.*)\/claude-restart\/handoff-[0-9a-f]{32}\.md$/.exec(text.trimEnd())?.[1]
  if (!root) return undefined
  const from = sessionId(await $.env.get('CLAUDE_HANDOFF_FROM'))
  if (!from || (await $.session.turns()) !== 0) return undefined
  // Both shell launchers use ~/.claude even with a custom Claude config directory.
  const { standardDir, configDir } = await configDirs($)
  if (root !== standardDir && root !== configDir) return undefined
  const id = sessionId(await $.session.id())
  return id && id !== from ? { id, from } : undefined
}

/** Share one bounded index without concurrent sessions overwriting one another's entries. */
export async function rememberPrompt($: EngineInterface, record: PromptRecord, first?: Launch): Promise<void> {
  const id = sessionId(await $.session.id())
  if (!id) return
  if (first?.id === id) launch = first
  if (!(await $.session.info()).transcriptPath) return
  for (let attempt = 0; attempt < 3; attempt++) {
    const held = await $.store.get(STORE_KEY, { isVersioned: true })
    const entries = sessions(held.value)
    const entry = entries.find(e => e.id === id) ?? { id, records: [] }
    if (launch?.id === id) entry.from ??= launch.from
    entry.records = [...entry.records, record].slice(-MAX_PROMPTS)
    const next = boundedSessions([entry, ...entries.filter(e => e.id !== id)])
    if ((await $.store.set(STORE_KEY, next, { ifVersion: held.version })).isSet) return
  }
}

export async function handoffIndex($: EngineInterface, id: string): Promise<Map<string, Entry>> {
  const saved = await $.store.get(STORE_KEY).catch(() => undefined)
  const entries = sessions(saved)
  const index = new Map(entries.map(entry => [entry.id, entry]))
  if (launch?.id === id && !index.get(id)?.from) index.set(id, { ...launch, records: [] })
  return index
}

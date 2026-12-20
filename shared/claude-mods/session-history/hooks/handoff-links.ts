// Small copy of clean-output/hooks/handoff-store.ts: separately deployed
// mods can't import each other's files or see each other's private stores.
import type { EngineInterface } from 'claude-code'

const STORE_KEY = 'handoff-sessions'
const MAX_SESSIONS = 25
const MAX_PARENTS = 5
const ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const sessionId = (value: unknown) => typeof value === 'string' && ID.test(value) ? value.toLowerCase() : undefined
export type Link = { id: string; from: string }

export async function configDirs($: EngineInterface) {
  const home = await $.env.get('HOME')
  const standardDir = home ? `${home}/.claude` : undefined
  return { standardDir, configDir: (await $.env.get('CLAUDE_CONFIG_DIR')) ?? standardDir }
}

function links(value: unknown): Link[] {
  if (!Array.isArray(value)) return []
  const valid: Link[] = []
  for (const item of value.slice(0, MAX_SESSIONS)) {
    const id = sessionId(item?.id)
    const from = sessionId(item?.from)
    if (id && from && id !== from) valid.push({ id, from })
  }
  return valid
}

// The variable survives /clear and /resume. Check the launch argument before
// next() counts the turn, and don't bind until the prompt is accepted.
export async function handoffPrompt($: EngineInterface, text: string): Promise<Link | undefined> {
  const root = /^(\/.*)\/claude-restart\/handoff-[0-9a-f]{32}\.md$/.exec(text.trimEnd())?.[1]
  if (!root) return undefined
  const from = sessionId(await $.env.get('CLAUDE_HANDOFF_FROM'))
  if (!from || await $.session.turns() !== 0) return undefined
  const { standardDir, configDir } = await configDirs($)
  if (root !== standardDir && root !== configDir) return undefined
  const id = sessionId(await $.session.id())
  return id && id !== from ? { id, from } : undefined
}

export async function persist($: EngineInterface, link: Link) {
  if (!(await $.session.info()).transcriptPath) return
  for (let attempt = 0; attempt < 3; attempt++) {
    const held = await $.store.get(STORE_KEY, { isVersioned: true })
    const entries = links(held.value)
    const saved = entries.find(entry => entry.id === link.id) ?? link
    const recent = [saved, ...entries.filter(entry => entry.id !== link.id)].slice(0, MAX_SESSIONS)
    if ((await $.store.set(STORE_KEY, recent, { ifVersion: held.version })).isSet) return
  }
}

export async function sessionChain($: EngineInterface, id: string, launch?: Link) {
  const saved = await $.store.get(STORE_KEY).catch(() => undefined)
  const parents = new Map(links(saved).map(entry => [entry.id, entry.from]))
  if (launch?.id === id && !parents.has(id)) parents.set(id, launch.from)
  const ids = [id]
  for (let hop = 0; hop < MAX_PARENTS; hop++) {
    const from = parents.get(ids.at(-1)!)
    if (!from || ids.includes(from)) break
    const transcript = await $.session.messages({ id: from }).catch(() => undefined)
    if (!Array.isArray(transcript)) break
    ids.push(from)
  }
  return ids
}

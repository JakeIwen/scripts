// Where the rows each compaction ran over are kept: one JSON file per
// compaction under the Claude config directory, by session id, so a resumed
// session finds them too. One file each, since `$.fs.read` stops at 4 MiB.
import type { EngineInterface, SessionMessage } from 'claude-code'

import type { PromptRecord } from '../types'
import { keptCount, slimRow, type HistoryChunk } from './compaction-history'

const TIME_WIDTH = 15
export const CHUNK_NAME = new RegExp(`^\\d{${TIME_WIDTH}}\\.json$`)
export const historyRoot = (configDir: string) => `${configDir}/clean-output/history`

export async function configDirs($: EngineInterface) {
  const home = await $.env.get('HOME')
  const standardDir = home === undefined ? undefined : `${home}/.claude`
  return { standardDir, configDir: (await $.env.get('CLAUDE_CONFIG_DIR')) ?? standardDir }
}

async function historyDir($: EngineInterface, id?: string): Promise<string | undefined> {
  const { configDir } = await configDirs($)
  return configDir === undefined ? undefined : `${historyRoot(configDir)}/${id ?? await $.session.id()}`
}

/** Saves the rows the compaction from `before` to `after` ran over. */
export async function saveCompaction(
  $: EngineInterface,
  before: readonly SessionMessage[],
  after: readonly SessionMessage[],
  records: readonly PromptRecord[],
): Promise<void> {
  const dir = await historyDir($)
  const kept = keptCount(before, after)
  if (dir === undefined || kept === before.length) return
  const chunk: HistoryChunk = { rows: before.map(slimRow), kept, records: [...records] }
  // Zero-padded time, so the names sort in the order the compactions ran.
  const name = String(await $.clock.now()).padStart(TIME_WIDTH, '0')
  await $.fs.write(`${dir}/${name}.json`, JSON.stringify(chunk))
}

/** Every saved compaction of one session, oldest first; the current session by default. */
export async function loadHistory($: EngineInterface, id?: string): Promise<HistoryChunk[]> {
  const dir = await historyDir($, id)
  if (dir === undefined) return []
  const entries = await $.fs.list(dir).catch(() => [])
  const names = entries.filter(e => e.kind === 'file' && e.name.endsWith('.json')).map(e => e.name).sort()
  const chunks: HistoryChunk[] = []
  for (const name of names) {
    // A chunk that won't read or parse only loses those exchanges.
    const chunk = await $.fs.read(`${dir}/${name}`).then(text => JSON.parse(text) as HistoryChunk).catch(() => undefined)
    if (chunk && Array.isArray(chunk.rows)) chunks.push({ rows: chunk.rows, kept: chunk.kept ?? 0, records: chunk.records ?? [] })
  }
  return chunks
}

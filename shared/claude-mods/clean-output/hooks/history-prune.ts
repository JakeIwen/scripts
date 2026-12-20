import type { EngineInterface, FsEntry } from 'claude-code'
import { sessionId } from './handoff-store'
import { CHUNK_NAME, configDirs, historyRoot } from './history-store'

// Match Claude's default transcript lifetime, but bound even a busy month on
// the Pi's SD card. One scan per day is enough across all the sessions sharing it.
const DAY = 24 * 60 * 60 * 1000
const MAX_AGE = 30 * DAY
const MAX_BYTES = 64 * 1024 * 1024
const CLAIM = 'history-prune-at'

type Folder = { name: string; newest: number; bytes: number }
type Snapshot = Folder & { chunks: Map<string, FsEntry> }

export function isSessionFolder(entry: FsEntry): boolean {
  return entry.kind === 'dir' && !entry.isLink && sessionId(entry.name) !== undefined
}

/** Keep an exact allowlist: a later compaction must never join a pending eviction. */
function summarize(name: string, files: FsEntry[]): Snapshot | undefined {
  if (!files.length) return undefined
  const chunks = new Map<string, FsEntry>()
  let newest = 0
  let bytes = 0
  for (const file of files) {
    if (file.kind !== 'file' || file.isLink || !CHUNK_NAME.test(file.name)) return undefined
    chunks.set(file.name, file)
    newest = Math.max(newest, file.mtimeMs)
    bytes += file.size
  }
  return { name, newest, bytes, chunks }
}

/** Expired folders first, then just enough of the oldest remaining sessions.
 * The open session counts toward the cap even though it cannot be evicted. */
export function pruneOrder<T extends Folder>(folders: T[], current: string, now: number): T[] {
  let bytes = folders.reduce((sum, folder) => sum + folder.bytes, 0)
  const others = folders.filter(folder => sessionId(folder.name) !== current)
  const remove: T[] = []
  for (const folder of others.sort((a, b) => a.newest - b.newest)) {
    if (folder.newest >= now - MAX_AGE && bytes <= MAX_BYTES) break
    remove.push(folder)
    bytes -= folder.bytes
  }
  return remove
}

function sameChunk(before: FsEntry | undefined, after: Omit<FsEntry, 'name'>): boolean {
  return before !== undefined && after.kind === 'file' && !after.isLink &&
    before.mtimeMs === after.mtimeMs && before.size === after.size
}

async function removeUnchanged($: EngineInterface, root: string, folder: Snapshot): Promise<void> {
  const path = `${root}/${folder.name}`
  const latest = await $.fs.list(path)
  if (latest.length !== folder.chunks.size || !latest.every(f => sameChunk(folder.chunks.get(f.name), f))) return
  const current = sessionId(await $.session.id())
  if (!current || current === sessionId(folder.name)) return
  // Resolve each original name again: a link in a parent redirects even an unlink.
  // A conditional remove takes one name, never a sibling created meanwhile.
  for (const chunk of folder.chunks.values()) {
    const file = `${path}/${chunk.name}`
    const stat = await $.fs.stat(file, { resolve: true })
    if (stat.realPath !== file || !stat.version || !sameChunk(chunk, stat)) return
    if (!(await $.fs.remove(file, { ifVersion: stat.version })).isDeleted) return
  }
  // The engine refuses a nonempty directory even if a new file races this check.
  const stat = await $.fs.stat(path, { resolve: true })
  if (stat.kind !== 'dir' || stat.isLink || stat.realPath !== path || !stat.version) return
  if (!(await $.fs.list(path)).length) await $.fs.remove(path, { ifVersion: stat.version })
}

/** session.start is process-wide, not a subagent event. Never await this from it. */
export async function pruneHistory($: EngineInterface): Promise<void> {
  const now = await $.clock.now()
  const held = await $.store.get(CLAIM, { isVersioned: true })
  if (typeof held.value === 'number' && now - held.value < DAY) return
  if (!(await $.store.set(CLAIM, now, { ifVersion: held.version })).isSet) return

  const current = sessionId(await $.session.id())
  const { configDir } = await configDirs($)
  if (!current || !configDir?.startsWith('/')) return
  // Respect a symlinked config directory, but not one redirecting the mod's own tree.
  const config = await $.fs.stat(configDir, { resolve: true })
  if (!config.realPath) return
  const root = historyRoot(config.realPath)
  const stat = await $.fs.stat(root, { resolve: true })
  if (stat.kind !== 'dir' || stat.isLink || stat.realPath !== root) return

  const folders: Snapshot[] = []
  for (const entry of (await $.fs.list(root)).filter(isSessionFolder)) {
    const files = await $.fs.list(`${root}/${entry.name}`).catch(() => [])
    const folder = summarize(entry.name, files)
    if (folder) folders.push(folder)
  }
  for (const folder of pruneOrder(folders, current, now)) {
    await removeUnchanged($, root, folder).catch(() => undefined)
  }
}

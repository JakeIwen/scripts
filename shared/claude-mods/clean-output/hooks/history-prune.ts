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

export function isSessionFolder(entry: FsEntry): boolean {
  return entry.kind === 'dir' && !entry.isLink && sessionId(entry.name) !== undefined
}

/** A recursive removal must never take an unexpected file or subtree with it. */
function summarize(name: string, files: FsEntry[]): Folder | undefined {
  if (!files.length) return undefined
  let newest = 0
  let bytes = 0
  for (const file of files) {
    if (file.kind !== 'file' || file.isLink || !CHUNK_NAME.test(file.name)) return undefined
    newest = Math.max(newest, file.mtimeMs)
    bytes += file.size
  }
  return { name, newest, bytes }
}

/** Expired folders first, then just enough of the oldest remaining sessions.
 * The open session counts toward the cap even though it cannot be evicted. */
export function pruneOrder(folders: Folder[], current: string, now: number): Folder[] {
  let bytes = folders.reduce((sum, folder) => sum + folder.bytes, 0)
  const others = folders.filter(folder => sessionId(folder.name) !== current)
  const remove: Folder[] = []
  for (const folder of others.sort((a, b) => a.newest - b.newest)) {
    if (folder.newest >= now - MAX_AGE && bytes <= MAX_BYTES) break
    remove.push(folder)
    bytes -= folder.bytes
  }
  return remove
}

async function removeUnchanged($: EngineInterface, root: string, folder: Folder): Promise<void> {
  const path = `${root}/${folder.name}`
  // A compaction or a change of session during the scan can spare this folder.
  const latest = summarize(folder.name, await $.fs.list(path))
  if (!latest || latest.newest !== folder.newest || latest.bytes !== folder.bytes) return
  const current = sessionId(await $.session.id())
  if (!current || current === sessionId(folder.name)) return
  const stat = await $.fs.stat(path, { resolve: true })
  if (stat.kind !== 'dir' || stat.isLink || stat.realPath !== path) return
  await $.process.run(['rm', '-rf', '--', path], { cwd: root, env: { PATH: '/bin:/usr/bin' } })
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

  const folders: Folder[] = []
  for (const entry of (await $.fs.list(root)).filter(isSessionFolder)) {
    const files = await $.fs.list(`${root}/${entry.name}`).catch(() => [])
    const folder = summarize(entry.name, files)
    if (folder) folders.push(folder)
  }
  for (const folder of pruneOrder(folders, current, now)) {
    await removeUnchanged($, root, folder).catch(() => undefined)
  }
}

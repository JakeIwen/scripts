import type { EngineInterface, Timer } from 'claude-code'
import { configDirs, sessionChain, type Link } from './handoff-links'
import { snapshot, type Revision, type Scope } from './history-snapshot'
import { leave, type Browser } from './navigation'

// A new object is the scope generation. File revisions live inside it: an
// append must neither change a pinned run nor let an older scan publish last.
type Generation = { id: string; scope?: Scope; revision?: Revision; started: number; published: number }
export type Recall = {
  browser: Browser
  active?: Generation
  launch?: Link
  warned: Set<string>
  poll?: Timer
}

function unavailable($: EngineInterface, recall: Recall, generation: Generation) {
  if (recall.active !== generation) return
  recall.browser.entries = []
  generation.revision = undefined
  if (recall.warned.has(generation.id)) return
  recall.warned.add(generation.id)
  $.ui.toast('Session history unavailable; use Ctrl+R for native search.')
}

export async function refresh($: EngineInterface, recall: Recall) {
  const generation = recall.active
  if (!generation?.scope) return
  const sequence = ++generation.started
  const previous = generation.revision
  try {
    const result = await snapshot($, generation.scope, previous)
    if (generation !== recall.active || sequence <= generation.published) return
    generation.published = sequence
    if (result) {
      generation.revision = result.revision
      recall.browser.entries = result.entries
    }
  } catch {
    if (generation !== recall.active || sequence <= generation.published) return
    generation.published = sequence
    unavailable($, recall, generation)
  }
}

export async function bind($: EngineInterface, recall: Recall, id: string) {
  leave(recall.browser)
  recall.browser.entries = []
  const generation: Generation = { id, started: 0, published: 0 }
  recall.active = generation
  try {
    const { configDir } = await configDirs($)
    if (!configDir || !id) return unavailable($, recall, generation)
    const ids = await sessionChain($, id, recall.launch)
    if (generation !== recall.active) return
    generation.scope = { root: configDir, ids }
    await refresh($, recall)
  } catch {
    unavailable($, recall, generation)
  }
}

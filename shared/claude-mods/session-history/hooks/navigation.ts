import type { EngineInterface, PromptBox, UiKeyInput, UiKeyResult } from 'claude-code'
import { hasChip } from './pasted-text'

type Run = { snapshot: readonly string[]; index: number; savedDraft: PromptBox; expected: string }
export type Browser = { generation: number; run?: Run; entries: readonly string[] }

export function leave(browser: Browser) {
  browser.generation++
  browser.run = undefined
}

// 2.1.348 collapses both single- and multiline fills above 10,000 units.
const MAX_DRAFT = 1_000
function restorable(text: string) {
  return text.length <= MAX_DRAFT && !hasChip(text) && text === text.normalize('NFC') &&
    !/[\p{Cc}\p{Cf}\p{Cs}]/u.test(text.replace(/[\n\t]/g, ''))
}

export async function navigate(
  $: EngineInterface, browser: Browser, e: UiKeyInput, signal: AbortSignal, pass: () => Promise<UiKeyResult>,
): Promise<UiKeyResult> {
  // Absent modifiers can't be matched as false (the engine only stamps true).
  const arrow = e.key === 'up' || e.key === 'down'
  if (e.shift || e.meta || Boolean(e.ctrl) === arrow) return pass()
  const up = e.key === 'up' || e.key === 'p'
  if (e.action !== undefined && e.action !== (up ? 'history:previous' : 'history:next')) return pass()
  const generation = ++browser.generation
  if (!up && !browser.run) return pass()
  const box = await $.prompt.read().catch(() => undefined)
  if (!box || generation !== browser.generation || signal.aborted) return {}
  if (browser.run && box.text !== browser.run.expected) browser.run = undefined
  const run = browser.run
  if (!run) {
    if (!up || box.text.slice(0, box.cursor).includes('\n')) return pass()
    if (!browser.entries.length || !restorable(box.text)) return {}
  }
  const snapshot = run?.snapshot ?? browser.entries
  const savedDraft = run?.savedDraft ?? box
  const index = run ? run.index + (up ? 1 : -1) : 0
  if (index >= snapshot.length) return {}
  const target = index < 0 ? savedDraft : { text: snapshot[index]! }
  const result = await $.prompt.fill(target).catch(() => undefined)
  if (!result?.isFilled || generation !== browser.generation || signal.aborted) return {}
  if (index < 0) {
    browser.run = undefined
    if (result.text !== savedDraft.text) $.ui.toast('Session history: your draft may have changed.')
  } else {
    browser.run = { snapshot, savedDraft, index, expected: result.text }
  }
  return {}
}

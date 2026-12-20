import type { Register } from 'claude-code'
import { handoffPrompt, persist } from './handoff-links'
import { leave, navigate } from './navigation'
import { bind, refresh, type Recall } from './recall-scope'

const POLL_MS = 30_000
const AFTER_SUBMIT_MS = 300

export const register: Register = (on, options) => {
  if (options.enabled === false) return
  const recall: Recall = { browser: { generation: 0, entries: [] }, warned: new Set() }
  on('ui.key', { component: 'Prompt', key: 'up' }, ($, e, next) =>
    navigate($, recall.browser, e, next.signal, () => next(e)))
  on('ui.key', { component: 'Prompt', key: 'down' }, ($, e, next) =>
    navigate($, recall.browser, e, next.signal, () => next(e)))
  on('ui.key', { component: 'Prompt', key: 'p', ctrl: true }, ($, e, next) =>
    navigate($, recall.browser, e, next.signal, () => next(e)))
  on('ui.key', { component: 'Prompt', key: 'n', ctrl: true }, ($, e, next) =>
    navigate($, recall.browser, e, next.signal, () => next(e)))

  on('prompt.change', (_, e, next) => {
    if (e.origin.kind !== 'plugin' || e.origin.name !== 'session-history') leave(recall.browser)
    return next(e)
  })
  on('session.start', async ($, e, next) => {
    if (e.isInteractive) {
      recall.poll?.cancel()
      recall.poll = $.clock.every(POLL_MS, () => refresh($, recall))
      await bind($, recall, (await $.session.id()).toLowerCase())
    }
    return next(e)
  })
  on('session.load', async ($, e, next) => {
    const result = await next(e)
    if (result.id && recall.active) {
      const id = result.id.toLowerCase()
      if (id !== recall.active.id) await bind($, recall, id)
      else await refresh($, recall)
    }
    return result
  })
  on('prompt.submit', async ($, e, next) => {
    if (!recall.active) return next(e)
    if (e.origin.kind === 'composer') leave(recall.browser)
    const first = await handoffPrompt($, e.text).catch(() => undefined)
    const result = await next(e)
    if (result.drop !== undefined) return result
    // The history writer may append after submit has already resolved.
    $.clock.after(AFTER_SUBMIT_MS, () => refresh($, recall))
    if (first && first.id === recall.active.id) {
      recall.launch = first
      await Promise.all([bind($, recall, first.id), persist($, first).catch(() => {})])
    }
    return result
  })
}

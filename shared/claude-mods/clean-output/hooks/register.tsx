import { atom, read, update } from 'claude-code'
import type { Elements, EngineInterface, On, Register, RenderSurface } from 'claude-code'

import type { StateRead } from 'claude-code'

import type { CleanSite, CleanView, PromptRecord } from '../types'
import { parseArgs, type CleanOptions } from './clean'
import { NO_WINDOW, drawable, lastTurnKey, newestTarget, sectionKey, viewText, windowLine } from './clean-view'
import { withHistory } from './compaction-history'
import { handoffExchanges } from './handoff-parent'
import { MAX_PROMPTS, handoffPrompt, rememberPrompt } from './handoff-store'
import { pruneHistory } from './history-prune'
import { loadHistory, saveCompaction } from './history-store'
import { TYPED_KINDS, promptHead } from './prompt-kinds'
import { turnEndings } from './turn-endings'

const PANE = 'clean'
/** Asks for the keyboard, so Esc closes the pane before it reaches a running turn. */
const PANE_OPEN = { id: PANE, title: 'Clean', focus: true, closeOnEscape: true, rows: 40 } as const
/** The theme key Claude Code draws behind the person's own prompts. */
const PROMPT_BACKGROUND = 'userMessageBackground'
const EMPTY: CleanView = { label: '', sections: [] }
const NO_PROMPTS: PromptRecord[] = []
/**
 * Every read in one dispatch sees one moment, so a hook that awaited across a
 * newer `/clean` (it runs at once, mid-turn too) can't see that view by
 * reading. These two are written with `ifVersion` instead: `/clean` rewrites
 * both, so the write misses and the newer view stays.
 */
const PANE_REF = { plugin: 'clean-output', key: 'pane' } as const
const OPTIONS_REF = { plugin: 'clean-output', key: 'options' } as const
const pane = atom(PANE_REF, EMPTY)
const prompts = atom({ plugin: 'clean-output', key: 'prompts' } as const, NO_PROMPTS)
const paneWindow = atom({ plugin: 'clean-output', key: 'window' } as const, NO_WINDOW)
const NO_OPTIONS: CleanOptions | null = null
const paneOptions = atom(OPTIONS_REF, NO_OPTIONS)
const PANE_SITE: CleanSite = 'pane'
const site = atom({ plugin: 'clean-output', key: 'site' } as const, PANE_SITE)
/**
 * Counts the pane's closes that went through, in this module's own memory,
 * which every hook of one load shares: a state read could not see a close
 * landing mid-dispatch. A reload starts a fresh count, which a hook still
 * running from the old load does not see.
 */
let paneCloses = 0
/** Waits before each try: the pane draws its tree a moment after `$.ui.open` places it. */
const REVEAL_WAITS_MS = [0, 50, 100, 200, 400]

/**
 * Scrolls the pane to `target` (or its top, which still reports the window's
 * rows to the band), retrying until the tree is drawn; the end if it never is.
 * In the band, only to `target`: the band opens at its top already.
 */
async function revealNewest($: EngineInterface, target: string | undefined, where: CleanSite): Promise<void> {
  if (where === 'band' && target === undefined) return
  for (const wait of REVEAL_WAITS_MS) {
    if (wait > 0) await $.clock.sleep(wait)
    const to = target === undefined ? 'start' : { key: target }
    const moved = await $.ui.scroll(where === 'band' ? { to, block: 'start' } : { in: PANE, to, block: 'start' })
    if (moved.deny === undefined) return
  }
  if (target !== undefined && where === 'pane') await $.ui.scroll({ in: PANE, to: 'end' })
}

/** The options the open view was built from, while one is open; null otherwise. */
async function openOptions($: EngineInterface): Promise<CleanOptions | null> {
  const opts = await read($, paneOptions)
  if (opts === null) return null
  if ((await read($, site)) === 'band') return opts
  return (await isPaneListed($)) ? opts : null
}

/** Whether the engine lists the pane now (its own record, not this dispatch's state moment). */
async function isPaneListed($: EngineInterface): Promise<boolean> {
  return (await $.ui.panes()).some(p => p.id === PANE)
}

/** Forgets the open view: the pane's close does this, and the band's close button. */
async function forgetView($: EngineInterface): Promise<void> {
  await update($, paneWindow, () => NO_WINDOW)
  await update($, paneOptions, () => null)
}

/** Turn endings belong to this session; exchange views can span a handoff. */
async function sessionView($: EngineInterface, opts: CleanOptions, refresh = false): Promise<CleanView | undefined> {
  const history = await loadHistory($).catch(() => [])
  const { messages, records } = withHistory(history, await $.session.messages(), await read($, prompts))
  return opts.turns ? turnEndings(messages, records, opts) : handoffExchanges($, messages, records, opts, refresh)
}

/**
 * Closes the open view when the person sends a prompt. A mod has no key hook
 * and their first keystroke hands the keyboard to the composer, so a view
 * left open while the chat goes on can't stop Esc from interrupting the turn
 * (the band never holds the keys at all); `/clean` brings it back.
 *
 * Only the view that was open when the prompt arrived (`held`, the options as
 * read then): the write misses if a later `/clean` opened another, which stays.
 * A `/clean` landing between that write and the pane's close can still lose
 * its pane; the window is one engine call wide.
 */
async function closeView($: EngineInterface, held: StateRead<CleanOptions | null> | undefined): Promise<void> {
  if (held === undefined || held.value == null) return
  const claimed = await $.state.set(OPTIONS_REF, null, { ifVersion: held.version })
  // The band is drawn from the options alone (its window stays empty), so the
  // write closed it; clearing them again could erase a newer `/clean`'s.
  if (!claimed.isSet || (await read($, site)) === 'band') return
  // The pane's close runs the `ui.close` hook, which forgets the rest and
  // counts the close; none counted means a hook refused it and the pane
  // stays, so it gets its options back unless a newer `/clean` wrote its own.
  const closes = paneCloses
  await $.ui.close({ id: PANE }).catch(() => undefined)
  if (paneCloses === closes) await $.state.set(OPTIONS_REF, held.value, { ifVersion: claimed.version })
}

/**
 * Asks the keyboard back for a pane left open by a prompt the person didn't
 * type (a worker message, a notice, a wake-up) or by a slash command: any key
 * they pressed since `/clean` handed it to the composer, where Esc would
 * interrupt the turn that prompt starts. The engine grants it only over an
 * empty composer, so text they are writing keeps the keys. The band never
 * holds them. A pane closed before `ui.panes` answers, or while it answers,
 * stays closed; one closed after that check, in the instant before the open
 * reaches the engine, would be opened again. Focusing only a pane that is
 * still open, atomically, needs the engine's support.
 */
async function refocusPane($: EngineInterface, held: StateRead<CleanOptions | null> | undefined): Promise<void> {
  if (held === undefined || held.value == null || (await read($, site)) !== 'pane') return
  const closes = paneCloses
  if (!(await isPaneListed($)) || paneCloses !== closes) return
  await $.ui.open(PANE_OPEN)
}

/**
 * Rebuilds an open pane from the options it was opened with and moves to the
 * newest reply, so a pane left open keeps up with the session. A `/clean`
 * that rebuilt the view while this one read the session wins.
 */
async function refreshPane($: EngineInterface): Promise<void> {
  const held = await $.state.get(PANE_REF)
  const opts = await openOptions($)
  if (opts === null) return
  const view = await sessionView($, opts, true)
  if (view === undefined || JSON.stringify(view) === JSON.stringify(held.value)) return
  const written = await $.state.set(PANE_REF, view, { ifVersion: held.version })
  if (written.isSet) await revealNewest($, newestTarget(view), await read($, site))
}

/** `/clean` itself, and the record of where each prompt came from. */
function onCommand(on: On): void {
  on('session.start', async ($, e, next) => {
    await $.command.register({
      name: 'clean',
      description: 'Show the exchanges without tool calls. Args: N (last N), turns, copy, md, tools',
      // Typed mid-turn it opens at once instead of queueing behind the turn.
      immediate: true,
    })
    const started = await next(e)
    void pruneHistory($).catch(() => undefined)
    return started
  })

  // Remember where each prompt came from, so the views can tell the person's
  // own prompts from worker messages, notices and wake-ups.
  on('prompt.submit', async ($, e, next) => {
    const held = await $.state.get(OPTIONS_REF).catch(() => undefined)
    const first = e.command ? undefined : await handoffPrompt($, e.text).catch(() => undefined)
    const submitted = await next(e)
    // Persist only the text that entered, never a blocked prompt or an
    // unmasked original that another hook rewrote.
    if (submitted.drop !== undefined) return submitted
    // The person's own prompt closes the view; worker messages,
    // notices and wake-ups land while they read, and a slash command may be
    // `/clean` itself, so those keep it and ask the keyboard back. Do this
    // before taking the shared store's lock: Esc must reach the right target.
    const isTyped = !e.command && TYPED_KINDS.has(e.origin.kind)
    await (isTyped ? closeView($, held) : refocusPane($, held)).catch(() => undefined)
    if (!e.command) {
      const record: PromptRecord = { head: promptHead(submitted.text), kind: e.origin.kind }
      // A failed record only weakens the grouping; it must never hold up the prompt.
      await update($, prompts, list => [...list, record].slice(-MAX_PROMPTS)).catch(() => undefined)
      await rememberPrompt($, record, first).catch(() => undefined)
    }
    return submitted
  })

  // The summary replaces the rows before it in `$.session.messages()`; keep
  // them so the views still show those exchanges. A subagent's own
  // compaction and one computed ahead of time leave the main transcript alone.
  on('session.compact', async ($, e, next) => {
    const done = await next(e)
    if (done.skip === undefined && e.agentId === undefined && e.trigger !== 'precompute') {
      // A failed save loses those exchanges from the views; the compaction stands.
      await saveCompaction($, e.messages, done.messages, await read($, prompts)).catch(() => undefined)
    }
    return done
  })

  on('command.run', { command: 'clean' }, async ($, e) => {
    const opts = parseArgs(e.args)
    const view = await sessionView($, opts)
    if (view === undefined) return { text: 'clean: no reply found yet.' }
    if (opts.copy) {
      const copied = await $.ui.copy({ text: viewText(view, opts) })
      return { text: copied.isCopied ? `clean: copied the ${view.label}.` : `clean: copy failed (${copied.reason}).` }
    }
    // Fullscreen docks a pane beside the transcript; the band above the
    // prompt keeps the view full width there, and scrolls with the wheel.
    const where: CleanSite = e.presentation.isFullscreen ? 'band' : 'pane'
    await update($, pane, () => view)
    await update($, paneOptions, () => opts)
    await update($, paneWindow, () => NO_WINDOW)
    await update($, site, () => where)
    if (where === 'pane') {
      const opened = await $.ui.open(PANE_OPEN)
      if (!opened.isPlaced) return { text: `clean: pane not placed (${opened.reason}).` }
    }
    // The newest reply is what the person came for; a view left at the top
    // hides it below the fold. A failed scroll only leaves it at the top.
    await revealNewest($, newestTarget(view), where).catch(() => undefined)
    return {}
  })
}

/** Keeps an open pane's window and content in step with the session. */
function onPaneLife(on: On): void {
  // Every move reports the window's rows; the band below draws them, since the
  // pane's own header scrolls away with the rest of its body.
  on('ui.scroll', { requestId: PANE }, async ($, e, next) => {
    const moved = await next(e)
    if (e.component === 'Pane' && moved.deny === undefined) {
      const window = { offset: e.offset, bodyRows: e.bodyRows, contentRows: e.contentRows }
      await update($, paneWindow, () => window).catch(() => undefined)
    }
    return moved
  })

  // A sent prompt closes the view, so this serves one opened mid-turn and
  // turns that worker messages, notices and wake-ups start.
  on('turn.complete', async ($, e, next) => {
    const done = await next(e)
    // A refresh that fails leaves the pane as it was; the turn is unaffected.
    await refreshPane($).catch(() => undefined)
    return done
  })

  on('ui.close', { id: PANE }, async ($, e, next) => {
    const closed = await next(e)
    // A hook beneath that refused the close, or answered for it without
    // passing it on, kept the pane, and its view. The engine has dropped a
    // closed pane from its list by now; if a close ever lagged there, the
    // options would outlive their pane, and every reader gates on the pane.
    if (closed.deny !== undefined || (await isPaneListed($).catch(() => false))) return closed
    paneCloses += 1
    await forgetView($).catch(() => undefined)
    return closed
  })
}

/** The band above the prompt: the view itself in fullscreen, else the pane's rows line while it overflows. */
function onBand(on: On): void {
  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    if (e.props.hasSurvey) return next(e)
    const opts = await read($, paneOptions)
    if (opts !== null && (await read($, site)) === 'band') {
      const ui = $.ui.resolve(e)
      const close = (
        <ui.Button hotkey="x" plain onPress={() => void forgetView($)}>
          close
        </ui.Button>
      )
      // The band has no frame: a blank row sets it off from the transcript above.
      return (
        <ui.Box flexDirection="column" marginTop={1}>
          {cleanTree(ui, await read($, pane), opts.markdown, $, close)}
        </ui.Box>
      )
    }
    const line = windowLine(await read($, paneWindow))
    if (line === undefined) return next(e)
    const isShown = (await $.ui.panes()).some(p => p.id === PANE && p.isShown)
    if (!isShown) return next(e)
    const { Text } = $.ui.resolve(e)
    return <Text dimColor>{line}</Text>
  })
}

/**
 * The view as either site draws it: a header row (label, copy, then `ending`),
 * then each section's prompt band and its reply.
 */
function cleanTree(
  { Box, Text, Markdown, Button }: Elements[RenderSurface],
  current: CleanView,
  markdown: boolean,
  $: EngineInterface,
  ending: JSX.Element,
): JSX.Element {
  const { shown, hidden } = drawable(current.sections)
  const note = hidden > 0 ? ` · ${hidden} older not drawn (c copies all)` : ''
  return (
    <Box flexDirection="column">
      <Box>
        <Text dimColor>{(current.label || 'run /clean') + note} · </Text>
        <Button hotkey="c" plain onPress={() => void $.ui.copy({ text: viewText(current, { markdown }) })}>
          copy
        </Button>
        <Text dimColor> · </Text>
        {ending}
      </Box>
      {shown.length === 0 && <Markdown text="_Nothing to show yet._" />}
      {shown.map((section, i) => {
        const index = hidden + i
        const split = section.lastTurnAt
        return (
          <Box key={sectionKey(index)} flexDirection="column" marginTop={1}>
            <Box backgroundColor={PROMPT_BACKGROUND} paddingX={1}>
              <Text>{section.prompt}</Text>
            </Box>
            {split === undefined ? (
              <Markdown text={section.reply || '_(only tool calls so far)_'} />
            ) : (
              <Box flexDirection="column">
                <Markdown text={section.reply.slice(0, split).trimEnd()} />
                <Box key={lastTurnKey(index)} marginTop={1}>
                  <Markdown text={section.reply.slice(split)} />
                </Box>
              </Box>
            )}
          </Box>
        )
      })}
    </Box>
  )
}

/** The pane, on the main screen. */
function onPane(on: On): void {
  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const ui = $.ui.resolve(e)
    const markdown = (await read($, paneOptions))?.markdown ?? false
    return cleanTree(ui, await read($, pane), markdown, $, <ui.Text dimColor>esc closes</ui.Text>)
  })
}

export const register: Register = on => {
  onCommand(on)
  onPaneLife(on)
  onBand(on)
  onPane(on)
}

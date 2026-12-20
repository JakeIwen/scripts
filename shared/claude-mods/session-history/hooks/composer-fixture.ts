// The 2.1.348 test engine has no $.ui.key. Drive the public register callbacks
// with a synthetic terminal and a byte-addressed filesystem; never a real path.
import type { On, PromptBox, PromptChangeOrigin, PromptFillArgs, PromptOrigin, UiKeyInput } from 'claude-code'
import { register } from './register'

export const session = (n: number) => `${String(n).padStart(8, '0')}-aaaa-4aaa-baaa-000000000000`
export const current = session(1)
export const parent = session(2)
export const root = '/fixture/.claude'
export const copy = `${root}/claude-restart/handoff-${'ab12'.repeat(8)}.md`
export const row = (display: string, sessionId = current, extra = {}) =>
  JSON.stringify({ display, sessionId, project: '/same', ...extra }) + '\n'
export const box = (text: string, cursor = text.length) => ({ text, cursor })
export const link = (id: string, from: string) => ({ id, from })
export function gate() {
  let release!: () => void
  const waiting = new Promise<void>(resolve => { release = resolve })
  return { waiting, release }
}

const encode = (text: string) => new TextEncoder().encode(text)
function asBase64(bytes: Uint8Array) {
  return (bytes as Uint8Array & { toBase64(): string }).toBase64()
}

type Callback = (...args: any[]) => any
type Registration = { name: string; matcher: Record<string, unknown>; hook: Callback }
type File = { text: string; isLink?: boolean; realPath?: string; size?: number }

export class Composer {
  hooks: Registration[] = []
  id = current
  turns = 0
  from?: string
  config = root
  draft = box('')
  log: string[] = []
  fills: PromptFillArgs[] = []
  warnings: string[] = []
  reads: string[] = []
  ancestors: string[] = []
  denied = new Set<string>()
  saved: { id: string; from: string }[] = []
  conflicts = 0
  noTranscript = false
  block = false
  revision = 1
  history?: Uint8Array
  cache = new Map<string, File>()
  poll?: Callback
  delayed?: Callback
  beforeRead?: Callback
  beforeFill?: Callback
  beforeFile?: Callback
  transform?: (text: string) => string
  refuse = false

  constructor(history = '', enabled = true) {
    this.set(history)
    const on = ((name: string, match: Callback | Record<string, unknown>, hook?: Callback) => {
      this.hooks.push(typeof match === 'function' ? { name, matcher: {}, hook: match as Callback } :
        { name, matcher: match, hook: hook! })
    }) as unknown as On
    register(on, { enabled })
  }

  set(text: string) { this.history = encode(text); this.revision++ }
  start(interactive = true) {
    return this.event('session.start', { isInteractive: interactive, cwd: '/same', surface: 'terminal' }, () => ({ cwd: '/same' }))
  }
  load(id: string, skip = false) {
    return this.event('session.load', { id }, () => {
      if (skip) return { skip: 'denied' }
      this.id = id
      return { id }
    })
  }
  submit(text: string, kind: PromptOrigin['kind'] = 'composer') {
    return this.event('prompt.submit', { text, origin: { kind }, wait: false }, () => {
      if (this.block) return { drop: 'blocked' }
      this.turns++
      return { text }
    })
  }
  change(origin: PromptChangeOrigin) {
    return this.event('prompt.change', { ...this.draft, origin }, () => ({ text: this.draft.text }))
  }
  async press(key = 'up', extra: Partial<UiKeyInput> = {}) {
    const event = { component: 'Prompt', requestId: 'site:prompt', key, ...extra }
    let passed = false
    await this.event('ui.key', event, () => { passed = true; return {} })
    return passed ? 'native' : this.draft.text
  }
  private async event(name: string, event: Record<string, unknown>, bottom: Callback) {
    const match = this.hooks.find(h => h.name === name && Object.entries(h.matcher).every(([k, v]) => event[k] === v))
    const next = Object.assign(async () => bottom(), { signal: new AbortController().signal })
    return match ? match.hook(this.engine, event, next) : next()
  }
  private stat(path: string) {
    this.log.push('stat')
    const meta = { kind: 'file', mtimeMs: this.revision, realPath: path, isLink: false }
    if (path === `${this.config}/paste-cache`) return { ...meta, kind: 'dir', size: 0 }
    if (path === `${this.config}/history.jsonl` && this.history) return { ...meta, size: this.history.length }
    const file = this.cache.get(path)
    if (!file) throw new Error('Missing fixture')
    return { ...meta, size: encode(file.text).length, ...file }
  }
  private async read(path: string, range: { offset: number; length: number }) {
    this.reads.push(path)
    const bytes = path === `${this.config}/history.jsonl` ? this.history! : encode(this.cache.get(path)!.text)
    await this.beforeFile?.(path)
    return { base64: asBase64(bytes.subarray(range.offset, range.offset + range.length)) }
  }
  private async fill(target: PromptFillArgs) {
    this.fills.push(target)
    if (this.refuse) return { ...this.draft, isFilled: false }
    const result = box(this.transform?.(target.text) ?? target.text, target.cursor)
    this.draft = result
    await this.beforeFill?.()
    return { ...result, isFilled: true }
  }
  private engine = {
    env: { get: async (name: string) => ({ HOME: '/fixture', CLAUDE_CONFIG_DIR: this.config, CLAUDE_HANDOFF_FROM: this.from })[name] },
    session: {
      id: async () => this.id, turns: async () => this.turns,
      info: async () => ({ transcriptPath: this.noTranscript ? '' : '/fixture/session.jsonl' }),
      messages: async ({ id }: { id: string }) => {
        this.ancestors.push(id)
        return this.denied.has(id) ? { deny: 'different project' } : []
      },
    },
    store: {
      get: async (_: string, options?: object) => options ? { value: this.saved, version: 1 } : this.saved,
      set: async (_: string, value: typeof this.saved) => {
        if (this.conflicts-- > 0) return { isSet: false }
        this.saved = value
        return { isSet: true }
      },
    },
    clock: {
      every: (_: number, tick: Callback) => { this.poll = tick; return { cancel: () => { this.poll = undefined } } },
      after: (_: number, tick: Callback) => { this.delayed = tick },
    },
    fs: { stat: async (path: string) => this.stat(path), read: (path: string, range: { offset: number; length: number }) => this.read(path, range) },
    prompt: {
      read: async (): Promise<PromptBox> => { const saved = this.draft; await this.beforeRead?.(); return saved },
      fill: (target: PromptFillArgs) => this.fill(target),
    },
    ui: { toast: (text: string) => this.warnings.push(text) },
  }
}

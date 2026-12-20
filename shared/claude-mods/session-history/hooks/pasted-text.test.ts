import { expect, test } from 'claude-code/testing'
import { Composer, current, root, row } from './composer-fixture'
import { MiB } from './read-range'

const hash = '1234567890abcdef'
const chip = '[Pasted text #1 +3 lines]'
const path = (key = hash) => `${root}/paste-cache/${key}.txt`
const paste = (text: string, key = hash, id = 1) => row(text, current, {
  pastedContents: { 1: { id, type: 'text', contentHash: key } },
})

// protects: one substitution per original token; fails_when: $& is interpreted, an id reread, or a nested placeholder expanded; no_claim: native paste UI.
test('repeated ids expand once each, without rescanning the replacement or keeping duplicate prompts', async () => {
  const content = '$& $1 [Pasted text #2]'
  const line = paste(`typed ${chip} [Pasted text #1]`)
  const c = new Composer(row('older') + line + line)
  c.cache.set(path(), { text: content })
  await c.start()
  expect(await c.press()).toBe(`typed ${content} ${content}`)
  expect(await c.press()).toBe('older')
  expect(c.reads.filter(p => p === path()).length).toBe(2)
  const duplicate = new Composer(row('before') + row('plain') + paste(chip))
  duplicate.cache.set(path(), { text: 'plain' })
  await duplicate.start()
  expect(await duplicate.press()).toBe('plain')
  expect(await duplicate.press()).toBe('before')
})

// protects: exact reconstruction and containment; fails_when: malformed metadata or an external file is used; no_claim: atomic filesystem resolution.
test('missing, linked, escaped, invalid, inline and image-bearing entries are omitted', async () => {
  const c = new Composer(row('safe') + row(chip) + paste(chip, '../outside') + paste(chip, hash, 2) +
    paste(chip, 'f'.repeat(16)) + paste(chip, 'e'.repeat(16)) + paste(chip, 'd'.repeat(16)) +
    row('image', current, { pastedContents: { 2: { type: 'image', id: 2 } } }) +
    row('inline', current, { inlinePastes: [{ content: 'hidden', slashNameOnly: true }] }) +
    row('[Image #9]') + paste(`${chip} [Pasted text #2]`) + paste('[Pasted text #1 broken]'))
  c.cache.set(path('f'.repeat(16)), { text: 'linked', isLink: true })
  c.cache.set(path('e'.repeat(16)), { text: 'escaped', realPath: '/outside/file.txt' })
  await c.start()
  expect(await c.press()).toBe('safe')
  expect(c.reads).toEqual([`${root}/history.jsonl`])
})

// protects: pasted text cannot promote a prompt to a command; fails_when: slash or shell mode is injected; no_claim: command safety after editing.
test('paste-created commands are omitted, typed slash and bang commands stay literal', async () => {
  const c = new Composer(row('/typed') + row('!typed') + paste(chip) + paste(chip, 'f'.repeat(16)))
  c.cache.set(path(), { text: '/untouched' })
  c.cache.set(path('f'.repeat(16)), { text: '!untouched' })
  await c.start()
  expect(await c.press()).toBe('!typed')
  expect(await c.press()).toBe('/typed')
})

// protects: command safety after fill; fails_when: a hidden prefix exposes slash or bang; no_claim: command edits after recall.
test('engine-stripped prefixes exclude both paste-created and typed commands', async () => {
  const c = new Composer(row('safe') + row('​/typed') + row('\u0001!typed') +
    paste(chip) + paste(chip, 'f'.repeat(16)))
  c.cache.set(path(), { text: '​/clear' })
  c.cache.set(path('f'.repeat(16)), { text: '​!echo HELLO' })
  await c.start()
  expect(await c.press()).toBe('safe')
  expect(await c.press()).toBe('safe')
  expect(c.fills).toEqual([{ text: 'safe' }])
})

// protects: preallocation byte caps; fails_when: oversized reads happen or a repetition exceeds 256 KiB; no_claim: engine heap size.
test('UTF-8 text, cache stat size and repeated-chip expansion all count before substitution', async () => {
  const c = new Composer(row('safe') + row('字'.repeat(90_000)) + paste(chip + chip) + paste(chip, 'f'.repeat(16)))
  c.cache.set(path(), { text: 'x'.repeat(MiB / 8 + 1) })
  c.cache.set(path('f'.repeat(16)), { text: 'never read', size: MiB })
  await c.start()
  expect(c.reads).toEqual([`${root}/history.jsonl`])
  expect(await c.press()).toBe('safe')
})

// protects: independent refresh budgets; fails_when: reads or retained text exceed 4 MiB; no_claim: disk cache eviction.
test('aggregate read and text budgets stop at 4 MiB, even for discarded duplicates', async () => {
  const c = new Composer(row('older') + paste(chip).repeat(19))
  c.cache.set(path(), { text: 'x'.repeat(MiB / 4) })
  await c.start()
  expect(c.reads.filter(p => p === path()).length).toBe(16)
  expect(await c.press()).toBe('older')
  const many = new Composer(row('x'.repeat(5000)) + Array.from({ length: 419 }, (_, i) =>
    row('x'.repeat(9997) + String(i).padStart(3, '0'))).join(''))
  await many.start()
  for (let n = 0; n < 420; n++) await many.press()
  expect(many.fills.length).toBe(419)
})

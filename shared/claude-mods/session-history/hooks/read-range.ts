import type { EngineInterface } from 'claude-code'

export const MiB = 1024 * 1024
export const utf8 = new TextEncoder()
const decoder = new TextDecoder()

// The runtime documents fromBase64, but its generated tsconfig targets ES2023.
const Bytes = Uint8Array as typeof Uint8Array & { fromBase64(value: string): Uint8Array }

export async function readRange($: EngineInterface, path: string, offset: number, length: number) {
  const { base64 } = await $.fs.read(path, { as: 'bytes', offset, length })
  const bytes = Bytes.fromBase64(base64)
  if (bytes.length !== length) throw new Error('File changed during read')
  return bytes
}

export function decode(bytes: Uint8Array): string | undefined {
  const text = decoder.decode(bytes)
  // A lossy decode is not the original prompt. Check suspicious lines only.
  if (text.includes('�') || bytes[0] === 0xef) {
    const encoded = utf8.encode(text)
    if (encoded.length !== bytes.length || encoded.some((b, i) => b !== bytes[i])) return undefined
  }
  return text
}

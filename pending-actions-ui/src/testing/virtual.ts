/** Stand-in for @tanstack/react-virtual in tests.
 *
 * happy-dom has no layout, so every scroll container measures 0px high and the
 * real virtualizer renders no rows at all. This one renders every row and
 * records scrollToIndex calls. Use it at the top of a test file:
 *
 *   vi.mock('@tanstack/react-virtual', async () => await import('../testing/virtual'))
 */
import { vi } from 'vitest'

interface Options {
  count: number
  estimateSize: (index: number) => number
}

/** Every scrollToIndex call made by any list, newest last. Cleared by vi.clearAllMocks(). */
export const scrollToIndex = vi.fn()

export function useVirtualizer(options: Options) {
  let offset = 0
  const items = Array.from({ length: options.count }, (_, index) => {
    const size = options.estimateSize(index)
    const item = { index, key: index, start: offset, size, end: offset + size }
    offset += size
    return item
  })
  return {
    getVirtualItems: () => items,
    getTotalSize: () => offset,
    measureElement: () => {},
    scrollToIndex,
  }
}

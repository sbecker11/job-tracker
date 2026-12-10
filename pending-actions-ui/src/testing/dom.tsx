/** Render-and-poke helpers for component tests: React's own `act` on happy-dom,
 * the same way ConversationsView.test.tsx does it. No testing library. */
import { act, type ReactNode } from 'react'
import { createRoot, type Root } from 'react-dom/client'

export interface Mounted {
  host: HTMLDivElement
  /** Render again into the same root (new props). */
  rerender: (node: ReactNode) => Promise<void>
  unmount: () => void
}

const mounted: Root[] = []

/** Let pending promises and effects settle. */
export async function flush(rounds = 5): Promise<void> {
  for (let i = 0; i < rounds; i += 1) {
    await act(async () => {
      await Promise.resolve()
    })
  }
}

export async function mount(node: ReactNode): Promise<Mounted> {
  ;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  mounted.push(root)
  const rerender = async (next: ReactNode) => {
    await act(async () => {
      root.render(next)
    })
    await flush()
  }
  await rerender(node)
  return {
    host,
    rerender,
    unmount: () => {
      const at = mounted.indexOf(root)
      if (at >= 0) mounted.splice(at, 1)
      act(() => root.unmount())
    },
  }
}

/** Call from afterEach: unmounts everything `mount` rendered and empties the page. */
export function cleanup(): void {
  while (mounted.length) {
    const root = mounted.pop()!
    act(() => root.unmount())
  }
  document.body.innerHTML = ''
}

export async function click(el: Element, init: MouseEventInit = {}): Promise<void> {
  await act(async () => {
    el.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true, ...init }))
    el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, ...init }))
  })
  await flush()
}

/** Set a text field's value the way typing does, so React sees the change. */
export async function type(el: HTMLTextAreaElement | HTMLInputElement, value: string): Promise<void> {
  const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype
  await act(async () => {
    Object.getOwnPropertyDescriptor(proto, 'value')!.set!.call(el, value)
    el.dispatchEvent(new Event('input', { bubbles: true }))
  })
  await flush()
}

/** Pick an option of a <select> by its value. */
export async function choose(el: HTMLSelectElement, value: string): Promise<void> {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value')!.set!.call(el, value)
    el.dispatchEvent(new Event('change', { bubbles: true }))
  })
  await flush()
}

export async function pressKey(el: Element, key: string, init: KeyboardEventInit = {}): Promise<void> {
  await act(async () => {
    el.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true, ...init }))
  })
  await flush()
}

/** The button or button-styled link whose text is exactly `label`. Throws when there is none. */
export function button(root: ParentNode, label: string): HTMLElement {
  const found = findButton(root, label)
  if (!found) throw new Error(`no "${label}" button`)
  return found
}

export function findButton(root: ParentNode, label: string): HTMLElement | undefined {
  return [...root.querySelectorAll<HTMLElement>('button, a, summary, span.btn')].find(
    (el) => el.textContent?.trim() === label,
  )
}

/** A fetch Response stand-in for `vi.stubGlobal('fetch', ...)`. */
export function jsonResponse(body: unknown, ok = true, status = 200): Response {
  return { ok, status, json: async () => body, text: async () => JSON.stringify(body) } as Response
}

/** Set the page address. happy-dom starts on localhost, which the page takes to
 * mean "this browser is on the server Mac" (lib/links isClientOnServer), so folder
 * links become revealfolder:// helpers. Call `setPageUrl(OFFICE_URL)` in beforeEach
 * for the smb:// links a browser on another machine gets. */
export const OFFICE_URL = 'http://office.test:3174/'
export const SERVER_URL = 'http://127.0.0.1:3174/'
export function setPageUrl(url: string): void {
  ;(window as unknown as { happyDOM: { setURL: (u: string) => void } }).happyDOM.setURL(url)
}

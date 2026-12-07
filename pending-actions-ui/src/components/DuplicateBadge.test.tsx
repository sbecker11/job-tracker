import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { DuplicateBadge } from './DuplicateBadge'
import { cleanup, click, mount } from '../testing/dom'

/** hrefs of links whose click the component let through, so the browser would follow them. */
let followed: string[] = []
function catchNavigation(event: Event) {
  const link = event.target instanceof Element ? event.target.closest('a') : null
  if (link && !event.defaultPrevented) followed.push(link.getAttribute('href') || '')
  // happy-dom would otherwise open the link's address.
  event.preventDefault()
}

beforeEach(() => {
  followed = []
  document.addEventListener('click', catchNavigation)
})

afterEach(() => {
  document.removeEventListener('click', catchNavigation)
  cleanup()
})

function badge(host: HTMLElement): HTMLAnchorElement | null {
  return host.querySelector<HTMLAnchorElement>('a.dup-badge')
}

describe('DuplicateBadge', () => {
  it('shows nothing when the lead has no duplicates', async () => {
    const { host } = await mount(<DuplicateBadge count={0} firstDuplicateKey="acme::data engineer ii" onView={() => {}} />)
    expect(host.innerHTML).toBe('')
  })

  it('shows nothing when the count is missing', async () => {
    const { host } = await mount(<DuplicateBadge firstDuplicateKey="acme::data engineer ii" onView={() => {}} />)
    expect(host.innerHTML).toBe('')
  })

  it('shows nothing without the first duplicate to point at', async () => {
    const { host } = await mount(<DuplicateBadge count={2} onView={() => {}} />)
    expect(host.innerHTML).toBe('')
  })

  it('shows nothing when the page gives it no way to open the duplicates', async () => {
    const { host } = await mount(<DuplicateBadge count={2} firstDuplicateKey="acme::data engineer ii" />)
    expect(host.innerHTML).toBe('')
  })

  it('says "1 duplicate" for one, linked to that duplicate\'s row', async () => {
    const { host } = await mount(<DuplicateBadge count={1} firstDuplicateKey="acme::data engineer ii" onView={() => {}} />)
    const link = badge(host)!
    expect(link.textContent).toBe('1 duplicate')
    expect(link.getAttribute('href')).toBe('#lead-acme--data-engineer-ii')
    expect(link.title).toBe('1 other lead skipped as a duplicate of this one — jump to the Duplicates skipped tab')
  })

  it('says "3 duplicates" for several', async () => {
    const { host } = await mount(<DuplicateBadge count={3} firstDuplicateKey="globex::ml engineer (remote)" onView={() => {}} />)
    const link = badge(host)!
    expect(link.textContent).toBe('3 duplicates')
    expect(link.getAttribute('href')).toBe('#lead-globex--ml-engineer--remote-')
    expect(link.title).toBe('3 other leads skipped as a duplicate of this one — jump to the Duplicates skipped tab')
  })

  it('opens the duplicates on click instead of following the link', async () => {
    const onView = vi.fn()
    const { host } = await mount(<DuplicateBadge count={2} firstDuplicateKey="acme::data engineer ii" onView={onView} />)
    await click(badge(host)!)
    expect(onView).toHaveBeenCalledTimes(1)
    expect(followed).toEqual([])
  })
})

import { afterEach, describe, expect, it } from 'vitest'
import { LocalOnlyBanner } from './LocalOnlyBanner'
import { cleanup, mount } from '../testing/dom'

afterEach(() => {
  cleanup()
})

describe('LocalOnlyBanner', () => {
  it('says the server is local-only and how to fix it', async () => {
    const { host } = await mount(<LocalOnlyBanner address="127.0.0.1" />)
    const banner = host.querySelector('.banner.local-only')!
    expect(banner.getAttribute('role')).toBe('alert')
    expect(banner.textContent).toContain('listens on 127.0.0.1')
    expect(banner.querySelector('code')!.textContent).toContain('PENDING_ACTIONS_UI_HOST=::')
  })

  it('renders nothing when the server is reachable from the LAN', async () => {
    const { host } = await mount(<LocalOnlyBanner address={null} />)
    expect(host.querySelector('.banner')).toBeNull()
  })
})

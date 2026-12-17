import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import { OverviewText } from './Overview'

describe('OverviewText', () => {
  it('renders model output as text, never as HTML', () => {
    const html = renderToStaticMarkup(
      <OverviewText status={{ status: 'ready', overview_status: 'ready', overview: '<script>alert(1)</script><img src=x onerror=alert(2)>' }} />,
    )
    expect(html).not.toContain('<script>')
    expect(html).not.toContain('<img')
    expect(html).toContain('&lt;script&gt;')
  })

  it('renders nothing extra when the overview failed or is absent', () => {
    expect(renderToStaticMarkup(<OverviewText status={{ status: 'ready', overview_status: 'failed', overview: null }} />)).toContain(
      'Description unavailable',
    )
    expect(renderToStaticMarkup(<OverviewText status={{ status: 'ready', overview_status: null, overview: null }} />)).toBe('')
  })

  it('shows no spinner for a pending overview on a failed image', () => {
    expect(
      renderToStaticMarkup(<OverviewText status={{ status: 'failed', overview_status: 'pending', overview: null }} />),
    ).toBe('')
    expect(
      renderToStaticMarkup(<OverviewText status={{ status: 'ready', overview_status: 'pending', overview: null }} />),
    ).toContain('Writing a description')
  })
})

import type { ImageStatus } from './api'

/**
 * AI overview of a screenshot (M-AI). The text is model output and therefore untrusted:
 * it is rendered as a React text node only, never as HTML (the page keeps the owner key in
 * localStorage, so HTML from the model would be a stored-XSS path; spec "AI overview").
 */
export function OverviewText({
  status,
}: {
  status: Pick<ImageStatus, 'status' | 'overview' | 'overview_status'>
}) {
  if (status.overview_status === 'ready' && status.overview) {
    return <p className="overview">{status.overview}</p>
  }
  // A job given up after the thumbnail leaves the overview 'pending' on a failed image.
  if (status.overview_status === 'pending' && status.status === 'ready')
    return <p className="muted">Generating overview…</p>
  if (status.overview_status === 'pending') return null
  if (status.overview_status === 'failed') return <p className="muted">Overview unavailable.</p>
  return null // processed before M-AI, or the overview is disabled
}

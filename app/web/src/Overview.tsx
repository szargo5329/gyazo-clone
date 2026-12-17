import type { ImageStatus } from './api'

/** Placeholder lines while the worker or the model is busy. The text carries the meaning. */
export function Writing({ children }: { children: string }) {
  return (
    <>
      <div className="desc load" aria-hidden="true">
        <i />
        <i />
        <i />
        <i />
      </div>
      <p className="by">{children}</p>
    </>
  )
}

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
    return (
      <>
        <p className="desc">{status.overview}</p>
        <p className="by">Written by AI. It can be wrong.</p>
      </>
    )
  }
  // A job given up after the thumbnail leaves the overview 'pending' on a failed image.
  if (status.overview_status === 'pending' && status.status === 'ready')
    return <Writing>Writing a description…</Writing>
  if (status.overview_status === 'pending') return null
  if (status.overview_status === 'failed') return <p className="note">Description unavailable.</p>
  return null // processed before M-AI, or the overview is disabled
}

import { useEffect, useRef, useState, type ReactNode } from 'react'
import { DeleteImage } from './DeleteImage'
import { Link } from './Link'
import { OverviewText, Writing } from './Overview'
import { UploadError, stillProcessing, waitForProcessing, type ImageStatus } from './api'
import { imagePath, isImageId } from './router'
import { readKey } from './storage'

type Phase = 'working' | 'done' | 'missing' | 'error'

/** One image. Mount it with key={id}: all state belongs to that image. */
export function ImagePage({ id, askForKey }: { id: string; askForKey: (reason: string, resume: () => void) => void }) {
  const valid = isImageId(id)
  const [status, setStatus] = useState<ImageStatus | null>(null)
  const [phase, setPhase] = useState<Phase>(valid ? 'working' : 'missing')
  const [attempt, setAttempt] = useState(0)
  const [deleted, setDeleted] = useState(false)

  useEffect(() => {
    if (!valid) return
    const abort = new AbortController()
    waitForProcessing(id, { onUpdate: setStatus, signal: abort.signal }).then(
      () => setPhase('done'),
      (e: unknown) => {
        if (abort.signal.aborted) return
        setPhase(e instanceof UploadError && e.status === 404 ? 'missing' : 'error')
      },
    )
    return () => abort.abort()
  }, [id, valid, attempt])

  const retry = () => {
    setPhase('working')
    setAttempt((n) => n + 1)
  }

  if (deleted) {
    return (
      <Message title="Image deleted" alert>
        <Link className="quiet" href="/history">
          Go to your history
        </Link>
      </Message>
    )
  }
  if (phase === 'missing') {
    return (
      <Message title="Image not found">
        <p>The link may be mistyped, or the image was deleted.</p>
        <Link className="quiet" href="/">
          Go to the start page
        </Link>
      </Message>
    )
  }
  if (phase === 'error' && !status) {
    return (
      <Message title="Couldn't load this image" alert>
        <p>Check your connection and try again.</p>
        <button type="button" className="primary" onClick={retry}>
          Try again
        </button>
      </Message>
    )
  }

  const described = status?.overview_status === 'ready' && Boolean(status.overview)
  const canRetry = status && (phase === 'error' || (phase === 'done' && stillProcessing(status)))
  return (
    <main className="image" tabIndex={-1}>
      <h1 className="sr-only">Shared image</h1>
      <div className="stage">{status ? <Picture id={id} described={described} /> : <p>Loading…</p>}</div>
      <aside>
        <section aria-labelledby="overview-title">
          <p className="tag" aria-hidden="true">
            AI Overview
          </p>
          <h2 id="overview-title">
            What's in this image<span className="sr-only"> (AI Overview)</span>
          </h2>
          <div aria-live="polite" aria-busy={phase === 'working'}>
            <Description status={status} phase={phase} />
          </div>
          {canRetry && (
            <button type="button" className="quiet again" onClick={retry}>
              Check again
            </button>
          )}
        </section>
        <section>
          <h2>Share</h2>
          <CopyLink url={`${location.origin}${imagePath(id)}`} />
          <div className="acts">
            <a className="quiet" href={`/i/${id}`} target="_blank" rel="noreferrer">
              Open image only
            </a>
            {readKey() && (
              <DeleteImage id={id} text="Delete" askForKey={askForKey} onDeleted={() => setDeleted(true)} />
            )}
          </div>
        </section>
        {status && <Details status={status} />}
      </aside>
    </main>
  )
}

function Message({ title, alert, children }: { title: string; alert?: boolean; children: ReactNode }) {
  return (
    <main className="message" tabIndex={-1}>
      <div className="target corners" role={alert ? 'alert' : undefined}>
        <h1>{title}</h1>
        {children}
      </div>
    </main>
  )
}

function Picture({ id, described }: { id: string; described: boolean }) {
  const [state, setState] = useState<'loading' | 'shown' | 'failed'>('loading')
  if (state === 'failed') {
    return (
      <div className="stage-note" role="alert">
        <p>The image didn't load.</p>
        <button type="button" className="quiet" onClick={() => setState('loading')}>
          Try again
        </button>
      </div>
    )
  }
  return (
    <div className={state === 'loading' ? 'frame corners loading' : 'frame corners'}>
      <img
        src={`/i/${id}`}
        alt={described ? "Shared image, described under What's in this image" : 'Shared image, no description available'}
        onLoad={() => setState('shown')}
        onError={() => setState('failed')}
      />
    </div>
  )
}

function Description({ status, phase }: { status: ImageStatus | null; phase: Phase }) {
  if (!status) return <Writing>Loading…</Writing>
  if (phase === 'error') return <p className="note">Lost the connection while waiting for the description.</p>
  if (status.status === 'pending') {
    if (phase === 'working') return <Writing>Processing the image…</Writing>
    return <p className="note">Still processing. The link already works.</p>
  }
  if (phase === 'done' && stillProcessing(status)) return <p className="note">The description isn't ready yet.</p>
  if (status.status === 'failed' && status.overview_status !== 'ready')
    return <p className="note">This image couldn't be processed, so it has no description. The link still works.</p>
  if (!status.overview_status) return <p className="note">No description for this image.</p>
  return <OverviewText status={status} />
}

function CopyLink({ url }: { url: string }) {
  const [result, setResult] = useState<'copied' | 'failed' | null>(null)
  const field = useRef<HTMLInputElement>(null)

  useEffect(() => {
    if (result !== 'copied') return
    const timer = setTimeout(() => setResult(null), 1500)
    return () => clearTimeout(timer)
  }, [result])

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(url)
      setResult('copied')
    } catch {
      // No clipboard permission, or plain http: leave the link selected for Ctrl+C.
      field.current?.focus()
      field.current?.select()
      setResult('failed')
    }
  }

  return (
    <>
      <div className="link">
        <input ref={field} readOnly value={url} aria-label="Link to this page" onFocus={(e) => e.target.select()} />
        <button type="button" className="primary" onClick={() => void copy()}>
          {result === 'copied' ? 'Copied' : 'Copy link'}
        </button>
      </div>
      <p className={result === 'failed' ? 'by' : 'sr-only'} role="status">
        {result === 'copied' && 'Link copied'}
        {result === 'failed' && "Couldn't copy. The link is selected: press Ctrl+C."}
      </p>
    </>
  )
}

function Details({ status }: { status: ImageStatus }) {
  const size = [
    status.width && status.height ? `${status.width} × ${status.height}` : null,
    status.size ? formatBytes(status.size) : null,
  ].filter(Boolean)
  return (
    <dl>
      {size.length > 0 && (
        <>
          <dt>Size</dt>
          <dd>{size.join(', ')}</dd>
        </>
      )}
      {status.content_type && (
        <>
          <dt>Type</dt>
          <dd>{TYPE_NAMES[status.content_type] ?? status.content_type}</dd>
        </>
      )}
    </dl>
  )
}

const TYPE_NAMES: Record<string, string> = {
  'image/png': 'PNG',
  'image/jpeg': 'JPEG',
  'image/gif': 'GIF',
  'image/webp': 'WebP',
}

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} bytes`
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

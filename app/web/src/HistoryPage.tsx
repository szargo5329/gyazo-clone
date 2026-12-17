import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { DeleteImage } from './DeleteImage'
import { Link } from './Link'
import { UploadError, listImages, type HistoryItem } from './api'
import { caption } from './recent'
import { imagePath } from './router'
import { readKey } from './storage'

type Props = { askForKey: (reason: string, resume: () => void) => void }
type Phase = 'loading' | 'ready' | 'error' | 'rejected'

/** Every upload, newest first (D-048). Mount it with a new key after the owner key changes. */
export function HistoryPage({ askForKey }: Props) {
  const [hasKey] = useState(() => readKey() !== '')
  const [items, setItems] = useState<HistoryItem[]>([])
  const [cursor, setCursor] = useState<string | null>(null)
  const [phase, setPhase] = useState<Phase>('loading')
  const [limited, setLimited] = useState<string | null>(null) // the rate-limit message, if that was the error
  const [notice, setNotice] = useState('')
  const main = useRef<HTMLElement>(null)
  const abort = useRef<AbortController | null>(null)

  const load = useCallback(async (from: string | null) => {
    abort.current?.abort()
    const { signal } = (abort.current = new AbortController())
    try {
      const page = await listImages(readKey(), from, fetch, signal)
      if (signal.aborted) return
      setItems((shown) => (from ? [...shown, ...page.items] : page.items))
      setCursor(page.next_cursor)
      setPhase('ready')
    } catch (e) {
      if (signal.aborted) return
      const rejected = e instanceof UploadError && e.status === 401
      if (rejected) setItems([])
      setLimited(e instanceof UploadError && e.status === 429 ? e.message : null)
      setPhase(rejected ? 'rejected' : 'error')
    }
  }, [])

  useEffect(() => {
    if (hasKey) void load(null)
    return () => abort.current?.abort()
  }, [hasKey, load])

  const more = () => {
    setPhase('loading')
    void load(cursor)
  }

  if (!hasKey || phase === 'rejected') {
    const reason = hasKey ? 'That upload key was rejected.' : 'Add your key to see your uploads.'
    return (
      <Message title="History">
        <p role={hasKey ? 'alert' : undefined}>{reason}</p>
        <button type="button" className="primary" onClick={() => askForKey(reason, () => {})}>
          {hasKey ? 'Change key' : 'Add key'}
        </button>
      </Message>
    )
  }
  if (phase === 'error' && items.length === 0) {
    return (
      <Message title={limited ? 'Too many requests' : "Couldn't load your history"}>
        <p role="alert">{limited ? 'Wait a minute, then try again.' : 'Check your connection and try again.'}</p>
        <button type="button" className="primary" onClick={more}>
          Try again
        </button>
      </Message>
    )
  }
  if (phase === 'ready' && items.length === 0 && !cursor) {
    return (
      <Message title="No uploads yet">
        <p role="status">{notice || 'Images you upload appear here, from any app that uses your key.'}</p>
        <Link className="quiet" href="/">
          Upload an image
        </Link>
      </Message>
    )
  }

  return (
    <main className="history" tabIndex={-1} ref={main}>
      <h1>History</h1>
      <p className="sr-only" role="status">
        {phase === 'loading' ? 'Loading…' : notice}
      </p>
      <ul className="recent">
        {items.map((item) => (
          <Upload
            key={item.id}
            item={item}
            askForKey={askForKey}
            onDeleted={() => {
              setItems((shown) => shown.filter(({ id }) => id !== item.id))
              setNotice('Image deleted.')
              main.current?.focus({ preventScroll: true }) // its button is gone
            }}
          />
        ))}
      </ul>
      {phase === 'loading' && <p className="note">Loading…</p>}
      {phase === 'error' && (
        <p className="error" role="alert">
          {limited ?? "Couldn't load more. Check your connection and try again."}
        </p>
      )}
      {phase !== 'loading' && cursor && (
        <button type="button" className="quiet more" onClick={more}>
          Load more
        </button>
      )}
    </main>
  )
}

function Message({ title, children }: { title: string; children: ReactNode }) {
  return (
    <main className="message" tabIndex={-1}>
      <div className="target corners">
        <h1>{title}</h1>
        {children}
      </div>
    </main>
  )
}

type UploadProps = Props & { item: HistoryItem; onDeleted: () => void }

function Upload({ item, askForKey, onDeleted }: UploadProps) {
  const [broken, setBroken] = useState(false) // for example, its signed link expired
  const date = new Date(item.created_at).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })
  const unfinished = item.status === 'deleting'
  const body = (
    <>
      <span className="thumb">
        {item.thumbnail_url && !broken && <img src={item.thumbnail_url} alt="" onError={() => setBroken(true)} />}
      </span>
      <span className="caption">{item.status === 'deleting' ? "The delete didn't finish" : caption(item)}</span>
    </>
  )
  return (
    <li>
      {unfinished ? (
        <div className="shot">{body}</div>
      ) : (
        <Link className="shot" href={imagePath(item.id)}>
          {body}
        </Link>
      )}
      <div className="meta">
        <time dateTime={item.created_at}>{date}</time>
        <DeleteImage
          id={item.id}
          text={unfinished ? 'Finish deleting' : 'Delete'}
          label={`${unfinished ? 'Finish deleting' : 'Delete'} image from ${date}`}
          askForKey={askForKey}
          onDeleted={onDeleted}
        />
      </div>
    </li>
  )
}

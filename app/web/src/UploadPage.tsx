import { useCallback, useEffect, useRef, useState } from 'react'
import { Link } from './Link'
import { ACCEPTED_TYPES, UploadError, pickImage, uploadImage, type ImageStatus } from './api'
import { RECENT_SHOWN, caption, loadRecent } from './recent'
import { imagePath, navigate } from './router'
import { addRecent, dropRecent, readKey, readRecent } from './storage'

type Props = {
  /** Opens the key dialog; resume runs once a key is saved, and never if it's cancelled. */
  askForKey: (reason: string, resume: () => void) => void
  /** True while the key dialog is open: pastes belong to its input, drops are ignored. */
  paused: boolean
}

const hasFiles = (e: DragEvent) => e.dataTransfer?.types.includes('Files') ?? false

export function UploadPage({ askForKey, paused }: Props) {
  const [uploading, setUploading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [dragging, setDragging] = useState(false)
  const input = useRef<HTMLInputElement>(null)
  const busy = useRef(false)
  const mounted = useRef(false)

  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
    }
  }, [])

  const send = useCallback(
    async function send(file: File | null): Promise<void> {
      if (busy.current) return
      setError(null)
      if (!file) {
        setError('Choose a PNG, JPEG, GIF or WebP image.')
        return
      }
      const key = readKey()
      if (!key) {
        askForKey('Add your key to upload this image.', () => void send(file))
        return
      }
      busy.current = true
      setUploading(true)
      try {
        const { id } = await uploadImage(file, key)
        addRecent(id)
        // Only if the owner is still here: don't pull them off a page they opened meanwhile.
        if (mounted.current) navigate(imagePath(id))
      } catch (e) {
        if (!mounted.current) return
        if (e instanceof UploadError && e.status === 401) askForKey(e.message, () => void send(file))
        else setError(e instanceof UploadError ? e.message : 'Upload failed. Check your connection and try again.')
      } finally {
        busy.current = false
        setUploading(false)
      }
    },
    [askForKey],
  )

  // Paste or drop anywhere on the page (the Gyazo flow: screenshot → Ctrl+V). Listening on
  // the window also stops a near miss from replacing the page with the dropped file, so the
  // drag listeners stay on while the dialog is open.
  useEffect(() => {
    const onPaste = (e: ClipboardEvent) => {
      if (paused) return
      const file = pickImage(e.clipboardData?.files)
      if (file) {
        e.preventDefault()
        void send(file)
      }
    }
    const onDragOver = (e: DragEvent) => {
      if (!hasFiles(e)) return
      e.preventDefault()
      if (!paused) setDragging(true)
    }
    const onDragLeave = (e: DragEvent) => {
      if (e.relatedTarget === null) setDragging(false) // left the window, not just an element
    }
    const onDrop = (e: DragEvent) => {
      if (!hasFiles(e)) return
      e.preventDefault()
      setDragging(false)
      if (!paused) void send(pickImage(e.dataTransfer?.files))
    }
    window.addEventListener('paste', onPaste)
    window.addEventListener('dragover', onDragOver)
    window.addEventListener('dragleave', onDragLeave)
    window.addEventListener('drop', onDrop)
    return () => {
      window.removeEventListener('paste', onPaste)
      window.removeEventListener('dragover', onDragOver)
      window.removeEventListener('dragleave', onDragLeave)
      window.removeEventListener('drop', onDrop)
    }
  }, [send, paused])

  return (
    <main className="upload" tabIndex={-1}>
      <div className={dragging ? 'target corners dragging' : 'target corners'}>
        <h1>Paste a screenshot</h1>
        <p>You get a link to share, and a short description of what's in it.</p>
        <div className="row">
          <kbd>Ctrl + V</kbd>
          <span>or drop a file here</span>
          {/* Its click area covers the whole target (index.css), so no control nests in another. */}
          <button
            type="button"
            className="primary choose"
            aria-disabled={uploading}
            onClick={() => {
              if (!busy.current) input.current?.click()
            }}
          >
            {uploading ? 'Uploading…' : 'Choose a file'}
          </button>
        </div>
        <p className="error" role="alert">
          {error}
        </p>
        <p className="sr-only" role="status">
          {uploading && 'Uploading…'}
        </p>
      </div>
      <input
        ref={input}
        type="file"
        accept={ACCEPTED_TYPES.join(',')}
        aria-label="Image file"
        hidden
        onChange={(e) => {
          const { files } = e.target
          if (files?.length) void send(pickImage(files))
          e.target.value = '' // choosing the same file again must fire change again
        }}
      />
      <Recent />
    </main>
  )
}

function Recent() {
  // undefined = still loading: the slots are there at once, so nothing shifts when they fill.
  const [items, setItems] = useState<{ id: string; status?: ImageStatus | null }[]>(() =>
    readRecent()
      .slice(0, RECENT_SHOWN)
      .map((id) => ({ id })),
  )

  useEffect(() => {
    let stale = false
    void loadRecent(readRecent()).then(({ items, gone }) => {
      dropRecent(gone)
      if (!stale) setItems(items)
    })
    return () => {
      stale = true
    }
  }, [])

  if (items.length === 0) return null
  return (
    <section>
      <h2>
        Your recent uploads <span>Saved in this browser only</span>
      </h2>
      <ul className="recent">
        {items.map(({ id, status }) => (
          <li key={id}>
            <Link className="shot" href={imagePath(id)}>
              <span className="thumb">{status?.thumbnail_url && <img src={status.thumbnail_url} alt="" />}</span>
              <span className="caption">{caption(status)}</span>
            </Link>
          </li>
        ))}
      </ul>
    </section>
  )
}

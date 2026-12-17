import { useEffect, useRef, useState } from 'react'
import { UploadError, deleteImage } from './api'
import { dropRecent, readKey } from './storage'

type Props = {
  id: string
  /** Button text, and the accessible name when several buttons share that text. */
  text: string
  label?: string
  /** Opens the key dialog. After saving, the owner presses Delete again. */
  askForKey: (reason: string, resume: () => void) => void
  onDeleted: () => void
}

/** Delete button with a confirmation. Hiding it is a courtesy: the API checks the key (D-048). */
export function DeleteImage({ id, text, label, askForKey, onDeleted }: Props) {
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const dialog = useRef<HTMLDialogElement>(null)

  useEffect(() => {
    const el = dialog.current
    if (!el || el.open === open) return
    if (open) el.showModal()
    else el.close()
  }, [open])

  const remove = async () => {
    setBusy(true)
    setError(null)
    try {
      await deleteImage(id, readKey())
    } catch (e) {
      setBusy(false)
      if (e instanceof UploadError && e.status === 401) {
        setOpen(false)
        askForKey(e.message, () => {})
      } else {
        const limited = e instanceof UploadError && e.status === 429
        setError(limited ? e.message : "The delete didn't finish. Try again to complete it.")
      }
      return
    }
    setBusy(false)
    setOpen(false)
    dropRecent([id])
    onDeleted()
  }

  return (
    <>
      <button
        type="button"
        className="quiet danger"
        aria-label={label}
        onClick={() => {
          setError(null)
          setOpen(true)
        }}
      >
        {text}
      </button>
      <dialog ref={dialog} aria-label="Delete this image?" onClose={() => setOpen(false)}>
        {open && (
          <>
            <h2>Delete this image?</h2>
            <p>Its links stop working. You can't undo this from the app.</p>
            <p className="error" role="alert">
              {error}
            </p>
            <div className="acts">
              <button type="button" className="quiet" onClick={() => setOpen(false)}>
                Cancel
              </button>
              <button type="button" className="primary destroy" disabled={busy} onClick={() => void remove()}>
                {busy ? 'Deleting…' : 'Delete image'}
              </button>
            </div>
          </>
        )}
      </dialog>
    </>
  )
}

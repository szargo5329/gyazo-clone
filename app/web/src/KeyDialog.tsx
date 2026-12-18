import { useEffect, useRef, type FormEvent } from 'react'
import { readKey } from './storage'

type Props = {
  open: boolean
  /** Why the dialog opened by itself (a missing or rejected key). */
  reason: string | null
  onSave: (key: string) => void
  onClose: () => void
}

export function KeyDialog({ open, reason, onSave, onClose }: Props) {
  const dialog = useRef<HTMLDialogElement>(null)

  useEffect(() => {
    const el = dialog.current
    if (!el || el.open === open) return
    // showModal brings the focus trap, Esc to close and focus return.
    if (open) el.showModal()
    else el.close()
  }, [open])

  const submit = (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault()
    onSave(String(new FormData(e.currentTarget).get('key') ?? '').trim())
  }

  return (
    <dialog ref={dialog} aria-labelledby="key-title" onClose={onClose}>
      {open && (
        <form onSubmit={submit}>
          <h2 id="key-title">Upload key</h2>
          {reason && (
            <p className="error" id="key-reason">
              {reason}
            </p>
          )}
          <label>
            Key
            <input
              name="key"
              type="password"
              autoComplete="off"
              placeholder="Paste your key"
              defaultValue={readKey()}
              required={reason !== null}
              aria-describedby={reason ? 'key-reason key-help' : 'key-help'}
            />
          </label>
          <small id="key-help">Needed to upload, see your history and delete. Anyone with a link can view the image.</small>
          <div className="acts">
            <button className="primary">Save key</button>
            <button type="button" className="quiet" onClick={onClose}>
              Cancel
            </button>
          </div>
        </form>
      )}
    </dialog>
  )
}

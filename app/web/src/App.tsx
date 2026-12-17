import { useCallback, useEffect, useRef, useState } from 'react'
import { HistoryPage } from './HistoryPage'
import { ImagePage } from './ImagePage'
import { KeyDialog } from './KeyDialog'
import { Link } from './Link'
import { UploadPage } from './UploadPage'
import { parseRoute, usePathname } from './router'
import { readKey, saveKey } from './storage'
import { useTheme } from './theme'

export default function App() {
  const pathname = usePathname()
  const route = parseRoute(pathname)
  const [theme, toggleTheme] = useTheme()
  const [dialog, setDialog] = useState<{ reason: string | null } | null>(null)
  const [keyVersion, setKeyVersion] = useState(0) // remounts the history with the new key
  const resume = useRef<(() => void) | null>(null)

  const askForKey = useCallback((reason: string, then: () => void) => {
    resume.current = then
    setDialog({ reason })
  }, [])

  const closeDialog = useCallback(() => {
    resume.current = null
    setDialog(null)
  }, [])

  const onSave = (key: string) => {
    const then = resume.current
    saveKey(key)
    setKeyVersion((n) => n + 1)
    closeDialog()
    then?.()
  }

  useEffect(() => {
    document.title = { image: 'Shared image · gyazo-clone', history: 'History · gyazo-clone', upload: 'gyazo-clone' }[
      route.page
    ]
  }, [route.page])

  // After an in-app page change, move focus to the new page, as a full load would.
  const shown = useRef(pathname)
  useEffect(() => {
    if (shown.current === pathname) return
    shown.current = pathname
    document.querySelector('main')?.focus({ preventScroll: true })
  }, [pathname])

  return (
    <>
      <header>
        <Link className="brand" href="/">
          <i className="corners" aria-hidden="true" />
          gyazo-clone
        </Link>
        <div className="tools">
          {route.page !== 'upload' && (
            <Link className="quiet" href="/">
              New upload
            </Link>
          )}
          {/* A visitor of a shared image has no key, and no use for this link. */}
          {(route.page === 'upload' || (route.page === 'image' && readKey())) && (
            <Link className="quiet" href="/history">
              History
            </Link>
          )}
          <button type="button" className="quiet" onClick={() => setDialog({ reason: null })}>
            Upload key
          </button>
          <button
            type="button"
            className="quiet"
            aria-label={`Theme: switch to ${theme === 'dark' ? 'light' : 'dark'}`}
            onClick={toggleTheme}
          >
            Theme
          </button>
        </div>
      </header>
      {route.page === 'image' ? (
        <ImagePage key={route.id} id={route.id} askForKey={askForKey} />
      ) : route.page === 'history' ? (
        <HistoryPage key={keyVersion} askForKey={askForKey} />
      ) : (
        <UploadPage askForKey={askForKey} paused={dialog !== null} />
      )}
      <KeyDialog open={dialog !== null} reason={dialog?.reason ?? null} onSave={onSave} onClose={closeDialog} />
    </>
  )
}

import { useCallback, useEffect, useRef, useState } from 'react'
import { ImagePage } from './ImagePage'
import { KeyDialog } from './KeyDialog'
import { Link } from './Link'
import { UploadPage } from './UploadPage'
import { parseRoute, usePathname } from './router'
import { saveKey } from './storage'
import { useTheme } from './theme'

export default function App() {
  const pathname = usePathname()
  const route = parseRoute(pathname)
  const [theme, toggleTheme] = useTheme()
  const [dialog, setDialog] = useState<{ reason: string | null } | null>(null)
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
    closeDialog()
    then?.()
  }

  useEffect(() => {
    document.title = route.page === 'image' ? 'Shared image · gyazo-clone' : 'gyazo-clone'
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
          {route.page === 'image' && (
            <Link className="quiet" href="/">
              New upload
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
        <ImagePage key={route.id} id={route.id} />
      ) : (
        <UploadPage askForKey={askForKey} paused={dialog !== null} />
      )}
      <KeyDialog open={dialog !== null} reason={dialog?.reason ?? null} onSave={onSave} onClose={closeDialog} />
    </>
  )
}

// Three routes don't need a routing library: "/" uploads, "/v/<id>" shows one image,
// "/history" lists all uploads (owner key).

import { useSyncExternalStore } from 'react'

export type Route = { page: 'upload' } | { page: 'history' } | { page: 'image'; id: string }

const IMAGE_ID = /^[0-9A-Za-z]{22}$/ // same shape as the API's IDs (images.py)

export function isImageId(value: unknown): value is string {
  return typeof value === 'string' && IMAGE_ID.test(value)
}

export function parseRoute(pathname: string): Route {
  if (pathname === '/history') return { page: 'history' }
  const id = /^\/v\/([^/]+)$/.exec(pathname)?.[1]
  return id === undefined ? { page: 'upload' } : { page: 'image', id }
}

export const imagePath = (id: string) => `/v/${id}`

const NAVIGATED = 'gyazo:navigated'

export function navigate(path: string): void {
  if (path !== location.pathname) history.pushState(null, '', path)
  window.dispatchEvent(new Event(NAVIGATED))
  window.scrollTo(0, 0)
}

function subscribe(onChange: () => void): () => void {
  window.addEventListener('popstate', onChange) // browser back and forward
  window.addEventListener(NAVIGATED, onChange)
  return () => {
    window.removeEventListener('popstate', onChange)
    window.removeEventListener(NAVIGATED, onChange)
  }
}

export const usePathname = () => useSyncExternalStore(subscribe, () => location.pathname)

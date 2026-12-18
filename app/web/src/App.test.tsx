// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App from './App'
import type { ImageStatus } from './api'
import { KEY_STORAGE, RECENT_CAP, RECENT_STORAGE, THEME_STORAGE, addRecent, readRecent } from './storage'

const KEY = 'fake'.repeat(5)
const id = (letter: string) => letter.repeat(22)
const A = id('A')
const B = id('B')

const image = (over: Partial<ImageStatus> = {}): ImageStatus => ({
  id: A,
  status: 'ready',
  content_type: 'image/png',
  size: 86016,
  width: 1280,
  height: 800,
  thumbnail_url: null,
  overview: 'A terminal with three pods.',
  overview_status: 'ready',
  ...over,
})
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status })
const png = () => new File([new Uint8Array([1])], 'a.png', { type: 'image/png' })

/** The fake API: images by ID, plus how POST /upload answers. */
let images: Record<string, ImageStatus | 'offline'>
let onUpload: (key: string) => Response
let uploads: string[]

beforeEach(() => {
  images = {}
  uploads = []
  onUpload = () => json({ id: A, url: `http://h/i/${A}`, page_url: `http://h/v/${A}` }, 201)
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      if (url === '/upload') {
        const key = new Headers(init?.headers).get('X-API-Key') ?? ''
        uploads.push(key)
        return onUpload(key)
      }
      const found = images[url.replace('/api/images/', '')]
      if (found === 'offline') throw new TypeError('network down')
      return found ? json(found) : json({ detail: 'not found' }, 404)
    }),
  )
  vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }))
  vi.stubGlobal('scrollTo', () => {})
  // jsdom has no showModal/close; the real ones are checked in a browser.
  HTMLDialogElement.prototype.showModal = function () {
    this.setAttribute('open', '')
  }
  HTMLDialogElement.prototype.close = function () {
    this.removeAttribute('open')
    this.dispatchEvent(new Event('close'))
  }
})

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
  localStorage.clear()
  delete document.documentElement.dataset.theme
})

function open(path: string) {
  history.replaceState(null, '', path)
  return render(<App />)
}

function paste(file = png()) {
  const event = new Event('paste', { bubbles: true, cancelable: true })
  Object.assign(event, { clipboardData: { files: [file] } })
  act(() => void window.dispatchEvent(event))
}

const dialog = () => screen.queryByRole('dialog')

describe('routing', () => {
  it('shows the image page on a direct load of /v/<id>', async () => {
    images[A] = image()
    const { container } = open(`/v/${A}`)
    expect(await screen.findByText('A terminal with three pods.')).toBeTruthy()
    expect(screen.getByText('Written by AI. It can be wrong.')).toBeTruthy()
    expect(container.querySelector('.frame img')?.getAttribute('src')).toBe(`/i/${A}`)
    expect(screen.getByRole('link', { name: 'Open image only' }).getAttribute('href')).toBe(`/i/${A}`)
    expect(screen.getByText('1280 × 800, 84 KB')).toBeTruthy()
    expect(screen.getByText('PNG')).toBeTruthy()
    expect(document.title).not.toContain(A)
  })

  it('moves between pages without a reload and follows back and forward', async () => {
    images[A] = image()
    open(`/v/${A}`)
    await screen.findByText('A terminal with three pods.')
    fireEvent.click(screen.getByRole('link', { name: 'New upload' }))
    expect(location.pathname).toBe('/')
    expect(screen.getByRole('heading', { name: 'Paste a screenshot' })).toBeTruthy()
    expect(document.activeElement?.tagName).toBe('MAIN')

    act(() => history.back())
    expect(await screen.findByText('A terminal with three pods.')).toBeTruthy()
    act(() => history.forward())
    expect(await screen.findByRole('heading', { name: 'Paste a screenshot' })).toBeTruthy()
  })

  it('leaves modified clicks on links to the browser', () => {
    open(`/v/${A}`)
    const link = screen.getByRole('link', { name: 'New upload' })
    link.addEventListener('click', (e) => e.preventDefault()) // jsdom can't open tabs
    fireEvent.click(link, { ctrlKey: true })
    expect(location.pathname).toBe(`/v/${A}`)
  })
})

describe('image page states', () => {
  it('shows "not found" for an unknown ID', async () => {
    open(`/v/${A}`)
    expect(await screen.findByRole('heading', { name: 'Image not found' })).toBeTruthy()
  })

  it('never asks the API about a malformed ID', () => {
    open('/v/not-an-id')
    expect(screen.getByRole('heading', { name: 'Image not found' })).toBeTruthy()
    expect(fetch).not.toHaveBeenCalled()
  })

  it('labels the description as an AI Overview', async () => {
    images[A] = image()
    const { container } = open(`/v/${A}`)
    await screen.findByText('A terminal with three pods.')
    const heading = container.querySelector('aside h2')
    expect(heading?.textContent).toBe("What's in this image (AI Overview)") // the tag's words, for screen readers
    expect(heading?.closest('section')?.getAttribute('aria-labelledby')).toBe(heading?.id)
    const tag = container.querySelector('aside .tag')
    expect(tag?.textContent?.trim()).toBe('AI Overview')
    expect(tag?.getAttribute('aria-hidden')).toBe('true') // read once, in the heading
  })

  it('offers a retry after a network error', async () => {
    images[A] = 'offline'
    open(`/v/${A}`)
    expect(await screen.findByRole('heading', { name: "Couldn't load this image" })).toBeTruthy()
    images[A] = image()
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    expect(await screen.findByText('A terminal with three pods.')).toBeTruthy()
  })

  it('goes from processing to writing to the description', async () => {
    vi.useFakeTimers()
    const tick = () => act(() => vi.advanceTimersByTimeAsync(1000))
    images[A] = image({ status: 'pending', overview: null, overview_status: null, width: null, height: null })
    const { container } = open(`/v/${A}`)
    await act(() => vi.advanceTimersByTimeAsync(0))
    expect(screen.getByText('Processing the image…')).toBeTruthy()
    expect(container.querySelector('.frame img')).toBeTruthy() // the image shows regardless
    images[A] = image({ overview: null, overview_status: 'pending' })
    await tick()
    const writing = screen.getByText('Writing a description…')
    expect(writing.closest('[aria-live="polite"]')).toBeTruthy()
    images[A] = image()
    await tick()
    expect(screen.getByText('A terminal with three pods.')).toBeTruthy()
  })

  it('stops polling after a while and lets the visitor check again', async () => {
    vi.useFakeTimers()
    images[A] = image({ status: 'pending', overview: null, overview_status: null })
    open(`/v/${A}`)
    await act(() => vi.advanceTimersByTimeAsync(60_000))
    expect(screen.getByText('Still processing. The link already works.')).toBeTruthy()
    expect(fetch).toHaveBeenCalledTimes(45)
    images[A] = image()
    fireEvent.click(screen.getByRole('button', { name: 'Check again' }))
    await act(() => vi.advanceTimersByTimeAsync(0))
    expect(screen.getByText('A terminal with three pods.')).toBeTruthy()
  })

  it('keeps the image when the connection drops while waiting', async () => {
    vi.useFakeTimers()
    images[A] = image({ overview: null, overview_status: 'pending' })
    const { container } = open(`/v/${A}`)
    await act(() => vi.advanceTimersByTimeAsync(0))
    images[A] = 'offline'
    await act(() => vi.advanceTimersByTimeAsync(1000))
    expect(screen.getByText(/Lost the connection/)).toBeTruthy()
    expect(container.querySelector('.frame img')).toBeTruthy()
  })

  it('stops polling when the visitor leaves the page', async () => {
    vi.useFakeTimers()
    images[A] = image({ status: 'pending' })
    open(`/v/${A}`)
    await act(() => vi.advanceTimersByTimeAsync(0))
    fireEvent.click(screen.getByRole('link', { name: 'New upload' }))
    await act(() => vi.advanceTimersByTimeAsync(10_000))
    expect(fetch).toHaveBeenCalledTimes(1)
  })

  it.each([
    [{ status: 'failed', overview: null, overview_status: 'pending' } as const, /couldn't be processed/],
    [{ overview: null, overview_status: 'failed' } as const, 'Description unavailable.'],
    [{ overview: null, overview_status: null } as const, 'No description for this image.'],
  ])('explains a missing description: %o', async (over, text) => {
    images[A] = image(over)
    const { container } = open(`/v/${A}`)
    expect(await screen.findByText(text)).toBeTruthy()
    expect(screen.queryByText(/Written by AI/)).toBeNull()
    expect(container.querySelector('.frame img')).toBeTruthy()
  })

  it('says so when the image itself does not load', async () => {
    images[A] = image()
    const { container } = open(`/v/${A}`)
    await screen.findByText('A terminal with three pods.')
    fireEvent.error(container.querySelector('.frame img')!)
    expect(screen.getByText("The image didn't load.")).toBeTruthy()
  })

  it('shows hostile model text as text, here and in the recent list', async () => {
    const hostile = '<img src=x onerror=alert(1)><script>alert(2)</script>'
    images[A] = image({ overview: hostile })
    addRecent(A)
    const { container } = open(`/v/${A}`)
    expect((await screen.findByText(hostile)).children).toHaveLength(0)
    fireEvent.click(screen.getByRole('link', { name: 'New upload' }))
    expect((await screen.findByText(hostile)).children).toHaveLength(0)
    expect(container.querySelector('script, img[onerror]')).toBeNull()
  })
})

describe('copy link', () => {
  it('copies the page link, not the image link', async () => {
    const writeText = vi.fn(async () => {})
    vi.stubGlobal('navigator', { clipboard: { writeText } })
    images[A] = image()
    open(`/v/${A}`)
    fireEvent.click(await screen.findByRole('button', { name: 'Copy link' }))
    expect(await screen.findByRole('button', { name: 'Copied' })).toBeTruthy()
    expect(writeText).toHaveBeenCalledWith(`${location.origin}/v/${A}`)
  })

  it('selects the link when the clipboard is not available', async () => {
    vi.stubGlobal('navigator', {})
    images[A] = image()
    open(`/v/${A}`)
    fireEvent.click(await screen.findByRole('button', { name: 'Copy link' }))
    expect(await screen.findByText(/press Ctrl\+C/)).toBeTruthy()
    expect(document.activeElement).toBe(screen.getByLabelText('Link to this page'))
  })
})

describe('upload and key dialog', () => {
  it('asks for the key on the first upload, then uploads and opens the image page', async () => {
    images[A] = image()
    open('/')
    expect(dialog()).toBeNull()
    paste()
    const box = within(dialog()!)
    expect(uploads).toEqual([])
    fireEvent.change(box.getByLabelText('Key'), { target: { value: ` ${KEY} ` } })
    fireEvent.click(box.getByRole('button', { name: 'Save key' }))
    expect(await screen.findByText('A terminal with three pods.')).toBeTruthy()
    expect(uploads).toEqual([KEY])
    expect(localStorage.getItem(KEY_STORAGE)).toBe(KEY)
    expect(location.pathname).toBe(`/v/${A}`)
    expect(readRecent()).toEqual([A])
    expect(dialog()).toBeNull()
  })

  it('forgets the upload when the dialog is cancelled', async () => {
    open('/')
    paste()
    fireEvent.click(within(dialog()!).getByRole('button', { name: 'Cancel' }))
    expect(dialog()).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Upload key' }))
    fireEvent.change(within(dialog()!).getByLabelText('Key'), { target: { value: KEY } })
    fireEvent.click(within(dialog()!).getByRole('button', { name: 'Save key' }))
    expect(uploads).toEqual([])
    expect(localStorage.getItem(KEY_STORAGE)).toBe(KEY)
  })

  it('reopens the dialog when the key is rejected and retries with the new one', async () => {
    localStorage.setItem(KEY_STORAGE, 'old'.repeat(6))
    images[A] = image()
    const accepted = onUpload
    onUpload = (key) => (key === KEY ? accepted(key) : json({}, 401))
    open('/')
    paste()
    expect(await screen.findByText('That upload key was rejected.')).toBeTruthy()
    fireEvent.change(within(dialog()!).getByLabelText('Key'), { target: { value: KEY } })
    fireEvent.click(within(dialog()!).getByRole('button', { name: 'Save key' }))
    expect(await screen.findByText('A terminal with three pods.')).toBeTruthy()
    expect(uploads).toEqual(['old'.repeat(6), KEY])
  })

  it('shows other upload errors on the page and stays there', async () => {
    localStorage.setItem(KEY_STORAGE, KEY)
    onUpload = () => json({}, 413)
    open('/')
    paste()
    expect((await screen.findByText(/too large/)).getAttribute('role')).toBe('alert')
    expect(location.pathname).toBe('/')
    expect(readRecent()).toEqual([])
  })

  it('uploads a dropped or chosen file, and refuses other types', async () => {
    localStorage.setItem(KEY_STORAGE, KEY)
    images[A] = image()
    open('/')
    const txt = new File(['x'], 'a.txt', { type: 'text/plain' })
    const drop = new Event('drop', { bubbles: true, cancelable: true })
    Object.assign(drop, { dataTransfer: { types: ['Files'], files: [txt] } })
    act(() => void window.dispatchEvent(drop))
    expect(drop.defaultPrevented).toBe(true)
    expect(screen.getByText('Choose a PNG, JPEG, GIF or WebP image.')).toBeTruthy()
    fireEvent.change(screen.getByLabelText('Image file'), { target: { files: [png()] } })
    expect(await screen.findByText('A terminal with three pods.')).toBeTruthy()
    expect(uploads).toEqual([KEY])
  })

  it('ignores a file dropped while the key dialog is open, without leaving the page', async () => {
    open('/')
    paste() // no key yet, so the dialog opens
    await screen.findByRole('dialog')
    const drop = new Event('drop', { bubbles: true, cancelable: true })
    Object.assign(drop, { dataTransfer: { types: ['Files'], files: [png()] } })
    act(() => void window.dispatchEvent(drop))
    expect(drop.defaultPrevented).toBe(true) // otherwise the browser opens the file
    expect(uploads).toEqual([])
    expect(screen.getByRole('dialog')).toBeTruthy()
  })

  it('ignores a second paste during an upload, and stays put if the owner left meanwhile', async () => {
    localStorage.setItem(KEY_STORAGE, KEY)
    images = { [A]: image(), [B]: image({ id: B }) }
    let finish = () => {}
    const fetchNow = fetch
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      if (url === '/upload') await new Promise<void>((resolve) => (finish = resolve))
      return fetchNow(url, init)
    })
    open('/')
    paste()
    paste()
    act(() => {
      history.pushState(null, '', `/v/${B}`)
      window.dispatchEvent(new PopStateEvent('popstate'))
    })
    await act(async () => finish())
    await waitFor(() => expect(readRecent()).toEqual([A]))
    expect(uploads).toEqual([KEY])
    expect(location.pathname).toBe(`/v/${B}`)
  })

  it('has no interactive element inside another', () => {
    const { container } = open('/')
    expect(container.querySelector('button button, a button, button a, a a')).toBeNull()
  })

  it('never asks a visitor of an image page for the key', async () => {
    images[A] = image()
    open(`/v/${A}`)
    await screen.findByText('A terminal with three pods.')
    paste()
    expect(dialog()).toBeNull()
    expect(document.querySelector('input[type=password]')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Upload key' }))
    expect(dialog()).toBeTruthy()
  })
})

describe('recent uploads', () => {
  it('is hidden in a browser that never uploaded', () => {
    open('/')
    expect(screen.queryByText(/Your recent uploads/)).toBeNull()
  })

  it('shows the four newest that still exist and forgets deleted ones', async () => {
    for (const letter of ['G', 'F', 'E', 'D', 'C', 'B']) {
      addRecent(id(letter))
      images[id(letter)] = image({ id: id(letter), overview: `About ${letter}` })
    }
    delete images[B] // newest one was deleted
    open('/')
    await screen.findByText('About F')
    expect(screen.getAllByRole('listitem').map((li) => li.textContent)).toEqual([
      'About C',
      'About D',
      'About E',
      'About F',
    ])
    expect(readRecent()).toEqual(['C', 'D', 'E', 'F', 'G'].map(id))
    fireEvent.click(screen.getByRole('link', { name: 'About C' }))
    expect(location.pathname).toBe(`/v/${id('C')}`)
  })

  it('keeps an entry whose details could not be loaded', async () => {
    addRecent(A)
    images[A] = 'offline'
    open('/')
    expect(await screen.findByText("Couldn't load the details")).toBeTruthy()
    expect(readRecent()).toEqual([A])
  })

  it('is capped, has no duplicates and survives broken storage', () => {
    const letters = [...'ABCDEFGHIJKLMNO']
    letters.forEach((l) => addRecent(id(l)))
    addRecent(id('N'))
    expect(readRecent()).toHaveLength(RECENT_CAP)
    expect(readRecent().slice(0, 3)).toEqual([id('N'), id('O'), id('M')])
    localStorage.setItem(RECENT_STORAGE, JSON.stringify([A, '../../x', 7, A]))
    expect(readRecent()).toEqual([A])
    localStorage.setItem(RECENT_STORAGE, '{not json')
    expect(readRecent()).toEqual([])
  })
})

describe('theme', () => {
  it('follows the system until toggled, then remembers the choice', async () => {
    open('/')
    expect(document.documentElement.dataset.theme).toBeUndefined()
    fireEvent.click(screen.getByRole('button', { name: 'Theme: switch to dark' }))
    expect(document.documentElement.dataset.theme).toBe('dark')
    expect(localStorage.getItem(THEME_STORAGE)).toBe('dark')
    await waitFor(() => expect(screen.getByRole('button', { name: 'Theme: switch to light' })).toBeTruthy())
  })
})

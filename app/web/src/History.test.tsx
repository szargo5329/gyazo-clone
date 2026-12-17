// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App from './App'
import type { HistoryItem } from './api'
import { KEY_STORAGE, addRecent, readRecent } from './storage'

const KEY = 'fake'.repeat(5)
const id = (letter: string) => letter.repeat(22)
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status })

const item = (letter: string, over: object = {}) =>
  ({
    id: id(letter),
    status: 'ready',
    created_at: '2026-12-16T12:00:00+00:00',
    width: 10,
    height: 10,
    thumbnail_url: `http://storage.test/${letter}`,
    overview: `About ${letter}`,
    overview_status: 'ready',
    ...over,
  }) as HistoryItem

type Call = { method: string; url: string; key: string | null }
let calls: Call[]
let onList: (url: string) => Response
let onDelete: () => Response

beforeEach(() => {
  calls = []
  onList = () => json({ items: [item('A'), item('B')], next_cursor: null })
  onDelete = () => new Response(null, { status: 204 })
  localStorage.setItem(KEY_STORAGE, KEY)
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET'
      const key = new Headers(init?.headers).get('X-API-Key')
      calls.push({ method, url, key })
      if (method === 'DELETE' || /^\/api\/images(\?|$)/.test(url)) {
        if (key !== KEY) return json({ detail: 'x' }, 401)
        return method === 'DELETE' ? onDelete() : onList(url)
      }
      return json(item('A')) // the image page's own request, without a key
    }),
  )
  vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }))
  vi.stubGlobal('scrollTo', () => {})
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
  vi.unstubAllGlobals()
  localStorage.clear()
})

function open(path = '/history') {
  history.replaceState(null, '', path)
  return render(<App />)
}

const click = (name: string | RegExp) => fireEvent.click(screen.getByRole('button', { name }))
const captions = () => screen.getAllByRole('listitem').map((li) => li.querySelector('.caption')?.textContent)
const dialog = () => within(screen.getByRole('dialog'))
const deletes = () => calls.filter(({ method }) => method === 'DELETE')

async function confirmDelete(index = 0) {
  fireEvent.click((await screen.findAllByRole('button', { name: /^Delete image from/ }))[index])
  fireEvent.click(dialog().getByRole('button', { name: 'Delete image' }))
}

function saveKey(key: string) {
  fireEvent.change(dialog().getByLabelText('Key'), { target: { value: key } })
  fireEvent.click(dialog().getByRole('button', { name: 'Save key' }))
}

describe('history list', () => {
  it('shows uploads with thumbnail, date, description and link', async () => {
    const { container } = open()
    expect(screen.getAllByText('Loading…').length).toBeGreaterThan(0)
    expect((await screen.findByText('About A')).closest('a')?.getAttribute('href')).toBe(`/v/${id('A')}`)
    expect(captions()).toEqual(['About A', 'About B'])
    expect(container.querySelector('time')?.textContent).toContain('2026')
    expect(container.querySelector('.thumb img')?.getAttribute('src')).toBe('http://storage.test/A')
    expect(calls).toEqual([{ method: 'GET', url: '/api/images', key: KEY }])
    expect(container.querySelector('button button, a button, button a, a a')).toBeNull()
  })

  it('asks for a key without calling the API, then loads', async () => {
    localStorage.clear()
    open()
    expect(screen.getByText('Add your key to see your uploads.')).toBeTruthy()
    expect(calls).toEqual([])
    click('Add key')
    saveKey(KEY)
    expect(await screen.findByText('About A')).toBeTruthy()
  })

  it('says when the key is rejected, and loads with a new one', async () => {
    localStorage.setItem(KEY_STORAGE, 'old'.repeat(6))
    open()
    expect((await screen.findByText('That upload key was rejected.')).getAttribute('role')).toBe('alert')
    click('Change key')
    saveKey(KEY)
    expect(await screen.findByText('About A')).toBeTruthy()
  })

  it('has an empty state', async () => {
    onList = () => json({ items: [], next_cursor: null })
    open()
    expect(await screen.findByRole('heading', { name: 'No uploads yet' })).toBeTruthy()
  })

  it('offers a retry after an error', async () => {
    const works = onList
    onList = () => json({}, 503)
    open()
    expect(await screen.findByRole('heading', { name: "Couldn't load your history" })).toBeTruthy()
    onList = works
    click('Try again')
    expect(await screen.findByText('About A')).toBeTruthy()
  })

  it('loads more, also past an empty page, and keeps the list when that fails', async () => {
    onList = (url) =>
      url.endsWith('cursor=2')
        ? json({ items: [item('C')], next_cursor: null })
        : url.endsWith('cursor=1')
          ? json({ items: [], next_cursor: '2' })
          : json({ items: [item('A')], next_cursor: '1' })
    const works = onList
    open()
    await screen.findByText('About A')
    onList = () => json({}, 503)
    click('Load more')
    expect(await screen.findByText(/Couldn't load more/)).toBeTruthy()
    expect(captions()).toEqual(['About A'])
    onList = works
    click('Load more')
    await waitFor(() => expect(calls).toHaveLength(3))
    fireEvent.click(await screen.findByRole('button', { name: 'Load more' }))
    expect(await screen.findByText('About C')).toBeTruthy()
    expect(captions()).toEqual(['About A', 'About C'])
    expect(screen.queryByRole('button', { name: 'Load more' })).toBeNull()
  })

  it('says to wait when there were too many requests', async () => {
    onList = () => new Response('local_rate_limited', { status: 429 }) // the gateway's answer isn't JSON
    open()
    expect(await screen.findByRole('heading', { name: 'Too many requests' })).toBeTruthy()
    expect(screen.getByRole('alert').textContent).toBe('Wait a minute, then try again.')
    onList = () => json({ items: [item('A')], next_cursor: '1' })
    click('Try again')
    await screen.findByText('About A')
    onList = () => new Response('', { status: 429 })
    click('Load more')
    expect(await screen.findByText('Too many requests. Wait a minute, then try again.')).toBeTruthy()
    expect(screen.queryByText(/Couldn't load/)).toBeNull()
    expect(captions()).toEqual(['About A'])
  })

  it('explains images without a description, and survives a broken thumbnail', async () => {
    const none = { overview: null, overview_status: null }
    onList = () =>
      json({
        items: [item('A', { ...none, status: 'pending' }), item('B', { ...none, status: 'failed' }), item('C', none)],
        next_cursor: null,
      })
    const { container } = open()
    await screen.findByText('Still processing')
    expect(captions()).toEqual(['Still processing', "Couldn't be processed", 'No description'])
    fireEvent.error(container.querySelector('.thumb img')!)
    expect(container.querySelectorAll('.thumb img')).toHaveLength(2)
  })

  it('shows hostile text as text', async () => {
    const hostile = '<img src=x onerror=alert(1)>'
    onList = () => json({ items: [item('A', { overview: hostile })], next_cursor: null })
    const { container } = open()
    expect((await screen.findByText(hostile)).children).toHaveLength(0)
    expect(container.querySelector('img[onerror]')).toBeNull()
  })
})

describe('delete', () => {
  it('asks first, then deletes and forgets the image', async () => {
    addRecent(id('A'))
    open()
    fireEvent.click((await screen.findAllByRole('button', { name: /^Delete image from/ }))[0])
    expect(dialog().getByText(/can't undo this from the app/)).toBeTruthy()
    expect(deletes()).toEqual([])
    fireEvent.click(dialog().getByRole('button', { name: 'Delete image' }))
    await waitFor(() => expect(captions()).toEqual(['About B']))
    expect(deletes()).toEqual([{ method: 'DELETE', url: `/api/images/${id('A')}`, key: KEY }])
    expect(screen.getByText('Image deleted.').getAttribute('role')).toBe('status')
    expect(document.activeElement?.tagName).toBe('MAIN')
    expect(readRecent()).toEqual([])
  })

  it('does nothing when cancelled', async () => {
    open()
    fireEvent.click((await screen.findAllByRole('button', { name: /^Delete image from/ }))[0])
    fireEvent.click(dialog().getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(deletes()).toEqual([])
  })

  it('keeps the image and allows a retry after a failure; "already gone" is done', async () => {
    onDelete = () => json({}, 503)
    open()
    await confirmDelete()
    expect(await screen.findByText(/didn't finish/)).toBeTruthy()
    expect(captions()).toEqual(['About A', 'About B'])
    onDelete = () => json({}, 404)
    fireEvent.click(dialog().getByRole('button', { name: 'Delete image' }))
    await waitFor(() => expect(captions()).toEqual(['About B']))
  })

  it('says to wait when there were too many requests', async () => {
    onDelete = () => new Response('', { status: 429 })
    open()
    await confirmDelete()
    expect(await screen.findByText('Too many requests. Wait a minute, then try again.')).toBeTruthy()
    expect(screen.queryByText(/didn't finish/)).toBeNull()
    expect(captions()).toEqual(['About A', 'About B'])
  })

  it('offers to finish a half-done delete, without a link', async () => {
    const gone = { status: 'deleting', overview: null, overview_status: null, thumbnail_url: null }
    onList = () => json({ items: [item('A', gone)], next_cursor: null })
    const { container } = open()
    click((await screen.findByRole('button', { name: /^Finish deleting/ })).getAttribute('aria-label')!)
    expect(container.querySelector('.history a')).toBeNull()
    fireEvent.click(dialog().getByRole('button', { name: 'Delete image' }))
    expect(await screen.findByText('Image deleted.')).toBeTruthy()
  })

  it('asks for a new key when the key is rejected, and never deletes by itself', async () => {
    open()
    await screen.findByText('About A')
    localStorage.setItem(KEY_STORAGE, 'old'.repeat(6))
    await confirmDelete()
    expect(await screen.findByLabelText('Key')).toBeTruthy()
    saveKey(KEY)
    await screen.findByText('About A')
    expect(deletes()).toHaveLength(1)
  })
})

describe('image page', () => {
  it('shows Delete and History only in a browser with a key', async () => {
    localStorage.clear()
    open(`/v/${id('A')}`)
    await screen.findByText('About A')
    expect(screen.queryByRole('button', { name: 'Delete' })).toBeNull()
    expect(screen.queryByRole('link', { name: 'History' })).toBeNull()
    click('Upload key')
    saveKey(KEY)
    expect(await screen.findByRole('button', { name: 'Delete' })).toBeTruthy()
    expect(screen.getByRole('link', { name: 'History' })).toBeTruthy()
  })

  it('deletes the image and leads to the history', async () => {
    open(`/v/${id('A')}`)
    fireEvent.click(await screen.findByRole('button', { name: 'Delete' }))
    fireEvent.click(dialog().getByRole('button', { name: 'Delete image' }))
    expect(await screen.findByRole('heading', { name: 'Image deleted' })).toBeTruthy()
    fireEvent.click(screen.getByRole('link', { name: 'Go to your history' }))
    expect(location.pathname).toBe('/history')
  })
})

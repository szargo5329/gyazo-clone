// Pure client logic, kept out of components so it's unit-testable.

export const ACCEPTED_TYPES = ['image/png', 'image/jpeg', 'image/gif', 'image/webp'] as const

/** url is the image itself (/i/<id>), page_url the page around it (/v/<id>, D-047). */
export type UploadResult = { id: string; url: string; page_url?: string }

export class UploadError extends Error {
  readonly status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

/** First image file from a paste or drop, or null. The server re-checks magic bytes. */
export function pickImage(files: FileList | File[] | null | undefined): File | null {
  if (!files) return null
  for (const f of Array.from(files)) {
    if ((ACCEPTED_TYPES as readonly string[]).includes(f.type)) return f
  }
  return null
}

const MESSAGES: Record<number, string> = {
  401: 'That upload key was rejected.',
  413: 'That file is too large (max 10 MB).',
  415: 'Only PNG, JPEG, GIF or WebP images are accepted.',
  429: 'Too many uploads. Wait a minute, then try again.', // the gateway's rate limit
}

export async function uploadImage(
  file: File,
  apiKey: string,
  fetchImpl: typeof fetch = fetch,
): Promise<UploadResult> {
  const body = new FormData()
  body.append('file', file) // field name must match the API and the ShareX config
  const res = await fetchImpl('/upload', { method: 'POST', headers: { 'X-API-Key': apiKey }, body })
  if (!res.ok) throw new UploadError(res.status, MESSAGES[res.status] ?? `Upload failed (${res.status}).`)
  return (await res.json()) as UploadResult
}

export type ImageStatus = {
  id: string
  status: 'pending' | 'ready' | 'failed'
  content_type?: string
  size?: number
  width: number | null
  height: number | null
  thumbnail_url: string | null
  // AI overview (M-AI): untrusted plain text; null for images from before M-AI.
  overview?: string | null
  overview_status?: 'pending' | 'ready' | 'failed' | null
}

export async function getStatus(
  id: string,
  fetchImpl: typeof fetch = fetch,
  signal?: AbortSignal,
): Promise<ImageStatus> {
  const res = await fetchImpl(`/api/images/${encodeURIComponent(id)}`, { signal })
  if (!res.ok) throw new UploadError(res.status, `Status check failed (${res.status}).`)
  return (await res.json()) as ImageStatus
}

/** Listing and deleting: the gateway's limit counts requests there, not uploads. */
function ownerError(status: number, action: string): UploadError {
  if (status === 429) return new UploadError(status, 'Too many requests. Wait a minute, then try again.')
  return new UploadError(status, MESSAGES[status] ?? `${action} failed (${status}).`)
}

/** An upload in the owner's history. "deleting": a delete that didn't finish (D-048). */
export type HistoryItem =
  | (ImageStatus & { created_at: string })
  | (Omit<ImageStatus, 'status'> & { created_at: string; status: 'deleting' })

export type HistoryPage = { items: HistoryItem[]; next_cursor: string | null }

/** One page of all uploads, newest first. Needs the owner key, sent as a header only. */
export async function listImages(
  apiKey: string,
  cursor: string | null = null,
  fetchImpl: typeof fetch = fetch,
  signal?: AbortSignal,
): Promise<HistoryPage> {
  const query = cursor ? `?cursor=${encodeURIComponent(cursor)}` : ''
  const res = await fetchImpl(`/api/images${query}`, { headers: { 'X-API-Key': apiKey }, signal })
  if (!res.ok) throw ownerError(res.status, 'Loading')
  return (await res.json()) as HistoryPage
}

/** Delete an image. Already gone (404) counts as done, so a retry is safe. */
export async function deleteImage(id: string, apiKey: string, fetchImpl: typeof fetch = fetch): Promise<void> {
  const res = await fetchImpl(`/api/images/${encodeURIComponent(id)}`, {
    method: 'DELETE',
    headers: { 'X-API-Key': apiKey },
  })
  if (!res.ok && res.status !== 404) throw ownerError(res.status, 'Delete')
}

/** True while the worker (thumbnail) or the AI overview is still working. */
export function stillProcessing(s: ImageStatus): boolean {
  // A job given up after the thumbnail (poison) leaves the overview 'pending': stop then.
  return s.status === 'pending' || (s.status === 'ready' && s.overview_status === 'pending')
}

type WaitOptions = {
  attempts?: number
  intervalMs?: number
  fetchImpl?: typeof fetch
  sleep?: (ms: number) => Promise<void>
  /** Called with every answer, so the page can show the image before the overview is done. */
  onUpdate?: (status: ImageStatus) => void
  /** Aborting rejects with the signal's reason and stops the polling. */
  signal?: AbortSignal
}

/** Poll until the worker and the overview finish or the attempts run out; the link works either way. */
export async function waitForProcessing(
  id: string,
  { attempts = 45, intervalMs = 1000, fetchImpl = fetch, sleep = defaultSleep, onUpdate, signal }: WaitOptions = {},
): Promise<ImageStatus> {
  for (let i = 1; ; i++) {
    const last = await getStatus(id, fetchImpl, signal)
    signal?.throwIfAborted()
    onUpdate?.(last)
    if (i >= attempts || !stillProcessing(last)) return last
    await sleep(intervalMs)
    signal?.throwIfAborted()
  }
}

const defaultSleep = (ms: number) => new Promise<void>((r) => setTimeout(r, ms))

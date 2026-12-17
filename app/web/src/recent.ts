import { UploadError, getStatus, type ImageStatus } from './api'

export const RECENT_SHOWN = 4

/** status is null when the details couldn't be loaded; the link may still work. */
export type RecentItem = { id: string; status: ImageStatus | null }

/** Details for the newest images that still exist, plus the IDs that are gone (404). */
export async function loadRecent(
  ids: string[],
  load: (id: string) => Promise<ImageStatus> = (id) => getStatus(id),
): Promise<{ items: RecentItem[]; gone: string[] }> {
  const items: RecentItem[] = []
  const gone: string[] = []
  const queue = [...ids]
  while (queue.length > 0 && items.length < RECENT_SHOWN) {
    const batch = queue.splice(0, RECENT_SHOWN - items.length)
    const results = await Promise.all(
      batch.map((id) =>
        load(id).then(
          (status) => ({ id, status }),
          (e: unknown) => (e instanceof UploadError && e.status === 404 ? null : { id, status: null }),
        ),
      ),
    )
    results.forEach((item, i) => {
      if (item) items.push(item)
      else gone.push(batch[i])
    })
  }
  return { items, gone }
}

/** One line under a thumbnail: the AI description (untrusted text), or what we know without it. */
export function caption(status: ImageStatus | null | undefined): string {
  if (status === undefined) return 'Loading…'
  if (status === null) return "Couldn't load the details"
  if (status.overview_status === 'ready' && status.overview) return status.overview
  if (status.status === 'failed') return "Couldn't be processed"
  if (status.status === 'pending') return 'Still processing'
  if (status.status === 'ready' && status.overview_status === 'pending') return 'Writing a description…'
  return 'No description'
}

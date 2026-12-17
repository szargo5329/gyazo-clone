// Everything the UI remembers, all of it in this browser only (D-047). Every access is
// guarded: with storage blocked the app still works, it just forgets on reload.

import { isImageId } from './router'

export const KEY_STORAGE = 'gyazo-owner-key'
export const RECENT_STORAGE = 'gyazo-recent'
export const THEME_STORAGE = 'gyazo-theme'
export const RECENT_CAP = 12

function read(name: string): string | null {
  try {
    return localStorage.getItem(name)
  } catch {
    return null
  }
}

function write(name: string, value: string | null): boolean {
  try {
    if (value === null) localStorage.removeItem(name)
    else localStorage.setItem(name, value)
    return true
  } catch {
    return false
  }
}

let keyForThisTab = '' // only used when storage is blocked

export function readKey(): string {
  return read(KEY_STORAGE) ?? keyForThisTab
}

export function saveKey(key: string): void {
  keyForThisTab = write(KEY_STORAGE, key || null) ? '' : key
}

/** IDs of images uploaded from this browser, newest first. Each one is a capability link. */
export function readRecent(): string[] {
  try {
    const ids: unknown = JSON.parse(read(RECENT_STORAGE) ?? '[]')
    if (!Array.isArray(ids)) return []
    return [...new Set(ids.filter(isImageId))].slice(0, RECENT_CAP)
  } catch {
    return []
  }
}

export function addRecent(id: string): void {
  const ids = [id, ...readRecent().filter((other) => other !== id)]
  write(RECENT_STORAGE, JSON.stringify(ids.slice(0, RECENT_CAP)))
}

export function dropRecent(gone: string[]): void {
  if (gone.length === 0) return
  write(RECENT_STORAGE, JSON.stringify(readRecent().filter((id) => !gone.includes(id))))
}

export type Theme = 'light' | 'dark'

/** The theme the visitor picked, or null to follow the system. */
export function readTheme(): Theme | null {
  const theme = read(THEME_STORAGE)
  return theme === 'light' || theme === 'dark' ? theme : null
}

export function saveTheme(theme: Theme): void {
  write(THEME_STORAGE, theme)
}

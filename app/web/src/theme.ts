import { useState, useSyncExternalStore } from 'react'
import { readTheme, saveTheme, type Theme } from './storage'

const systemDark = () => window.matchMedia('(prefers-color-scheme: dark)')

function subscribe(onChange: () => void): () => void {
  const query = systemDark()
  query.addEventListener('change', onChange)
  return () => query.removeEventListener('change', onChange)
}

/** Without data-theme the CSS follows the system, so a first visit never flashes. */
export function applyTheme(theme: Theme | null): void {
  if (theme) document.documentElement.dataset.theme = theme
}

export function useTheme(): [Theme, () => void] {
  const [picked, setPicked] = useState(readTheme)
  const system = useSyncExternalStore(subscribe, () => (systemDark().matches ? 'dark' : 'light'))
  const theme = picked ?? system
  const toggle = () => {
    const next = theme === 'dark' ? 'light' : 'dark'
    saveTheme(next)
    applyTheme(next)
    setPicked(next)
  }
  return [theme, toggle]
}

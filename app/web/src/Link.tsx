import type { AnchorHTMLAttributes, MouseEvent } from 'react'
import { navigate } from './router'

/** A real link (open in new tab, copy address) that switches page without a reload. */
export function Link({ href, ...rest }: AnchorHTMLAttributes<HTMLAnchorElement> & { href: string }) {
  const onClick = (e: MouseEvent) => {
    if (e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return
    e.preventDefault()
    navigate(href)
  }
  return <a href={href} onClick={onClick} {...rest} />
}

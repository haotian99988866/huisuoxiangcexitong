import { useEffect, useRef } from 'react'
import './ContinuousList.css'

export function LoadMore({ hasMore, busy = false, error = '', onLoad, disabled = false, root = null, progress }) {
  const ref = useRef(null)
  const callback = useRef(onLoad)
  callback.current = onLoad
  useEffect(() => {
    if (!hasMore || busy || error || disabled) return
    let scrollRoot = root
    if (!scrollRoot) {
      let parent = ref.current?.parentElement
      while (parent && parent !== document.body && parent !== document.documentElement) {
        if (/(auto|scroll)/.test(window.getComputedStyle(parent).overflowY)) {
          scrollRoot = parent
          break
        }
        parent = parent.parentElement
      }
    }
    let requested = false
    const loadIfNearEnd = () => {
      if (requested || !ref.current?.getClientRects().length) return
      const bounds = ref.current.getBoundingClientRect()
      const viewport = scrollRoot ? scrollRoot.getBoundingClientRect() : { top: 0, bottom: window.innerHeight }
      if (bounds.top <= viewport.bottom + 160 && bounds.bottom >= viewport.top - 160) {
        requested = true
        callback.current()
      }
    }
    const observer = typeof IntersectionObserver === 'undefined' ? null : new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) loadIfNearEnd()
    }, { root: scrollRoot, rootMargin: '160px' })
    observer?.observe(ref.current)
    const scrollTarget = scrollRoot || window
    scrollTarget.addEventListener('scroll', loadIfNearEnd, { passive: true })
    window.addEventListener('resize', loadIfNearEnd)
    loadIfNearEnd()
    const frame = requestAnimationFrame(loadIfNearEnd)
    return () => {
      cancelAnimationFrame(frame)
      observer?.disconnect()
      scrollTarget.removeEventListener('scroll', loadIfNearEnd)
      window.removeEventListener('resize', loadIfNearEnd)
    }
  }, [hasMore, busy, error, disabled, root, progress])
  return <div ref={ref} className="continuous-load" aria-live="polite">
    {error ? <><p role="alert">{error}</p><button type="button" disabled={busy || disabled} onClick={onLoad}>重试加载更多</button></>
      : busy ? <span role="status">正在加载…</span>
        : hasMore ? <span>上滑查看更多</span>
          : <span>已显示全部</span>}
  </div>
}

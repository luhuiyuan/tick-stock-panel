import { useEffect, useRef, useState, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { CircleAlert } from 'lucide-react'

const DEFAULT_WIDTH = 240

/**
 * 感叹号图标 + 悬浮/聚焦浮层。
 * 浮层挂到 body 并用 fixed 定位，避免被卡片或滚动容器裁剪。
 */
export function InfoHint({ content, width = DEFAULT_WIDTH, label = '说明' }: {
  content: ReactNode
  width?: number
  label?: string
}) {
  const anchor = useRef<HTMLSpanElement>(null)
  const [tip, setTip] = useState<{ left: number; top: number; flip: boolean } | null>(null)

  function show() {
    const rect = anchor.current?.getBoundingClientRect()
    if (!rect) return
    const left = Math.min(Math.max(8, rect.left + rect.width / 2 - width / 2), Math.max(8, window.innerWidth - width - 8))
    const flip = rect.bottom + 8 + 140 > window.innerHeight && rect.top > 160
    setTip({ left, top: flip ? rect.top - 8 : rect.bottom + 8, flip })
  }

  useEffect(() => {
    if (!tip) return
    const hide = () => setTip(null)
    const escape = (event: KeyboardEvent) => { if (event.key === 'Escape') hide() }
    window.addEventListener('scroll', hide, true)
    window.addEventListener('resize', hide)
    window.addEventListener('keydown', escape)
    return () => {
      window.removeEventListener('scroll', hide, true)
      window.removeEventListener('resize', hide)
      window.removeEventListener('keydown', escape)
    }
  }, [tip])

  return <>
    <span ref={anchor} role="button" tabIndex={0} aria-label={label}
      className="inline-flex cursor-help items-center text-muted/70 hover:text-accent focus-visible:text-accent focus-visible:outline-none"
      onMouseEnter={show} onMouseLeave={() => setTip(null)} onFocus={show} onBlur={() => setTip(null)}
      onClick={() => (tip ? setTip(null) : show())}>
      <CircleAlert size={11} aria-hidden="true" />
    </span>
    {tip && createPortal(
      <div role="tooltip" style={{ left: tip.left, top: tip.top, width, transform: tip.flip ? 'translateY(-100%)' : undefined }}
        className="pointer-events-none fixed z-[9999] whitespace-normal rounded-btn border border-border bg-elevated px-2.5 py-2 text-left text-[11px] font-normal leading-5 text-foreground shadow-xl">
        {content}
      </div>, document.body)}
  </>
}

import { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { CircleAlert } from 'lucide-react'

const WIDTH = 264

/** 表头字段说明：感叹号图标 + 悬浮/聚焦浮层。浮层挂到 body，避免被表格滚动容器裁剪。 */
export function FieldHint({ text }: { text: string }) {
  const anchor = useRef<HTMLSpanElement>(null)
  const [tip, setTip] = useState<{ left: number; top: number; flip: boolean } | null>(null)

  function show() {
    const rect = anchor.current?.getBoundingClientRect()
    if (!rect) return
    const left = Math.min(Math.max(8, rect.left + rect.width / 2 - WIDTH / 2), Math.max(8, window.innerWidth - WIDTH - 8))
    const flip = rect.bottom + 8 + 120 > window.innerHeight && rect.top > 140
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
    <span ref={anchor} role="button" tabIndex={0} aria-label={`字段说明：${text}`}
      className="ml-0.5 inline-flex cursor-help items-center align-[-2px] text-muted/60 hover:text-accent focus-visible:text-accent focus-visible:outline-none"
      onMouseEnter={show} onMouseLeave={() => setTip(null)} onFocus={show} onBlur={() => setTip(null)}
      onClick={() => (tip ? setTip(null) : show())}>
      <CircleAlert size={11} aria-hidden="true" />
    </span>
    {tip && createPortal(
      <div role="tooltip" style={{ left: tip.left, top: tip.top, width: WIDTH, transform: tip.flip ? 'translateY(-100%)' : undefined }}
        className="pointer-events-none fixed z-[9999] whitespace-normal rounded-btn border border-border bg-elevated px-2.5 py-2 text-left text-xs font-normal leading-5 text-foreground shadow-xl">
        {text}
      </div>, document.body)}
  </>
}

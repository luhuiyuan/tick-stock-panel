import { useMemo, useState } from 'react'

/**
 * 放大 K 线：主图（蜡烛 + 技术指标）+ 成交量副图 + 十字光标。
 * 指标用窗口前置的 lead 根数据预热，所以窗口第一根就能出 MA60，但只画窗口内的部分。
 */
export type ZoomBar = {
  date: string
  open: number
  high: number
  low: number
  close: number
  volume?: number | null
}
export type ZoomSpec = {
  band?: { start: string; end: string }
  vlines: { date: string; color: string }[]
}

const BULL = '#C74040'
const BEAR = '#2D9B65'
const GRID = 'rgba(148,163,184,0.18)'
const AXIS = '#94a3b8'
const W = 1200
const H = 540
const LEFT = 8
const RIGHT = 58
const PRICE_TOP = 10
const PRICE_BOTTOM = 348
const VOL_TOP = 376
const VOL_BOTTOM = 508
const AXIS_Y = 528

const MAS = [
  { period: 5, color: '#f59e0b' },
  { period: 10, color: '#22d3ee' },
  { period: 20, color: '#f472b6' },
  { period: 60, color: '#9ca3af' },
]
const BOLL_COLORS = { upper: '#a78bfa', mid: '#f59e0b', lower: '#38bdf8' }
type Indicator = 'MA' | 'BOLL' | 'none'
const INDICATORS: { key: Indicator; label: string }[] = [
  { key: 'MA', label: 'MA' }, { key: 'BOLL', label: 'BOLL' }, { key: 'none', label: '关闭' },
]

function sma(values: number[], period: number): (number | null)[] {
  const out: (number | null)[] = []
  let sum = 0
  for (let i = 0; i < values.length; i += 1) {
    sum += values[i]
    if (i >= period) sum -= values[i - period]
    out.push(i >= period - 1 ? sum / period : null)
  }
  return out
}

function boll(values: number[], period = 20, k = 2) {
  const mid = sma(values, period)
  const upper: (number | null)[] = []
  const lower: (number | null)[] = []
  for (let i = 0; i < values.length; i += 1) {
    const center = mid[i]
    if (center == null) { upper.push(null); lower.push(null); continue }
    let squares = 0
    for (let j = i - period + 1; j <= i; j += 1) squares += (values[j] - center) ** 2
    const deviation = Math.sqrt(squares / period)
    upper.push(center + k * deviation)
    lower.push(center - k * deviation)
  }
  return { mid, upper, lower }
}

const money = (value: number) => value >= 1 ? value.toFixed(2) : value.toFixed(3)
const volumeText = (value: number | null | undefined) => {
  if (value == null) return '—'
  if (value >= 1e8) return `${(value / 1e8).toFixed(2)} 亿`
  if (value >= 1e4) return `${(value / 1e4).toFixed(1)} 万`
  return value.toFixed(0)
}

export function ZoomChart({ bars, lead, spec }: { bars: ZoomBar[]; lead: number; spec: ZoomSpec }) {
  const [indicator, setIndicator] = useState<Indicator>('MA')
  const [hover, setHover] = useState<number | null>(null)

  const model = useMemo(() => {
    const view = bars.slice(lead)
    const closes = bars.map(bar => bar.close)
    const mas = MAS.map(ma => ({ ...ma, values: sma(closes, ma.period) }))
    const band = indicator === 'BOLL' ? boll(closes) : null
    let hi = -Infinity
    let lo = Infinity
    let maxVolume = 0
    for (const bar of view) {
      if (bar.high > hi) hi = bar.high
      if (bar.low < lo) lo = bar.low
      maxVolume = Math.max(maxVolume, bar.volume ?? 0)
    }
    if (band) {
      for (let i = lead; i < bars.length; i += 1) {
        const up = band.upper[i]
        const down = band.lower[i]
        if (up != null && up > hi) hi = up
        if (down != null && down < lo) lo = down
      }
    }
    return { view, mas, band, hi, lo, maxVolume }
  }, [bars, lead, indicator])

  const { view, mas, band } = model
  if (view.length === 0) {
    return <div className="grid h-[320px] place-items-center text-xs text-muted">这段没有可画的 K 线</div>
  }

  const plotW = W - LEFT - RIGHT
  const barW = plotW / view.length
  const range = model.hi - model.lo || 1
  const y = (value: number) => PRICE_TOP + (1 - (value - model.lo) / range) * (PRICE_BOTTOM - PRICE_TOP)
  const vy = (value: number) => model.maxVolume > 0
    ? VOL_BOTTOM - (value / model.maxVolume) * (VOL_BOTTOM - VOL_TOP)
    : VOL_BOTTOM
  const cx = (index: number) => LEFT + index * barW + barW / 2

  // 指标线：null 处断开，避免把缺口连成直线。
  const path = (values: (number | null)[]) => {
    let d = ''
    let pen = false
    for (let i = lead; i < bars.length; i += 1) {
      const value = values[i]
      if (value == null) { pen = false; continue }
      d += `${pen ? 'L' : 'M'}${cx(i - lead).toFixed(1)},${y(value).toFixed(1)}`
      pen = true
    }
    return d
  }

  const priceTicks = [0, 1, 2, 3].map(step => model.lo + (range * step) / 3)
  const dateTicks = [0, Math.floor((view.length - 1) / 2), view.length - 1]
  const startIdx = spec.band ? view.findIndex(bar => bar.date >= spec.band!.start) : -1
  const endIdx = spec.band
    ? view.reduce((found, bar, index) => bar.date <= spec.band!.end ? index : found, -1)
    : -1
  // 换股票后旧的 hover 下标可能越界，统一夹回最后一根。
  const active = hover != null && hover < view.length ? hover : view.length - 1

  return <div className="space-y-1.5">
    <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-muted">
      <span>技术指标</span>
      <div className="flex overflow-hidden rounded-btn border border-border">
        {INDICATORS.map(item => <button type="button" key={item.key}
          aria-pressed={indicator === item.key}
          onClick={() => { setIndicator(item.key); setHover(null) }}
          className={`px-2 py-0.5 transition-colors ${indicator === item.key
            ? 'bg-accent/15 font-medium text-accent'
            : 'text-muted hover:bg-elevated'}`}>{item.label}</button>)}
      </div>
      <span className="ml-auto">副图为成交量 · 红线触发 · 蓝线入场 · 紫线出场 · 红底为持有期</span>
    </div>

    <div className="relative">
      <svg viewBox={`0 0 ${W} ${H}`} className="block h-auto w-full select-none"
        onMouseLeave={() => setHover(null)}
        onMouseMove={event => {
          const box = event.currentTarget.getBoundingClientRect()
          const x = ((event.clientX - box.left) / box.width) * W
          const index = Math.round((x - LEFT - barW / 2) / barW)
          setHover(index >= 0 && index < view.length ? index : null)
        }}>
        {/* 价格网格与刻度 */}
        {priceTicks.map((value, i) => <g key={`p${i}`}>
          <line x1={LEFT} x2={W - RIGHT} y1={y(value)} y2={y(value)} stroke={GRID} strokeWidth={1} />
          <text x={W - RIGHT + 6} y={y(value) + 3.5} fill={AXIS} fontSize={11} className="tabular-nums">{money(value)}</text>
        </g>)}
        {/* 成交量网格与刻度 */}
        <line x1={LEFT} x2={W - RIGHT} y1={VOL_BOTTOM} y2={VOL_BOTTOM} stroke={GRID} strokeWidth={1} />
        <line x1={LEFT} x2={W - RIGHT} y1={VOL_TOP} y2={VOL_TOP} stroke={GRID} strokeWidth={1} />
        <text x={W - RIGHT + 6} y={VOL_TOP + 3.5} fill={AXIS} fontSize={10} className="tabular-nums">{volumeText(model.maxVolume)}</text>
        <text x={W - RIGHT + 6} y={VOL_BOTTOM + 3.5} fill={AXIS} fontSize={10}>0</text>
        <text x={LEFT} y={VOL_TOP - 7} fill={AXIS} fontSize={11}>成交量</text>

        {/* 持有期底色 */}
        {startIdx >= 0 && endIdx >= startIdx && <rect x={cx(startIdx) - barW / 2} y={PRICE_TOP}
          width={(endIdx - startIdx + 1) * barW} height={VOL_BOTTOM - PRICE_TOP} fill="rgba(199,64,64,0.12)" />}

        {/* 成交量柱 */}
        {view.map((bar, index) => {
          const value = bar.volume ?? 0
          return <rect key={`vol-${bar.date}`} x={cx(index) - (barW * 0.62) / 2} y={vy(value)}
            width={Math.max(barW * 0.62, 1)} height={Math.max(VOL_BOTTOM - vy(value), 0.5)}
            fill={bar.close >= bar.open ? BULL : BEAR} opacity={0.7} />
        })}

        {/* 蜡烛 */}
        {view.map((bar, index) => {
          const color = bar.close >= bar.open ? BULL : BEAR
          const top = y(Math.max(bar.open, bar.close))
          const bottom = y(Math.min(bar.open, bar.close))
          return <g key={bar.date}>
            <line x1={cx(index)} x2={cx(index)} y1={y(bar.high)} y2={y(bar.low)} stroke={color} strokeWidth={1.2} />
            <rect x={cx(index) - (barW * 0.62) / 2} y={top} width={Math.max(barW * 0.62, 1.2)}
              height={Math.max(bottom - top, 1.2)} fill={color} />
          </g>
        })}

        {/* 指标线 */}
        {indicator === 'MA' && mas.map(ma => <path key={ma.period} d={path(ma.values)} fill="none"
          stroke={ma.color} strokeWidth={1.3} strokeLinejoin="round" />)}
        {indicator === 'BOLL' && band && <>
          <path d={path(band.upper)} fill="none" stroke={BOLL_COLORS.upper} strokeWidth={1.2} />
          <path d={path(band.mid)} fill="none" stroke={BOLL_COLORS.mid} strokeWidth={1.2} />
          <path d={path(band.lower)} fill="none" stroke={BOLL_COLORS.lower} strokeWidth={1.2} />
        </>}

        {/* 触发 / 入场 / 出场 */}
        {spec.vlines.map((line, i) => {
          const index = view.findIndex(bar => bar.date >= line.date)
          if (index < 0) return null
          return <line key={`${line.date}-${i}`} x1={cx(index)} x2={cx(index)} y1={PRICE_TOP} y2={VOL_BOTTOM}
            stroke={line.color} strokeWidth={1.4} strokeDasharray="4 3" opacity={0.95} />
        })}

        {/* 十字光标 */}
        {hover != null && <g pointerEvents="none">
          <line x1={cx(hover)} x2={cx(hover)} y1={PRICE_TOP} y2={VOL_BOTTOM} stroke={AXIS} strokeWidth={1} strokeDasharray="3 3" />
          <line x1={LEFT} x2={W - RIGHT} y1={y(view[hover].close)} y2={y(view[hover].close)} stroke={AXIS} strokeWidth={1} strokeDasharray="3 3" />
          <circle cx={cx(hover)} cy={y(view[hover].close)} r={2.6} fill="none" stroke={AXIS} strokeWidth={1.2} />
        </g>}

        {/* 日期刻度 */}
        {dateTicks.map(index => <text key={`d${index}`} x={cx(index)} y={AXIS_Y} fill={AXIS} fontSize={10.5}
          textAnchor={index === 0 ? 'start' : index === view.length - 1 ? 'end' : 'middle'} className="tabular-nums">
          {view[index].date}
        </text>)}
      </svg>

      {/* 左上角读数：悬停优先，否则显示最后一根 */}
      <div className="pointer-events-none absolute left-2 top-2 rounded-btn border border-border bg-surface/95 px-2 py-1 text-[11px] leading-4 shadow-sm">
        <div className="flex flex-wrap items-center gap-x-2.5 gap-y-0.5 tabular-nums">
          <span className="font-mono">{view[active].date}</span>
          <span>开 {money(view[active].open)}</span>
          <span>高 {money(view[active].high)}</span>
          <span>低 {money(view[active].low)}</span>
          <span className={view[active].close >= view[active].open ? 'text-bull' : 'text-bear'}>收 {money(view[active].close)}</span>
          <span className="text-muted">量 {volumeText(view[active].volume)}</span>
        </div>
        {indicator === 'MA' && <div className="flex flex-wrap items-center gap-x-2.5 gap-y-0.5 tabular-nums">
          {mas.map(ma => {
            const value = ma.values[active + lead]
            return <span key={ma.period} style={{ color: ma.color }}>MA{ma.period} {value == null ? '—' : money(value)}</span>
          })}
        </div>}
        {indicator === 'BOLL' && band && <div className="flex flex-wrap items-center gap-x-2.5 gap-y-0.5 tabular-nums">
          {([['上轨', band.upper, BOLL_COLORS.upper], ['中轨', band.mid, BOLL_COLORS.mid], ['下轨', band.lower, BOLL_COLORS.lower]] as const)
            .map(([label, values, color]) => {
              const value = values[active + lead]
              return <span key={label} style={{ color }}>{label} {value == null ? '—' : money(value)}</span>
            })}
        </div>}
      </div>
    </div>
  </div>
}

/** 迷你蜡烛图（自选/策略列表共享）。
 *
 * React.memo: rows 引用由上游收敛 (Watchlist 的 klineData 出口 reuseUnchangedSeries,
 * 见 lib/series-identity) — 实时行情 tick 中数据未变的行跳过整棵 SVG 重渲染。
 * 调用方传 rows 时必须用共享空数组常量 (EMPTY_ROWS), 不要 `?? []` 新建引用。
 *
 * markers: 可选触发点标记 (如信号命中日)。不传时行为与旧版完全一致。
 * 每个标记按 date 匹配蜡烛, 画在该蜡烛下影线下方 (▲ 尖朝上指向蜡烛); markerColor 自定义颜色。
 * tooltip: 可选, 悬浮蜡烛显示日期/收盘/涨跌幅 (放大图场景用; 列表迷你图默认关闭, 避免逐柱命中区开销)。 */
import { memo } from 'react'
import type { KlineRow } from '@/lib/api'
import { dailyCandleEvent, eventBodyColor, EVENT_LABELS } from '@/lib/daily-candle-events'
import type { Theme } from '@/lib/theme'

export interface MiniChartMarker {
  date: string
  label?: string
  color?: string
}

const MARKER_DEFAULT = '#E3A008'

type MiniCandlestickProps = {
  rows: KlineRow[]
  width?: number
  height?: number
  volume?: boolean
  markers?: MiniChartMarker[]
  markerColor?: string
  tooltip?: boolean
  eventTheme?: Theme
}

export const MiniCandlestick = memo(function MiniCandlestick({
  rows,
  width = 100,
  height = 80,
  volume = false,
  markers,
  markerColor = MARKER_DEFAULT,
  tooltip = false,
  eventTheme,
}: MiniCandlestickProps) {
  // 空数据：返回等尺寸占位（不画内容），保证 kline 加载前后单元格尺寸一致、不闪烁
  if (!rows || rows.length === 0) {
    return <svg width={width} height={height} viewBox={`0 0 ${width} ${height}`} className="block" aria-label="加载中" />
  }

  const BULL = '#C74040'
  const BEAR = '#2D9B65'
  const NEUTRAL = '#A1A1AA'
  const LINE_PREV_CLOSE = '#7A7A85'

  const W = width
  const H = height
  const padY = 2
  const n = rows.length
  const barW = W / n
  const bodyW = Math.max(barW * 0.55, 2)

  let hi = -Infinity, lo = Infinity
  for (const r of rows) {
    if (r.high > hi) hi = r.high
    if (r.low < lo) lo = r.low
  }
  const range = hi - lo || 1

  // 底部量带 (与 MiniIntraday 分时副图同构): 价格区止于 ~64%, 下方独立量带。
  //
  // 阈值与 MiniIntraday 对齐: 那边只要有量就画 (H=32 也有 3.5px 带)。这里曾用
  // 「带宽 ≥12px」守卫, 导致同样开着量带、同样 40px 高度时, 日K不画而分时不画不出
  // 差异 —— 用户看到的是"开关打开但日k没量柱"。改为最小可读下限 3px (低于此柱高
  // 不足 1px, 画了反而是噪点), 与分时的行为一致。
  const volTopCandidate = Math.round(H * 0.64) + 2
  const volBandH = (H - padY) - volTopCandidate
  const volActive = volume && rows.some(r => (r.volume ?? 0) > 0) && volBandH >= 3
  const priceBottom = volActive ? Math.round(H * 0.64) : H - padY
  const bottomY = H - padY

  const yScale = (v: number) => padY + (1 - (v - lo) / range) * (priceBottom - padY)

  const rects: React.ReactNode[] = []
  const wicks: React.ReactNode[] = []
  const volRects: React.ReactNode[] = []
  const hitRects: React.ReactNode[] = []

  let vmax = 0
  if (volActive) {
    for (const r of rows) {
      if ((r.volume ?? 0) > vmax) vmax = r.volume ?? 0
    }
    vmax = vmax || 1
  }

  for (let i = 0; i < n; i++) {
    const r = rows[i]
    const x = i * barW + barW / 2

    // 涨跌判断: open !== close 用实体方向, 一字板用前日收盘计算涨跌
    let color: string
    if (r.close > r.open) {
      color = BULL
    } else if (r.close < r.open) {
      color = BEAR
    } else {
      // 一字板: open === close, 用前一日收盘价判断涨跌方向
      const prevClose = i > 0 ? rows[i - 1].close : null
      if (prevClose && prevClose > 0 && r.close !== prevClose) {
        color = r.close > prevClose ? BULL : BEAR
      } else {
        color = NEUTRAL
      }
    }

    wicks.push(
      <line
        key={`w${i}`}
        x1={x} y1={yScale(r.high)} x2={x} y2={yScale(r.low)}
        stroke={color} strokeWidth={1}
      />
    )

    const top = yScale(Math.max(r.open, r.close))
    const bot = yScale(Math.min(r.open, r.close))
    const bodyH = Math.max(bot - top, 1)
    const event = eventTheme && dailyCandleEvent(r)

    rects.push(
      <rect
        key={`c${i}`}
        x={x - bodyW / 2} y={top}
        width={bodyW} height={bodyH}
        fill={event && eventTheme ? eventBodyColor(event, r, eventTheme) : color}
      >
        {event && <title>{r.date} {EVENT_LABELS[event]}</title>}
      </rect>
    )

    // 量柱与实体等宽，始终按普通涨跌方向着色（含一字板前收规则）。
    if (volActive && (r.volume ?? 0) > 0) {
      const vh = ((r.volume ?? 0) / vmax) * volBandH
      volRects.push(
        <rect
          key={`v${i}`}
          x={x - bodyW / 2} y={bottomY - vh}
          width={bodyW} height={vh}
          fill={color} opacity={0.4}
        />
      )
    }

    // 逐柱悬浮提示 (放大图场景): 透明命中区盖整列, 显示日期/收盘/涨跌幅
    if (tooltip) {
      const prevClose = i > 0 ? rows[i - 1].close : null
      const pct = prevClose ? ((r.close - prevClose) / prevClose) * 100 : null
      const tip = `${r.date} · 收 ${r.close}${pct != null ? ` (${pct >= 0 ? '+' : ''}${pct.toFixed(2)}%)` : ''}`
      hitRects.push(
        <rect key={`h${i}`} x={i * barW} y={0} width={barW} height={height} fill="transparent">
          <title>{tip}</title>
        </rect>,
      )
    }
  }

  // 触发点标记: 按 date 映射到蜡烛下标; 未落在窗口内的忽略
  const markerEls: React.ReactNode[] = []
  if (markers && markers.length > 0) {
    const byDate = new Map<string, string[]>()
    for (const m of markers) {
      const list = byDate.get(m.date) ?? []
      list.push(m.label ?? '')
      byDate.set(m.date, list)
    }
    rows.forEach((r, i) => {
      const labels = byDate.get(r.date)
      if (!labels) return
      const x = i * barW + barW / 2
      const tip = `${r.date}${labels.filter(Boolean).length ? ' · ' + labels.filter(Boolean).join(' / ') : ''}`
      // 画在该蜡烛下影线下方, ▲ 尖朝上指向蜡烛; 钳到价格区内, 避免压到量带
      const my = Math.min(yScale(r.low) + 5, priceBottom - 7)
      markerEls.push(
        <g key={`m${i}`}>
          {/* 命中区放大方便点选/悬浮 */}
          <rect x={x - barW / 2} y={0} width={barW} height={height} fill="transparent">
            <title>{tip}</title>
          </rect>
          <polygon
            points={`${x},${my} ${x - 4},${my + 6} ${x + 4},${my + 6}`}
            fill={markerColor}
          >
            <title>{tip}</title>
          </polygon>
        </g>,
      )
    })
  }

  return (
    <svg width={W} height={H} viewBox={`0 0 ${W} ${H}`} className="block">
      {wicks}
      {rects}
      {volRects}
      {hitRects}
      {markerEls}
      {volActive && (
        <line
          x1={0} y1={volTopCandidate - 1} x2={W} y2={volTopCandidate - 1}
          stroke={LINE_PREV_CLOSE} strokeWidth={0.5} opacity={0.25}
        />
      )}
    </svg>
  )
})

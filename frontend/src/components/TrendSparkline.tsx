/**
 * 近 30 分钟趋势曲线 (纯 SVG, 无图表库依赖): CPU 折线 / 内存堆叠面积。
 * 带百分比纵轴刻度、时间横轴刻度与淡网格; 曲线用单调三次插值平滑 (不过冲),
 * 采样点按像素密度聚合成等宽桶, 避免 5 秒级抖动把曲线画成毛刺。
 * X 轴锚定服务端 collected_at 对齐到窗口右端, Y 轴固定 0~100%, 支持悬停读数。
 */
import { useId, useMemo, useRef, useState } from 'react'

export interface TrendLayer {
  key: string
  label: string
  color: string
  /** 与 timestamps 对齐的百分比 (0~100); 多层按传入顺序自下而上堆叠 */
  values: number[]
  /** 是否作为主系列描边 (默认 true); 堆叠的附加上层只填充不描边 */
  stroke?: boolean
}

interface TrendSparklineProps {
  timestamps: number[]
  layers: TrendLayer[]
  windowSeconds: number
  /** 服务端当前时间 (秒), 避免客户端时钟偏差导致曲线错位 */
  now: number
  height?: number
  thresholds?: number[]
  showLegend?: boolean
  ariaLabel: string
  emptyText?: string
}

const VIEW_WIDTH = 300
const PAD_Y = 7
const Y_LABEL_WIDTH = 32
/** 横向网格 (0/25/50/75/100), 纵轴只标 0/50/100 保持清爽 */
const Y_GRID = [0, 25, 50, 75, 100]
const Y_LABELS = [0, 50, 100]
/** 单条曲线最多绘制的点数; 超出按时间等宽聚合 (均值) */
const MAX_SAMPLES = 96

interface ChartLayer {
  key: string
  label: string
  color: string
  stroke: boolean
  upper: number[]
  areaPath: string
  linePath: string
}

interface Point {
  x: number
  y: number
}

function clampPct(value: number): number {
  if (!Number.isFinite(value)) return 0
  return Math.min(100, Math.max(0, value))
}

function pctText(value: number): string {
  return `${value.toFixed(value >= 10 ? 0 : 1)}%`
}

/** 单调三次 Hermite 插值 (Fritsch–Carlson 限幅): 曲线平滑但不会冲过原始数据点。 */
function smoothPath(points: Point[]): string {
  const n = points.length
  if (n === 0) return ''
  if (n === 1) return `M ${points[0].x.toFixed(2)} ${points[0].y.toFixed(2)}`
  const h: number[] = []
  const secant: number[] = []
  for (let i = 0; i < n - 1; i += 1) {
    const dx = points[i + 1].x - points[i].x
    h.push(dx)
    secant.push(dx === 0 ? 0 : (points[i + 1].y - points[i].y) / dx)
  }
  const tangent: number[] = new Array<number>(n).fill(0)
  tangent[0] = secant[0]
  tangent[n - 1] = secant[n - 2]
  for (let i = 1; i < n - 1; i += 1) {
    const a = secant[i - 1]
    const b = secant[i]
    if (a * b <= 0) {
      tangent[i] = 0
    } else {
      const w1 = 2 * h[i] + h[i - 1]
      const w2 = h[i] + 2 * h[i - 1]
      tangent[i] = (w1 + w2) / (w1 / a + w2 / b)
    }
  }
  for (let i = 0; i < n - 1; i += 1) {
    if (secant[i] === 0) {
      tangent[i] = 0
      tangent[i + 1] = 0
    } else {
      const alpha = tangent[i] / secant[i]
      const beta = tangent[i + 1] / secant[i]
      const sum = alpha * alpha + beta * beta
      if (sum > 9) {
        const scale = 3 / Math.sqrt(sum)
        tangent[i] = scale * alpha * secant[i]
        tangent[i + 1] = scale * beta * secant[i]
      }
    }
  }
  let out = `M ${points[0].x.toFixed(2)} ${points[0].y.toFixed(2)}`
  for (let i = 0; i < n - 1; i += 1) {
    const step = h[i]
    const p0 = points[i]
    const p1 = points[i + 1]
    const c1x = p0.x + step / 3
    const c1y = p0.y + (tangent[i] * step) / 3
    const c2x = p1.x - step / 3
    const c2y = p1.y - (tangent[i + 1] * step) / 3
    out += ` C ${c1x.toFixed(2)} ${c1y.toFixed(2)}, ${c2x.toFixed(2)} ${c2y.toFixed(2)}, ${p1.x.toFixed(2)} ${p1.y.toFixed(2)}`
  }
  return out
}

function smoothAreaPath(
  upper: number[],
  lower: number[],
  xs: number[],
  toY: (value: number) => number,
): string {
  if (!xs.length) return ''
  const top: Point[] = xs.map((x, i) => ({ x, y: toY(upper[i]) }))
  const bottom: Point[] = xs.map((x, i) => ({ x, y: toY(lower[i]) })).reverse()
  const topPath = smoothPath(top)
  const bottomBody = smoothPath(bottom).replace(/^M\s*[-\d.]+\s+[-\d.]+/, '')
  return `${topPath} L ${bottom[0].x.toFixed(2)} ${bottom[0].y.toFixed(2)}${bottomBody} Z`
}

function niceMinuteStep(target: number): number {
  const candidates = [1, 2, 5, 10, 15, 30, 60]
  for (const step of candidates) {
    if (target <= step) return step
  }
  return 60
}

interface Sample {
  time: number
  values: number[]
}

/** 把落在窗口内的原始采样按等宽时间桶聚合 (取均值), 点数超限时仅用于绘图。 */
function collectSamples(
  timestamps: number[],
  layers: TrendLayer[],
  start: number,
  span: number,
  now: number,
): Sample[] {
  const raw: { time: number; values: number[] }[] = []
  for (let i = 0; i < timestamps.length; i += 1) {
    const t = timestamps[i]
    if (!Number.isFinite(t) || t < start || t > now) continue
    raw.push({
      time: t,
      values: layers.map(layer => {
        const value = Number(layer.values[i])
        return Number.isFinite(value) ? clampPct(value) : 0
      }),
    })
  }
  if (raw.length <= MAX_SAMPLES) return raw
  const buckets = MAX_SAMPLES
  const sums = layers.map(() => new Array<number>(buckets).fill(0))
  const counts = new Array<number>(buckets).fill(0)
  const lastTime = new Array<number>(buckets).fill(0)
  for (const sample of raw) {
    const ratio = Math.min(1 - Number.EPSILON, Math.max(0, (sample.time - start) / span))
    const bucket = Math.floor(ratio * buckets)
    counts[bucket] += 1
    lastTime[bucket] = sample.time
    for (let li = 0; li < layers.length; li += 1) sums[li][bucket] += sample.values[li]
  }
  const out: Sample[] = []
  for (let b = 0; b < buckets; b += 1) {
    if (!counts[b]) continue
    out.push({
      time: lastTime[b],
      values: sums.map(layerSums => layerSums[b] / counts[b]),
    })
  }
  return out
}

export function TrendSparkline({
  timestamps,
  layers,
  windowSeconds,
  now,
  height = 72,
  thresholds = [],
  showLegend = false,
  ariaLabel,
  emptyText = '正在采集近 30 分钟数据…',
}: TrendSparklineProps) {
  const gradientBase = useId().replace(/:/g, '')
  const wrapRef = useRef<HTMLDivElement>(null)
  const [hover, setHover] = useState<number | null>(null)
  const plotHeight = Math.max(1, height - PAD_Y * 2)

  const xTicks = useMemo(() => {
    const minutes = Math.max(1, Math.round(windowSeconds / 60))
    const step = niceMinuteStep(minutes / 3)
    const ticks: { ratio: number; label: string }[] = []
    for (let offset = Math.floor(minutes / step) * step; offset > 0; offset -= step) {
      ticks.push({ ratio: (minutes - offset) / minutes, label: `-${offset}分` })
    }
    ticks.push({ ratio: 1, label: '现在' })
    return ticks
  }, [windowSeconds])

  const chart = useMemo(() => {
    const span = Math.max(1, windowSeconds)
    const start = now - span
    const toY = (value: number) => PAD_Y + (1 - clampPct(value) / 100) * plotHeight
    const yPercent = (value: number) => ((PAD_Y + (1 - clampPct(value) / 100) * plotHeight) / height) * 100
    const samples = collectSamples(timestamps, layers, start, span, now)
    if (samples.length < 2) {
      return { xs: [] as number[], times: [] as number[], layers: [] as ChartLayer[], start, yPercent, last: null }
    }
    const xs = samples.map(sample => ((sample.time - start) / span) * VIEW_WIDTH)
    const times = samples.map(sample => sample.time)
    const lower = new Array<number>(samples.length).fill(0)
    const built: ChartLayer[] = []
    for (let li = 0; li < layers.length; li += 1) {
      const layer = layers[li]
      const upper = samples.map((sample, pos) => Math.min(100, lower[pos] + sample.values[li]))
      built.push({
        key: layer.key,
        label: layer.label,
        color: layer.color,
        stroke: layer.stroke ?? true,
        upper,
        areaPath: smoothAreaPath(upper, lower, xs, toY),
        linePath: smoothPath(xs.map((x, i) => ({ x, y: toY(upper[i]) }))),
      })
      for (let pos = 0; pos < upper.length; pos += 1) lower[pos] = upper[pos]
    }
    const lastPos = samples.length - 1
    const lastLayer = built.find(layer => layer.stroke) ?? built[built.length - 1]
    return {
      xs,
      times,
      layers: built,
      start,
      yPercent,
      last: {
        ratio: xs[lastPos] / VIEW_WIDTH,
        yPercent: yPercent(lastLayer.upper[lastPos]),
        color: lastLayer.color,
      },
    }
  }, [timestamps, layers, windowSeconds, now, height, plotHeight])

  if (chart.xs.length < 2 || !chart.last) {
    return (
      <div className="mt-2.5" aria-label={ariaLabel}>
        <div
          className="flex items-center justify-center rounded-btn border border-dashed border-border bg-elevated/30 text-center text-[10px] text-muted"
          style={{ height }}
        >
          {emptyText}
        </div>
      </div>
    )
  }

  const handleMove = (event: React.PointerEvent<HTMLDivElement>) => {
    const el = wrapRef.current
    if (!el || chart.times.length < 2) return
    const rect = el.getBoundingClientRect()
    if (rect.width <= 0) return
    const ratio = Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width))
    const target = chart.start + ratio * windowSeconds
    let nearest = 0
    let best = Number.POSITIVE_INFINITY
    for (let i = 0; i < chart.times.length; i += 1) {
      const diff = Math.abs(chart.times[i] - target)
      if (diff < best) {
        best = diff
        nearest = i
      }
    }
    setHover(nearest)
  }

  const hoverX = hover != null ? chart.xs[hover] : null
  const hoverTime = hover != null ? chart.times[hover] : null
  const hoverRatio = hoverX != null ? hoverX / VIEW_WIDTH : 0
  const hoverRows =
    hover == null
      ? []
      : chart.layers.map((layer, index) => {
          const lowerValue = index === 0 ? 0 : chart.layers[index - 1].upper[hover]
          return {
            key: layer.key,
            label: layer.label,
            color: layer.color,
            value: Math.max(0, layer.upper[hover] - lowerValue),
          }
        })
  const tooltipTransform =
    hoverRatio > 0.72 ? 'translateX(-92%)' : hoverRatio < 0.28 ? 'translateX(-8%)' : 'translateX(-50%)'

  return (
    <div className="mt-2.5" aria-label={ariaLabel} role="img">
      <div className="flex" style={{ height }}>
        <div className="relative shrink-0" style={{ width: Y_LABEL_WIDTH, height }} aria-hidden="true">
          {Y_LABELS.map(tick => (
            <span
              key={tick}
              className="absolute right-1.5 -translate-y-1/2 font-mono text-[10px] leading-none text-muted"
              style={{ top: `${chart.yPercent(tick)}%` }}
            >
              {tick}%
            </span>
          ))}
        </div>

        <div
          ref={wrapRef}
          className="relative min-w-0 flex-1 cursor-crosshair touch-none select-none"
          style={{ height }}
          onPointerMove={handleMove}
          onPointerDown={handleMove}
          onPointerLeave={() => setHover(null)}
          onPointerCancel={() => setHover(null)}
        >
          <svg
            viewBox={`0 0 ${VIEW_WIDTH} ${height}`}
            preserveAspectRatio="none"
            className="absolute inset-0 h-full w-full overflow-visible"
            aria-hidden="true"
          >
            <defs>
              {chart.layers.map(layer => (
                <linearGradient key={layer.key} id={`${gradientBase}-${layer.key}`} x1="0" y1="0" x2="0" y2="1">
                  <stop offset="0%" stopColor={layer.color} stopOpacity={0.28} />
                  <stop offset="62%" stopColor={layer.color} stopOpacity={0.1} />
                  <stop offset="100%" stopColor={layer.color} stopOpacity={0.02} />
                </linearGradient>
              ))}
            </defs>

            {/* 横向网格 + 底轴线 */}
            {Y_GRID.map(tick => {
              const y = PAD_Y + (1 - tick / 100) * plotHeight
              return (
                <line
                  key={`grid-y-${tick}`}
                  x1={0}
                  x2={VIEW_WIDTH}
                  y1={y}
                  y2={y}
                  stroke={`hsl(var(--border) / ${tick === 0 ? 0.85 : tick === 100 ? 0.45 : 0.38})`}
                  strokeWidth={1}
                  vectorEffect="non-scaling-stroke"
                />
              )
            })}

            {/* 阈值警戒线 */}
            {thresholds.map(threshold => {
              if (threshold > 100 || threshold < 0) return null
              const y = PAD_Y + (1 - threshold / 100) * plotHeight
              return (
                <line
                  key={`threshold-${threshold}`}
                  x1={0}
                  x2={VIEW_WIDTH}
                  y1={y}
                  y2={y}
                  stroke={threshold >= 85 ? 'hsl(var(--danger))' : 'hsl(var(--warning))'}
                  strokeOpacity={0.38}
                  strokeWidth={1}
                  strokeDasharray="4 4"
                  vectorEffect="non-scaling-stroke"
                />
              )
            })}

            {chart.layers.map(layer => (
              <g key={layer.key}>
                <path
                  d={layer.areaPath}
                  fill={layer.stroke ? `url(#${gradientBase}-${layer.key})` : layer.color}
                  fillOpacity={layer.stroke ? 1 : 0.15}
                />
                <path
                  d={layer.linePath}
                  fill="none"
                  stroke={layer.color}
                  strokeWidth={layer.stroke ? 1.8 : 1}
                  strokeOpacity={layer.stroke ? 1 : 0.5}
                  strokeLinejoin="round"
                  strokeLinecap="round"
                  vectorEffect="non-scaling-stroke"
                />
              </g>
            ))}
          </svg>

          {/* 末端当前值标记 */}
          <span
            className="pointer-events-none absolute h-2 w-2 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-surface shadow-sm"
            style={{
              left: `${chart.last.ratio * 100}%`,
              top: `${chart.last.yPercent}%`,
              backgroundColor: chart.last.color,
            }}
            aria-hidden="true"
          />

          {hover != null && hoverX != null && hoverTime != null && (
            <>
              <div
                className="pointer-events-none absolute bottom-0 top-0 w-px bg-muted/60"
                style={{ left: `${hoverRatio * 100}%` }}
                aria-hidden="true"
              />
              {chart.layers
                .filter(layer => layer.stroke)
                .map(layer => (
                  <div
                    key={layer.key}
                    className="pointer-events-none absolute h-2 w-2 -translate-x-1/2 -translate-y-1/2 rounded-full border border-surface"
                    style={{
                      left: `${hoverRatio * 100}%`,
                      top: `${chart.yPercent(layer.upper[hover])}%`,
                      backgroundColor: layer.color,
                    }}
                    aria-hidden="true"
                  />
                ))}
              <div
                className="pointer-events-none absolute top-0 z-10 min-w-[96px] whitespace-nowrap rounded-md border border-border bg-surface/95 px-2 py-1.5 text-[10px] leading-4 shadow-lg backdrop-blur-sm"
                style={{ left: `${hoverRatio * 100}%`, transform: tooltipTransform }}
              >
                <div className="mb-1 font-mono text-[9px] text-muted">
                  {new Date(hoverTime * 1000).toLocaleTimeString('zh-CN', { hour12: false })}
                </div>
                {hoverRows.map(row => (
                  <div key={row.key} className="flex items-center gap-1.5 text-foreground">
                    <span
                      className="h-1.5 w-1.5 shrink-0 rounded-full"
                      style={{ backgroundColor: row.color }}
                      aria-hidden="true"
                    />
                    <span className="text-muted">{row.label}</span>
                    <span className="ml-auto font-mono tabular-nums">{pctText(row.value)}</span>
                  </div>
                ))}
              </div>
            </>
          )}
        </div>
      </div>

      <div
        className="relative mt-1 h-3.5 font-mono text-[10px] leading-none text-muted"
        style={{ marginLeft: Y_LABEL_WIDTH }}
        aria-hidden="true"
      >
        {xTicks.map(tick => (
          <span
            key={tick.label}
            className="absolute top-0 whitespace-nowrap"
            style={
              tick.ratio <= 0.001
                ? { left: 0 }
                : tick.ratio >= 0.999
                  ? { right: 0 }
                  : { left: `${tick.ratio * 100}%`, transform: 'translateX(-50%)' }
            }
          >
            {tick.label}
          </span>
        ))}
      </div>

      {showLegend && (
        <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[10px] text-muted">
          {layers.map(layer => (
            <span key={layer.key} className="inline-flex items-center gap-1.5">
              <span
                className="h-0.5 w-3 rounded-full"
                style={{ backgroundColor: layer.color, opacity: layer.stroke === false ? 0.65 : 1 }}
                aria-hidden="true"
              />
              {layer.label}
            </span>
          ))}
        </div>
      )}
    </div>
  )
}

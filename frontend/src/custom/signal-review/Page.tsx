import { useEffect, useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Activity, ArrowUpRight, BarChart3, CalendarRange, CircleHelp,
  Database, Info, Layers, Loader2, Play, RefreshCw, Search, ShieldCheck,
  Target, TrendingUp,
} from 'lucide-react'
import type { EChartsOption } from 'echarts'
import {
  api, type ForwardStartResult, type SignalForwardContrast, type SignalForwardJob,
  type SignalForwardLatest, type SignalForwardStock, type SignalForwardSummary,
} from '@/lib/api'
import { cn } from '@/lib/cn'
import { Modal } from '@/components/Modal'
import { MiniCandlestick } from '@/components/stock-table/MiniCandlestick'
import { fmtPct, fmtBigNum } from '@/lib/format'
import { PageHeader } from '@/components/PageHeader'
import { useECharts } from '@/pages/backtest/charts/useECharts'

/**
 * 信号收益回测 — 用已完成的「信号前瞻表现」真实研究结果, 回答一个问题:
 * 这个信号触发之后, 股票后续表现到底比不触发时好还是差? 值不值得用来回避/选股?
 *
 * 展示与交互参考「策略工厂」: 左侧信号列表点选切换 + 顶部周期/区间切换联动 +
 * 指标卡一眼看关键数字 + 月度收益曲线。视觉风格保持本系统浅色工具风。
 *
 * 数据全部来自 /api/signal-forward-performance/latest (全市场真实回测),
 * 本页只读展示, 不发起新的研究任务。
 */

type Horizon = 1 | 5 | 10

const HORIZONS: Horizon[] = [1, 5, 10]

/** 取某信号某周期的全区间对照记录（本页不做发现/验证切分，统一看 all） */
function pickContrast(
  contrast: SignalForwardContrast[], signalId: string, horizon: Horizon,
): SignalForwardContrast | undefined {
  return contrast.find(r => r.signal_id === signalId && r.horizon === horizon && r.split === 'all')
}

/** 判定一个数是否为有效数字 */
const isNum = (v: number | null | undefined): v is number =>
  v != null && Number.isFinite(v)

/** 结论判定: diff = 命中组均收益 - 未命中组均收益。负值代表触发后更差(适合回避)。 */
type Verdict = {
  tone: 'avoid' | 'reverse' | 'weak' | 'thin' | 'na'
  badge: string
  headline: string
  detail: string
}

function verdictOf(c: SignalForwardContrast | undefined, horizon: Horizon): Verdict {
  if (!c || !isNum(c.diff) || !isNum(c.hit_mean) || !isNum(c.miss_mean)) {
    return {
      tone: 'na', badge: '暂无数据', headline: '还没有可比对的回测结果',
      detail: '先运行一次信号前瞻表现研究，这里会自动展示命中组与未命中组的收益差异。',
    }
  }
  const diff = c.diff
  const hit = c.hit_mean
  const miss = c.miss_mean
  const n = c.hit_count ?? 0
  const absDiff = Math.abs(diff)
  if (n < 100) {
    return {
      tone: 'thin', badge: '样本不足', headline: '命中样本太少，暂时下不了结论',
      detail: `只有 ${fmtBigNum(n)} 次有效命中，统计结果不够稳，建议换更长的区间或更大的股票池再看。`,
    }
  }
  if (absDiff < 0.002) {
    return {
      tone: 'weak', badge: '差别很小', headline: '触发和不触发，后续表现几乎没差别',
      detail: `命中组 ${fmtPct(hit)} vs 未命中组 ${fmtPct(miss)}，只差 ${fmtPct(diff)}，这个信号基本没有区分度。`,
    }
  }
  if (diff < 0) {
    return {
      tone: 'avoid', badge: '值得回避', headline: `触发后 ${horizon} 天明显更弱，回避有据`,
      detail: `命中组平均 ${fmtPct(hit)}，未命中组 ${fmtPct(miss)}，低了 ${fmtPct(Math.abs(diff))}。触发这个信号后买入，短期表现显著更差。`,
    }
  }
  return {
    tone: 'reverse', badge: '方向相反', headline: `触发后反而更强，别拿它来回避`,
    detail: `命中组平均 ${fmtPct(hit)}，反而比未命中组 ${fmtPct(miss)} 高 ${fmtPct(diff)}。把它当回避信号会适得其反。`,
  }
}

const VERDICT_STYLE: Record<Verdict['tone'], {
  badge: string; banner: string; icon: typeof ShieldCheck
}> = {
  avoid: {
    badge: 'bg-bear/12 text-bear border-bear/30',
    banner: 'border-bear/25 bg-bear/[0.06]',
    icon: ShieldCheck,
  },
  reverse: {
    badge: 'bg-bull/12 text-bull border-bull/30',
    banner: 'border-bull/25 bg-bull/[0.06]',
    icon: TrendingUp,
  },
  weak: {
    badge: 'bg-elevated text-secondary border-border',
    banner: 'border-border bg-elevated/40',
    icon: Activity,
  },
  thin: {
    badge: 'bg-warning/12 text-warning border-warning/30',
    banner: 'border-warning/25 bg-warning/[0.06]',
    icon: CircleHelp,
  },
  na: {
    badge: 'bg-elevated text-muted border-border',
    banner: 'border-border bg-elevated/40',
    icon: Database,
  },
}

/** 6 个指标卡 */
function MetricCard({
  label, value, hint, tone = 'neutral',
}: {
  label: string; value: string; hint?: string
  tone?: 'neutral' | 'bull' | 'bear'
}) {
  const valueCls = tone === 'bull' ? 'text-bull' : tone === 'bear' ? 'text-bear' : 'text-foreground'
  return (
    <div className="rounded-lg border border-border bg-surface px-3.5 py-3">
      <div className="text-[11px] text-muted">{label}</div>
      <div className={cn('mt-1 font-mono text-xl font-semibold tracking-tight tabular-nums', valueCls)}>
        {value}
      </div>
      {hint && <div className="mt-0.5 text-[10px] text-secondary">{hint}</div>}
    </div>
  )
}

/** 单只股票卡片：该股在当前信号下的命中表现（点击弹出日K图） */
function StockCard({ row, horizon, onOpen }: { row: SignalForwardStock; horizon: number; onOpen: () => void }) {
  const ret = row.mean_return
  const tone = !isNum(ret) ? 'text-foreground' : ret >= 0 ? 'text-bull' : 'text-bear'
  const up = (v: number | null | undefined) => cn('font-mono tabular-nums', isNum(v) && v < 0 ? 'text-bear' : 'text-bull')
  return (
    <button
      type="button"
      onClick={onOpen}
      className="flex cursor-pointer flex-col rounded-lg border border-border bg-surface px-3 py-2.5 text-left transition hover:border-accent/40 hover:shadow-sm"
      title="点击查看日K图与触发点"
    >
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="truncate text-[12px] font-medium text-foreground" title={row.name || row.symbol}>
            {row.name || row.symbol}
          </div>
          <div className="font-mono text-[10px] text-muted">{row.symbol}</div>
        </div>
        <div className="shrink-0 text-right">
          <div className={cn('font-mono text-base font-semibold tabular-nums', tone)}>
            {fmtPct(ret)}
          </div>
          <div className="text-[9px] text-muted">平均 · T+{horizon}</div>
        </div>
      </div>
      <div className="mt-2 grid grid-cols-3 gap-1 border-t border-border pt-2 text-center">
        <div title={`${row.trigger_count} 次信号触发`}>
          <div className="font-mono text-[12px] font-medium tabular-nums text-foreground">{row.trigger_count}</div>
          <div className="text-[9px] text-muted">触发</div>
        </div>
        <div title={`胜率 = 盈利次数 / 可计算 T+${horizon} 收益的触发次数（${row.hit_count}/${row.trigger_count} 次触发可计算收益）`}>
          <div className="font-mono text-[12px] font-medium tabular-nums text-foreground">{fmtPct(row.win_rate)}</div>
          <div className="text-[9px] text-muted">胜率</div>
        </div>
        <div>
          <div className={cn('font-mono text-[11px] font-medium tabular-nums', (row.best_return ?? 0) >= 0 ? 'text-bull' : 'text-bear')}>
            {fmtPct(row.best_return)}
          </div>
          <div className="text-[9px] text-muted">最佳</div>
        </div>
      </div>
      <div className="mt-1.5 flex items-center justify-between gap-2 text-[10px] text-muted">
        <span>最差 <span className={up(row.worst_return)}>{fmtPct(row.worst_return)}</span></span>
        <span>最近 <span className="font-mono tabular-nums">{row.last_signal_date?.slice(5)}</span></span>
      </div>
    </button>
  )
}

/** 日期字符串偏移 n 天 (YYYY-MM-DD) */
function shiftDate(date: string, n: number): string {
  const d = new Date(`${date}T00:00:00Z`)
  d.setUTCDate(d.getUTCDate() + n)
  return d.toISOString().slice(0, 10)
}

/** 个股日K弹窗：复用 MiniCandlestick(watchlist 同款), 标记信号触发点 */
function StockKlineModal({
  row, signalId, horizon, runId, dateFrom, onClose,
}: {
  row: SignalForwardStock; signalId: string; horizon: number
  runId: string | undefined; dateFrom: string | undefined; onClose: () => void
}) {
  const kline = useQuery({
    queryKey: ['sf-stock-kline', row.symbol, dateFrom],
    queryFn: () => {
      // 用研究区间起点做锚, 保证最早的触发日也在窗口内
      // (days 模式是自然日窗口, 次新股/长区间时触发日会被截掉)
      const start = dateFrom ? shiftDate(dateFrom, -15) : undefined
      return start
        ? api.klineDaily(row.symbol, 0, { start, end: shiftDate(new Date().toISOString().slice(0, 10), 1) })
        : api.klineDaily(row.symbol, 180)
    },
    staleTime: 60_000,
  })
  // 该股在该信号下的触发明细(含每次 T+N 收益), 用于标记触发点
  const events = useQuery({
    queryKey: ['sf-stock-events', runId, signalId, row.symbol],
    queryFn: () => api.signalForwardEvents(runId!, signalId, 'discovery', row.symbol, 0),
    enabled: Boolean(runId),
    staleTime: 60_000,
  })
  const rows = kline.data?.rows ?? []
  const markers = useMemo(() => (events.data?.rows ?? []).map(e => {
    const ret = horizon === 1 ? e.return_1d : horizon === 5 ? e.return_5d : e.return_10d
    return {
      date: e.signal_date,
      label: `${e.signal_date} T+${horizon} ${fmtPct(ret ?? null)}`,
    }
  }), [events.data, horizon])
  // 触发日均在日K窗口内才标记, 否则只计数
  const visibleCount = useMemo(() => {
    if (!rows.length || !markers.length) return 0
    const dates = new Set(rows.map(r => r.date))
    return markers.filter(m => dates.has(m.date)).length
  }, [rows, markers])

  return (
    <Modal onClose={onClose} ariaLabel="个股日K图" panelClassName="w-full max-w-3xl bg-surface border border-border rounded-lg shadow-xl p-4">
      <div className="mb-3 flex items-start justify-between gap-3">
        <div>
          <div className="flex items-baseline gap-2">
            <span className="text-sm font-semibold text-foreground">{row.name || row.symbol}</span>
            <span className="font-mono text-[11px] text-muted">{row.symbol}</span>
          </div>
          <div className="mt-0.5 text-[11px] text-muted">
            T+{horizon} 平均 {fmtPct(row.mean_return)} · {row.trigger_count} 次触发
            {row.hit_count < row.trigger_count && `（仅 ${row.hit_count} 次可计算 T+${horizon} 收益）`}
            · 胜率 {fmtPct(row.win_rate)}
            {events.data && events.data.total > 24 && ' (触发明细仅显示最近 24 次)'}
          </div>
        </div>
        <button
          type="button"
          onClick={onClose}
          className="rounded border border-border px-2 py-1 text-[11px] text-secondary hover:text-foreground"
        >
          关闭 (Esc)
        </button>
      </div>
      {kline.isLoading ? (
        <div className="grid h-[280px] place-items-center text-[12px] text-muted">正在加载日K…</div>
      ) : kline.isError || rows.length === 0 ? (
        <div className="grid h-[280px] place-items-center text-[12px] text-danger">日K加载失败</div>
      ) : (
        <MiniCandlestick rows={rows} width={726} height={300} volume markers={markers} tooltip />
      )}
      <div className="mt-2 text-[10px] text-muted">
        ▲ 橙色标记 = 信号触发日（悬浮看日期与当次 T+{horizon} 收益，收益尚无法计算的触发也会标记）
        {visibleCount > 0 && ` · 窗口内已标记 ${visibleCount}/${events.data?.rows.length ?? 0} 次`}
      </div>
    </Modal>
  )
}

const STOCK_SORTS: { key: string; label: string }[] = [
  { key: 'mean_return', label: '平均收益' },
  { key: 'hit_count', label: '命中次数' },
  { key: 'win_rate', label: '胜率' },
  { key: 'recent', label: '最近命中' },
]
const STOCK_PAGE_SIZE = 12

/** 个股表现分页卡片：当前信号下每只股票的表现 */
function StockCards({ signalId, horizon, horizonKey, runId, dateFrom }: { signalId: string | null; horizon: number; horizonKey: string; runId?: string; dateFrom?: string }) {
  const [sort, setSort] = useState('mean_return')
  const [order, setOrder] = useState<'desc' | 'asc'>('desc')
  const [page, setPage] = useState(1)
  const [openRow, setOpenRow] = useState<SignalForwardStock | null>(null)
  useEffect(() => { setPage(1) }, [horizonKey, sort, order])
  const q = useQuery({
    queryKey: ['sf-stocks', signalId, horizon, sort, order, page],
    queryFn: () => api.signalForwardStocks({
      signal_id: signalId!, horizon, sort, order, page, page_size: STOCK_PAGE_SIZE,
    }),
    enabled: Boolean(signalId),
    staleTime: 60_000,
  })
  const rows = q.data?.rows ?? []
  const total = q.data?.total ?? 0
  const pages = Math.max(1, Math.ceil(total / STOCK_PAGE_SIZE))
  const toggleOrder = () => setOrder(o => (o === 'desc' ? 'asc' : 'desc'))
  const go = (p: number) => setPage(Math.min(pages, Math.max(1, p)))

  return (
    <div className="rounded-lg border border-border bg-surface p-3">
      <div className="mb-2 flex flex-wrap items-center gap-2">
        <Layers className="h-3.5 w-3.5 text-accent" />
        <span className="text-[11px] font-medium text-secondary">个股表现</span>
        <span className="text-[10px] text-muted">共 {fmtBigNum(total)} 只 · T+{horizon}</span>
        <div className="ml-auto flex items-center gap-1.5">
          <div className="flex rounded-md border border-border bg-elevated p-0.5">
            {STOCK_SORTS.map(s => (
              <button
                key={s.key}
                type="button"
                onClick={() => setSort(s.key)}
                className={cn(
                  'rounded px-2 py-0.5 text-[10px] transition',
                  sort === s.key ? 'bg-accent/15 text-accent' : 'text-muted hover:text-secondary',
                )}
              >
                {s.label}
              </button>
            ))}
          </div>
          <button
            type="button"
            onClick={toggleOrder}
            className="rounded border border-border px-1.5 py-0.5 text-[10px] text-secondary hover:text-foreground"
            title="切换升降序"
          >
            {order === 'desc' ? '↓ 从高到低' : '↑ 从低到高'}
          </button>
          {pages > 1 && (
            <div className="flex items-center gap-1 text-[10px] text-secondary">
              <button type="button" onClick={() => go(page - 1)} disabled={page <= 1} className="rounded border border-border px-1.5 py-0.5 disabled:opacity-40">上一页</button>
              <span className="font-mono tabular-nums">{page} / {pages}</span>
              <button type="button" onClick={() => go(page + 1)} disabled={page >= pages} className="rounded border border-border px-1.5 py-0.5 disabled:opacity-40">下一页</button>
            </div>
          )}
        </div>
      </div>
      {q.isLoading ? (
        <div className="py-10 text-center text-[11px] text-muted">正在加载个股表现…</div>
      ) : q.isError ? (
        <div className="py-10 text-center text-[11px] text-danger">个股表现加载失败</div>
      ) : rows.length === 0 ? (
        <div className="py-10 text-center text-[11px] text-muted">该信号还没有可展示的个股表现，点右上角「开始计算」运行一次研究</div>
      ) : (
        <div className="grid grid-cols-2 gap-2 md:grid-cols-3 lg:grid-cols-4 2xl:grid-cols-5">
          {rows.map(r => <StockCard key={r.symbol} row={r} horizon={horizon} onOpen={() => setOpenRow(r)} />)}
        </div>
      )}
      {openRow && signalId && (
        <StockKlineModal
          row={openRow}
          signalId={signalId}
          horizon={horizon}
          runId={runId}
          dateFrom={dateFrom}
          onClose={() => setOpenRow(null)}
        />
      )}
    </div>
  )
}

/** 命中 vs 未命中 收益对比条 — 直观看出谁更强 */
function CompareBar({ label, hit, miss }: { label: string; hit: number; miss: number }) {
  const vals = [hit, miss]
  const max = Math.max(...vals.map(Math.abs), 0.0001)
  const bar = (v: number) => Math.max(3, (Math.abs(v) / max) * 100)
  return (
    <div className="space-y-2.5">
      <div className="text-[11px] font-medium text-secondary">{label}</div>
      <div className="space-y-2">
        <div className="flex items-center gap-2">
          <span className="w-16 shrink-0 text-[11px] text-muted">命中组</span>
          <div className="h-2.5 flex-1 overflow-hidden rounded-full bg-elevated">
            <div
              className={cn('h-full rounded-full', hit >= 0 ? 'bg-bull' : 'bg-bear')}
              style={{ width: `${bar(hit)}%` }}
            />
          </div>
          <span className={cn('w-16 shrink-0 text-right font-mono text-[11px] tabular-nums', hit >= 0 ? 'text-bull' : 'text-bear')}>
            {fmtPct(hit)}
          </span>
        </div>
        <div className="flex items-center gap-2">
          <span className="w-16 shrink-0 text-[11px] text-muted">未命中</span>
          <div className="h-2.5 flex-1 overflow-hidden rounded-full bg-elevated">
            <div
              className={cn('h-full rounded-full opacity-70', miss >= 0 ? 'bg-bull' : 'bg-bear')}
              style={{ width: `${bar(miss)}%` }}
            />
          </div>
          <span className={cn('w-16 shrink-0 text-right font-mono text-[11px] tabular-nums', miss >= 0 ? 'text-bull' : 'text-bear')}>
            {fmtPct(miss)}
          </span>
        </div>
      </div>
    </div>
  )
}

/** 月度收益曲线 — 独立组件, 确保数据到达时图表容器已挂载, echarts 能正确初始化 */
function MonthlyChart({ monthly }: { monthly: (SignalForwardSummary & { month: string })[] }) {
  const option = useMemo<EChartsOption>(() => {
    const months = monthly.map(r => r.month)
    const means = monthly.map(r => r.mean_return == null ? null : +(r.mean_return * 100).toFixed(2))
    const excess = monthly.map(r => r.mean_excess_return == null ? null : +(r.mean_excess_return * 100).toFixed(2))
    return {
      animationDuration: 400,
      grid: { left: 46, right: 16, top: 34, bottom: 26 },
      legend: {
        top: 2, right: 8, itemWidth: 14, itemHeight: 8,
        textStyle: { fontSize: 10, color: '#858d9d' },
        data: ['命中组平均收益', '相对未命中超额'],
      },
      tooltip: {
        trigger: 'axis',
        backgroundColor: 'rgba(20,24,33,.96)', borderColor: '#333a48',
        textStyle: { color: '#e7eaf0', fontSize: 11 },
        axisPointer: { type: 'line', lineStyle: { color: '#3a4150' } },
        valueFormatter: (v: unknown) => (v == null ? '—' : `${(v as number).toFixed(2)}%`),
      },
      xAxis: {
        type: 'category', data: months, boundaryGap: false,
        axisLine: { lineStyle: { color: '#3a4150' } },
        axisLabel: { color: '#858d9d', fontSize: 10 },
      },
      yAxis: {
        type: 'value', axisLabel: { color: '#858d9d', fontSize: 10, formatter: '{value}%' },
        splitLine: { lineStyle: { color: '#262c38' } },
      },
      series: [
        {
          name: '命中组平均收益', type: 'line', data: means, smooth: true,
          symbol: 'circle', symbolSize: 5,
          lineStyle: { width: 2.5, color: '#4a7bff' },
          itemStyle: { color: '#4a7bff' },
          areaStyle: {
            color: {
              type: 'linear', x: 0, y: 0, x2: 0, y2: 1,
              colorStops: [
                { offset: 0, color: 'rgba(74,123,255,.28)' },
                { offset: 1, color: 'rgba(74,123,255,0)' },
              ],
            },
          },
        },
        {
          name: '相对未命中超额', type: 'line', data: excess, smooth: true,
          symbol: 'circle', symbolSize: 5,
          lineStyle: { width: 2, color: '#d9a441', type: 'dashed' },
          itemStyle: { color: '#d9a441' },
        },
      ],
    }
  }, [monthly])

  const chartRef = useECharts(option, [monthly])
  return <div ref={chartRef} className="h-full w-full" />
}

export function SignalReview() {
  const { data, isLoading, isError, refetch, isFetching } = useQuery<SignalForwardLatest | null>({
    queryKey: ['signal-forward-latest'],
    queryFn: () => api.signalForwardLatest(),
    staleTime: 60_000,
  })

  const [horizon, setHorizon] = useState<Horizon>(10)
  const [activeId, setActiveId] = useState<string | null>(null)
  const [query, setQuery] = useState('')

  // ---- 按需研究配置 ----
  const qc = useQueryClient()
  const defaults = useQuery({
    queryKey: ['sf-default-config'],
    queryFn: api.signalForwardDefaultConfig,
    staleTime: 60_000,
  })
  const pool = useQuery({
    queryKey: ['sf-symbols'],
    queryFn: api.signalForwardSymbols,
    staleTime: 300_000,
  })
  const [cfg, setCfg] = useState<{
    date_from: string; date_to: string; allMarket: boolean; symbols: string[]
  } | null>(null)
  const [jobId, setJobId] = useState<string | null>(null)
  const [poolQ, setPoolQ] = useState('')

  useEffect(() => {
    if (defaults.data && !cfg) {
      setCfg({
        date_from: defaults.data.date_from,
        date_to: defaults.data.date_to,
        allMarket: true,
        symbols: [],
      })
    }
  }, [defaults.data]) // eslint-disable-line react-hooks/exhaustive-deps

  const start = useMutation({
    mutationFn: () => {
      if (!cfg) return Promise.reject(new Error('配置尚未就绪'))
      const symbols = cfg.allMarket ? (pool.data?.symbols ?? []).map(s => s.symbol) : cfg.symbols
      // 后端仍要求 split_date；本页不做区间切分，设为 date_to 让全部样本落在同一段。
      // 只研究当前选中的信号（左侧点选哪个就算哪个）
      const signalIds = currentId ? [currentId] : []
      return api.signalForwardStart({
        symbols,
        signal_ids: signalIds,
        date_from: cfg.date_from,
        date_to: cfg.date_to,
        split_date: cfg.date_to,
      })
    },
    onSuccess: (r: ForwardStartResult) => setJobId(r.job_id),
  })
  const job = useQuery({
    queryKey: ['sf-job', jobId],
    enabled: Boolean(jobId),
    queryFn: () => api.signalForwardStatus(jobId!),
    refetchInterval: q => {
      const s = (q as unknown as { state?: { data?: SignalForwardJob } }).state?.data?.status
      return s === 'succeeded' || s === 'failed' || s === 'cancelled' ? false : 1200
    },
  })
  useEffect(() => {
    const s = job.data?.status
    if (s === 'succeeded') {
      void qc.invalidateQueries({ queryKey: ['signal-forward-latest'] })
      setJobId(null)
    }
  }, [job.data?.status]) // eslint-disable-line react-hooks/exhaustive-deps

  const jobRunning = Boolean(jobId)
    && !['succeeded', 'failed', 'cancelled'].includes(job.data?.status ?? '')

  const filteredPool = useMemo(() => {
    const q = poolQ.trim().toUpperCase()
    const items = pool.data?.symbols ?? []
    return q ? items.filter(s => s.symbol.includes(q) || s.name.includes(poolQ.trim())) : items
  }, [pool.data, poolQ])

  // 信号列表：优先用回测产出（点了就有结果），未跑过时用默认信号兜底，保证左侧始终可选。
  const signals = useMemo(() => {
    const names = new Map<string, string>()
    for (const r of data?.contrast ?? []) names.set(r.signal_id, r.signal_name)
    for (const r of data?.summary ?? []) if (!names.has(r.signal_id)) names.set(r.signal_id, r.signal_name)
    const fallbacks: Record<string, string> = {
      boll_squeeze_warning: '布林缩口观望',
      boll_mid_breakdown: '有效下穿布林中轨',
      ma20_bias_over_10: 'MA20乖离超10%',
    }
    for (const [id, name] of Object.entries(fallbacks)) if (!names.has(id)) names.set(id, name)
    for (const id of defaults.data?.signal_ids ?? []) if (!names.has(id)) names.set(id, id)
    const configIds = data?.config?.signal_ids ?? []
    const produced = [...names.keys()]
    const ordered = [
      ...configIds.filter(id => names.has(id)),
      ...produced.filter(id => !configIds.includes(id)).sort(),
    ]
    return ordered.map(id => ({ id, name: names.get(id) ?? id }))
  }, [data, defaults.data])

  // 搜索过滤（中文名或 id）
  const filteredSignals = useMemo(() => {
    const q = query.trim().toLowerCase()
    if (!q) return signals
    return signals.filter(s => s.name.toLowerCase().includes(q) || s.id.toLowerCase().includes(q))
  }, [signals, query])

  const currentId = activeId && signals.some(s => s.id === activeId) ? activeId : (signals[0]?.id ?? null)

  // 当前信号在各 horizon 的“全区间”判定, 用于左侧列表的小徽章
  const signalVerdicts = useMemo(() => {
    const m = new Map<string, Verdict>()
    for (const s of signals) {
      m.set(s.id, verdictOf(pickContrast(data?.contrast ?? [], s.id, horizon), horizon))
    }
    return m
  }, [signals, data, horizon])

  const contrast = currentId
    ? pickContrast(data?.contrast ?? [], currentId, horizon)
    : undefined
  const verdict = verdictOf(contrast, horizon)

  // 当前信号的月度数据(折线图)。本页提交研究时 split_date=date_to,
  // 全部样本落在 discovery 段(即全区间), 故取 discovery 作为完整月度序列。
  const monthly = useMemo(() => {
    if (!currentId || !data) return []
    return (data.monthly ?? [])
      .filter(r => r.signal_id === currentId && r.split === 'discovery' && r.horizon === horizon)
      .sort((a, b) => a.month.localeCompare(b.month))
  }, [data, currentId, horizon])

  // 当前信号名
  const currentName = signals.find(s => s.id === currentId)?.name ?? '信号'

  return (
    <div className="flex h-full min-h-0 flex-col bg-background">
      <PageHeader
        title="信号收益回测"
        subtitle="基于全市场真实历史数据 · 看信号触发后到底有没有用"
        right={
          cfg && (
            <div className="flex flex-wrap items-center justify-end gap-2">
              {data?.stale && (
                <span className="rounded border border-warning/30 bg-warning/10 px-2 py-1 text-[10px] text-warning">
                  数据已过期，建议重新研究
                </span>
              )}
              {/* 研究区间 */}
              <div className="flex items-center gap-1">
                <CalendarRange className="h-3.5 w-3.5 text-accent" />
                <span className="text-[11px] text-secondary">研究区间</span>
                <input
                  type="date"
                  aria-label="开始日期"
                  className="rounded border border-border bg-elevated px-1.5 py-1 text-[11px] text-foreground"
                  value={cfg.date_from}
                  max={cfg.date_to}
                  onChange={e => setCfg({ ...cfg, date_from: e.target.value })}
                />
                <span className="text-[11px] text-muted">至</span>
                <input
                  type="date"
                  aria-label="结束日期"
                  className="rounded border border-border bg-elevated px-1.5 py-1 text-[11px] text-foreground"
                  value={cfg.date_to}
                  min={cfg.date_from}
                  onChange={e => setCfg({ ...cfg, date_to: e.target.value })}
                />
              </div>
              {/* 全市场开关 */}
              <label className="flex cursor-pointer items-center gap-1 text-[11px] text-secondary">
                <input
                  type="checkbox"
                  checked={cfg.allMarket}
                  onChange={e => setCfg({ ...cfg, allMarket: e.target.checked })}
                />
                全市场
              </label>
              <button
                type="button"
                onClick={() => refetch()}
                className="inline-flex items-center gap-1.5 rounded border border-border bg-surface px-2.5 py-1.5 text-[11px] text-secondary transition hover:border-accent/40 hover:text-foreground"
                disabled={isFetching}
              >
                <RefreshCw className={cn('h-3.5 w-3.5', isFetching && 'animate-spin')} />
                刷新
              </button>
              <button
                type="button"
                className="inline-flex items-center gap-1.5 rounded bg-accent px-3 py-1.5 text-[11px] font-medium text-white transition hover:opacity-90 disabled:opacity-45"
                disabled={
                  jobRunning || start.isPending || !currentId
                  || (!cfg.allMarket && cfg.symbols.length === 0)
                }
                onClick={() => start.mutate()}
              >
                {jobRunning ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Play className="h-3.5 w-3.5" />}
                {jobRunning ? '计算中…' : start.isPending ? '提交中…' : '开始计算'}
              </button>
              {(start.isError || job.data?.status === 'failed') && (
                <span className="text-[11px] text-danger">
                  失败：{String(start.error ?? job.data?.error ?? '')}
                </span>
              )}
              {jobId && (
                <span className="text-[11px] text-muted">
                  · {jobRunning ? `执行中 ${job.data?.progress ?? 0}%` : job.data?.status === 'succeeded' ? '已完成' : ''}
                </span>
              )}
            </div>
          )
        }
      />

      {/* 非全市场时的股票池选择：仅展开这一行，默认隐藏 */}
      {cfg && !cfg.allMarket && (
        <div className="shrink-0 border-b border-border bg-surface px-3 py-2">
          <input
            className="w-full rounded border border-border bg-elevated px-2 py-1 text-[11px]"
            placeholder="按代码/名称搜索，勾选加入股票池"
            value={poolQ}
            onChange={e => setPoolQ(e.target.value)}
          />
          <div className="mt-1 max-h-24 overflow-auto rounded border border-border">
            {filteredPool.slice(0, 200).map(s => (
              <label key={s.symbol} className="flex items-center gap-1 px-2 py-0.5 text-[11px]">
                <input
                  type="checkbox"
                  checked={cfg.symbols.includes(s.symbol)}
                  onChange={() => setCfg(c => c ? {
                    ...c,
                    symbols: c.symbols.includes(s.symbol)
                      ? c.symbols.filter(x => x !== s.symbol)
                      : [...c.symbols, s.symbol],
                  } : c)}
                />
                {s.symbol} {s.name}
              </label>
            ))}
            {filteredPool.length === 0 && <p className="p-2 text-[11px] text-muted">没有匹配的股票。</p>}
          </div>
          <p className="text-[10px] text-muted">已选 {cfg.symbols.length} 只。</p>
        </div>
      )}

      {isLoading && (
        <div className="flex flex-1 items-center justify-center text-sm text-muted">正在加载研究结果…</div>
      )}
      {isError && (
        <div className="flex flex-1 flex-col items-center justify-center gap-3 text-sm text-muted">
          <div className="text-danger">加载失败，请确认后端服务正常。</div>
          <button type="button" onClick={() => refetch()} className="rounded border border-border bg-surface px-3 py-1.5 text-xs text-secondary">重试</button>
        </div>
      )}
      {!isLoading && !isError && !data && (
        <div className="flex flex-1 flex-col items-center justify-center gap-2 px-6 text-center">
          <Database className="h-8 w-8 text-muted" />
          <div className="text-sm text-foreground">还没有回测结果</div>
          <div className="max-w-md text-xs text-muted">
            在上方设置研究区间、股票池与信号后点「开始计算」，运行完成后这里会自动展示每个信号的收益回测结论。
          </div>
        </div>
      )}

      {data && signals.length > 0 && (
        <div className="grid min-h-0 flex-1 grid-cols-1 gap-3 p-3 lg:grid-cols-[240px_minmax(0,1fr)]">
          {/* 左栏: 信号列表(点选切换) */}
          <aside className="flex min-h-0 flex-col gap-2">
            <div className="flex items-center gap-1.5 px-1 text-[11px] font-medium text-secondary">
              <Layers className="h-3.5 w-3.5" />
              信号列表
              <span className="ml-auto text-[10px] text-muted">
                {query ? `${filteredSignals.length}/${signals.length}` : signals.length} 个
              </span>
            </div>
            {/* 搜索框 */}
            <div className="relative">
              <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted" />
              <input
                type="text"
                value={query}
                onChange={e => setQuery(e.target.value)}
                placeholder="搜索信号名称或 ID"
                className="w-full rounded-lg border border-border bg-surface py-2 pl-8 pr-2 text-[11px] text-foreground outline-none transition placeholder:text-muted focus:border-accent/50"
              />
            </div>
            {/* 可滚动列表 */}
            <div className="min-h-0 flex-1 space-y-2 overflow-y-auto pr-1">
              {filteredSignals.map(s => {
                const v = signalVerdicts.get(s.id)!
                const style = VERDICT_STYLE[v.tone]
                const active = s.id === currentId
                return (
                  <button
                    key={s.id}
                    type="button"
                    onClick={() => setActiveId(s.id)}
                    className={cn(
                      'w-full rounded-lg border p-2.5 text-left transition',
                      active
                        ? 'border-accent/50 bg-accent/[0.07] shadow-sm'
                        : 'border-border bg-surface hover:border-accent/30',
                    )}
                  >
                    <div className="flex items-start justify-between gap-2">
                      <span className={cn('text-[12px] font-medium leading-tight', active ? 'text-foreground' : 'text-secondary')}>
                        {s.name}
                      </span>
                      <span className={cn('shrink-0 rounded border px-1.5 py-0.5 text-[9px] leading-none', style.badge)}>
                        {v.badge}
                      </span>
                    </div>
                    <div className="mt-1 font-mono text-[10px] text-muted">{s.id}</div>
                  </button>
                )
              })}
              {filteredSignals.length === 0 && (
                <div className="py-8 text-center text-[11px] text-muted">没有匹配的信号</div>
              )}
            </div>
          </aside>

          {/* 主区 */}
          <section className="min-h-0 min-w-0 space-y-3 overflow-y-auto pr-1">
            {/* 标题 + 切换 */}
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <Target className="h-4 w-4 text-accent" />
                <h2 className="text-sm font-semibold text-foreground">{currentName}</h2>
              </div>
              <div className="flex items-center gap-1.5">
                <div className="flex rounded-lg border border-border bg-surface p-0.5">
                  {HORIZONS.map(h => (
                    <button
                      key={h}
                      type="button"
                      onClick={() => setHorizon(h)}
                      className={cn(
                        'rounded-md px-2.5 py-1 text-[11px] transition',
                        horizon === h ? 'bg-accent/15 text-accent' : 'text-muted hover:text-secondary',
                      )}
                    >
                      T+{h}
                    </button>
                  ))}
                </div>
              </div>
            </div>

            {/* 结论横幅 */}
            <div className={cn('flex items-start gap-3 rounded-lg border p-3.5', VERDICT_STYLE[verdict.tone].banner)}>
              {(() => {
                const Icon = VERDICT_STYLE[verdict.tone].icon
                return <Icon className={cn('mt-0.5 h-5 w-5 shrink-0', verdict.tone === 'avoid' ? 'text-bear' : verdict.tone === 'reverse' ? 'text-bull' : 'text-secondary')} />
              })()}
              <div className="min-w-0">
                <div className="flex items-center gap-2">
                  <span className={cn('rounded border px-2 py-0.5 text-[10px] font-medium', VERDICT_STYLE[verdict.tone].badge)}>
                    {verdict.badge}
                  </span>
                  <span className="text-[13px] font-semibold text-foreground">{verdict.headline}</span>
                </div>
                <p className="mt-1.5 text-[11px] leading-relaxed text-secondary">{verdict.detail}</p>
              </div>
            </div>

            {/* 指标卡 */}
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 xl:grid-cols-6">
              <MetricCard
                label="命中组平均收益"
                value={fmtPct(contrast?.hit_mean)}
                tone={isNum(contrast?.hit_mean) ? (contrast!.hit_mean >= 0 ? 'bull' : 'bear') : 'neutral'}
                hint={`T+${horizon}`}
              />
              <MetricCard
                label="未命中组平均收益"
                value={fmtPct(contrast?.miss_mean)}
                tone={isNum(contrast?.miss_mean) ? (contrast!.miss_mean >= 0 ? 'bull' : 'bear') : 'neutral'}
                hint="同期对照"
              />
              <MetricCard
                label="收益差（命中−对照）"
                value={fmtPct(contrast?.diff)}
                tone={isNum(contrast?.diff) ? (contrast!.diff >= 0 ? 'bull' : 'bear') : 'neutral'}
                hint={isNum(contrast?.diff) ? (contrast!.diff < 0 ? '触发后更弱' : '触发后更强') : undefined}
              />
              <MetricCard
                label="命中组胜率"
                value={fmtPct(contrast?.hit_win_rate)}
                hint="盈利次数占比"
              />
              <MetricCard
                label="信号命中率"
                value={fmtPct(contrast?.hit_rate)}
                hint="触发股票占比"
              />
              <MetricCard
                label="有效命中样本"
                value={fmtBigNum(contrast?.hit_count)}
                hint="次交易"
              />
            </div>

            {/* 图表 + 对照 */}
            <div className="grid grid-cols-1 gap-3 xl:grid-cols-[minmax(0,1.4fr)_minmax(0,1fr)]">
              {/* 月度收益曲线 */}
              <div className="rounded-lg border border-border bg-surface p-3">
                <div className="mb-1 flex items-center gap-1.5 text-[11px] font-medium text-secondary">
                  <BarChart3 className="h-3.5 w-3.5" />
                  月度收益走势
                  <span className="ml-auto text-[10px] text-muted">全区间 · T+{horizon}</span>
                </div>
                {monthly.length > 0 ? (
                  <div className="h-[220px] w-full">
                    <MonthlyChart monthly={monthly} />
                  </div>
                ) : (
                  <div className="grid h-[220px] place-items-center text-[11px] text-muted">
                    该区间没有月度数据
                  </div>
                )}
              </div>

              {/* 命中 vs 未命中 */}
              <div className="space-y-3 rounded-lg border border-border bg-surface p-3">
                <div className="flex items-center gap-1.5 text-[11px] font-medium text-secondary">
                  <ArrowUpRight className="h-3.5 w-3.5" />
                  命中组 vs 未命中组
                </div>
                {isNum(contrast?.hit_mean) && isNum(contrast?.miss_mean) ? (
                  <CompareBar
                    label={`T+${horizon} 平均收益`}
                    hit={contrast!.hit_mean!}
                    miss={contrast!.miss_mean!}
                  />
                ) : (
                  <div className="py-6 text-center text-[11px] text-muted">暂无对照数据</div>
                )}
              </div>
            </div>

            {/* 个股表现：每只股票在该信号下的表现卡片，分页浏览，点击弹日K */}
            <StockCards signalId={currentId} horizon={horizon} horizonKey={`${currentId}-${horizon}`} runId={data?.run_id} dateFrom={data?.config?.date_from} />

            {/* 数据说明 */}
            <div className="flex items-start gap-1.5 text-[10px] leading-relaxed text-muted">
              <Info className="mt-0.5 h-3 w-3 shrink-0" />
              收益差为负（命中组跑输未命中组）说明该信号触发后短期更弱，适合作为回避信号；为正说明触发后反而更强，不宜回避。
              所有数据来自已完成的全市场回测，胜率与样本量供参考，不构成投资建议。
            </div>
          </section>
        </div>
      )}
    </div>
  )
}

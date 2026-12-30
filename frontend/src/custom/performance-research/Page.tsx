import { useEffect, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { ArrowDown, ArrowLeft, ArrowUp, ArrowUpDown, CalendarRange, ChevronLeft, ChevronRight, Columns3, RefreshCw, X } from 'lucide-react'
import { PageHeader } from '@/components/PageHeader'
import { FieldHint } from './FieldHint'
import { matchesName } from './filterRows'
import { CandidateReview, type Candidate } from './CandidateReview'
import { MiniChart } from '@/custom/research-workbench/shared/MiniChart'
import { ZoomChart } from './ZoomChart'
import { StrategyResearchDrawer, StrategyStateBadge } from './StrategyResearchDrawer'

const ROOT = '/performance-research'
const API = `/api${ROOT}`
type Kind = 'signal' | 'strategy'
type Tab = Kind | 'candidate'
type Row = {
  kind: Kind; id: string; name: string; version: string; current: boolean; created_at: string
  timeframe: 'daily' | 'minute'; baseline_version: string | null
  research_only?: boolean; assessment_status: keyof typeof STATUS; assessment_reason: string; assessment_job_id: string | null; assessment_report_available?: boolean
  horizons?: HorizonMetrics | null; segments?: Segment[] | null
  definition?: string | null
  research_status: string; scan_job_id: string | null; can_scan: boolean; metrics: Record<string, number | null> | null
  metrics_source?: 'assessment' | 'latest_backtest' | null; metrics_job_id?: string | null
  metrics_window?: { start: string | null; end: string | null } | null; metrics_finished_at?: string | null
  research_state?: { state: string; locked?: boolean; client?: string | null; expires_at?: string | null; lock_reason?: string | null } | null
}
type HorizonMetrics = Record<string, { mean?: number | null; up_share?: number | null; down_share?: number | null
  up_avg?: number | null; down_avg?: number | null; up_down_ratio?: number | null; valid_events?: number | null } | undefined>
type Segment = { start: string; end: string; mean: number | null; up_share: number | null; down_share: number | null
  up_avg: number | null; down_avg: number | null; valid_events: number; trigger_days: number; thin: boolean }
type Baseline = {
  version: string | null; local: boolean; start: string | null; end: string | null
  days: number | null; coverage: number | null; reason: string | null; reason_text: string | null
  assessed?: { start: string; end: string; days: number } | null
}
type Catalog = { objects: Row[]; baseline_gap: string; candidates: Candidate[]; baseline?: Baseline }
const LABEL = { signal: '信号', strategy: '策略', candidate: '候选审核' }
const STATUS = { insufficient_data: '数据不足', manual_only: '仅支持手动', queued: '排队中', running: '运行中',
  cancelling: '正在取消', cancelled: '已取消', interrupted: '已中断', failed: '失败', succeeded: '已完成',
  ok: '已完成', passed: '达标', not_passed: '未达标', insufficient_samples: '样本不足' }
const statusLabel = (key: string) => STATUS[key as keyof typeof STATUS] ?? '未运行'
type MetricCol = readonly [key: string, label: string, hint: string]
const COLS: Record<Kind, readonly MetricCol[]> = {
  signal: [
    ['mean', '3日均涨跌', '触发后 3 个交易日的平均涨跌，只看绝对收益、不扣基准。按事件等权：每个"股票 + 触发日"算一次，等于随手按信号买一次的平均结果。'],
    ['up_share', '上涨占比', '3 日后收涨的事件占比。与下跌占比、平盘占比合计 100%。'],
    ['up_avg', '上涨均幅', '收涨的那些事件平均涨多少；与涨跌比、上涨占比一起看，才知道赚的时候赚多大。'],
    ['down_share', '下跌占比', '3 日后收跌的事件占比。'],
    ['down_avg', '下跌均幅', '收跌的那些事件平均跌多少。'],
    ['up_down_ratio', '涨跌比', '上涨均幅 ÷ 下跌均幅的绝对值。大于 1 表示平均每笔盈利大于平均亏损；但整体是否赚钱还要乘上涨跌占比，所以必须和 3 日均涨跌一起看。'],
    ['valid_events', '事件数', '统计区间内可计算收益的事件数：次日有可成交开盘价、到期有估值；被剔除的事件不计入。'],
    ['trigger_days', '触发日', '至少有一个有效事件的交易日数；与事件数对照，可判断信号触发是否过度集中在少数几天。'],
  ],
  strategy: [
    ['avg_return', '平均交易收益', '全量独立执行（每笔交易独立计算，非账户净值）时的平均每笔收益。'],
    ['median_return', '中位数收益', '每笔交易收益的中位数；相比平均值更不容易被个别极端交易带偏。'],
    ['win_rate', '胜率', '盈利交易笔数占全部有效交易笔数的比例。'],
    ['profit_factor', '盈亏比', '总盈利 ÷ 总亏损；大于 1 表示整体盈利，小于 1 表示整体亏损。'],
    ['n_trades', '有效交易数', '同时具备入场价与离场价、可计算收益的完整交易笔数。'],
    ['n_days', '有效交易日', '至少产生一笔交易的交易日数，用于判断样本在时间上的分散程度。'],
    ['avg_duration', '平均持有天数', '每笔交易从入场到离场的平均持有交易日数。'],
    ['total_return', '累计收益', '按逐日等权组合净值累计的区间收益率：每个交易日等权持有当日全部候选、逐日复利。与逐笔平均收益口径不同，更接近按策略连续操作的结果。'],
    ['annual_return', '年化收益', '把区间累计收益按交易日数折算为年化收益率（按 252 个交易日/年）；区间越短，年化值波动越大。'],
    ['max_drawdown', '最大回撤', '组合净值从阶段高点到随后低点的最大回撤幅度（负值）；绝对值越大，持有过程越难承受。'],
    ['sharpe', '夏普比率', '日收益均值 ÷ 日收益标准差 × √252（未扣无风险利率）；越高说明承担单位波动换来的收益越多，负值表示承担波动却没有正收益。'],
    ['sortino', '索提诺比率', '与夏普同口径，但分母只计下跌波动，不把上涨波动当作风险。'],
    ['calmar', '卡玛比率', '年化收益 ÷ 最大回撤绝对值；衡量每承受一份回撤换来的年化收益。'],
  ],
}
const HINTS = {
  name: '信号或策略的名称、计算版本号与行情周期；点击名称可在右侧快看中查看该版本详情。',
  assessment: '该计算版本最近一次初检任务的状态（已完成 / 样本不足 / 数据不足 / 仅支持手动 / 运行中）。初检不做达标判定，只给出触发后的绝对涨跌统计；统计区间由页面上方设置的数据区间去掉指标预热段后得出。',
  research: '该版本的独立复核（扫参）任务状态，与初检分别排队执行，慢但更严格。',
  actions: '单行操作：快看（右侧详情）、初检（提交一次初检任务）、确认扫参（提交参数扫描任务）。勾选名称前的复选框可选中多行，再点击工具栏的「初检所选」批量发起初检。',
} as const

const PCT = new Set(['mean', 'up_share', 'down_share', 'up_avg', 'down_avg', 'avg_return', 'median_return', 'win_rate',
  'total_return', 'annual_return', 'max_drawdown'])
const RETURNS = new Set(['mean', 'up_avg', 'down_avg', 'avg_return', 'median_return', 'total_return', 'annual_return'])
/** 比值类指标固定两位小数（整数也保留 .00，和盈亏比/夏普等横向对比一致）。 */
const RATIOS = new Set(['profit_factor', 'up_down_ratio', 'sharpe', 'sortino', 'calmar'])
/** 组合净值口径指标（与逐笔统计口径不同），详情页单独成组。 */
const STRATEGY_PORTFOLIO_KEYS = new Set(['total_return', 'annual_return', 'max_drawdown', 'sharpe', 'sortino', 'calmar'])
const EXTRA_STRATEGY_COLS = ['n_days', 'avg_duration']
const SIGNAL_COL_WIDTH: Record<string, number> = { mean: 112, up_share: 84, up_avg: 84, down_share: 84, down_avg: 84, up_down_ratio: 76, valid_events: 76, trigger_days: 76 }
const COLUMN_KEY = 'performance-research:strategy-columns'
/** 新增组合净值列后升级存储键：旧配置迁移时自动补上这些列。 */
const COLUMN_KEY_V2 = `${COLUMN_KEY}:v2`
const DEFAULT_STRATEGY_COLS = COLS.strategy.map(([key]) => key).filter(key => !EXTRA_STRATEGY_COLS.includes(key))
function loadStrategyCols(): string[] {
  const all = COLS.strategy.map(([key]) => key)
  try {
    const current: unknown = JSON.parse(localStorage.getItem(COLUMN_KEY_V2) ?? 'null')
    if (Array.isArray(current)) return all.filter(key => current.includes(key))
    const legacy: unknown = JSON.parse(localStorage.getItem(COLUMN_KEY) ?? 'null')
    if (Array.isArray(legacy)) {
      // 旧版列配置没有回撤/年化等净值指标，升级时默认补上，避免看不到新列。
      const merged = all.filter(key => legacy.includes(key) || STRATEGY_PORTFOLIO_KEYS.has(key))
      localStorage.setItem(COLUMN_KEY_V2, JSON.stringify(merged))
      return merged
    }
    localStorage.setItem(COLUMN_KEY_V2, JSON.stringify(DEFAULT_STRATEGY_COLS))
  } catch { /* Fall back to defaults when storage is unavailable or corrupt. */ }
  return DEFAULT_STRATEGY_COLS
}
const size = 20
const path = (kind: Kind, id: string, version: string) => `${ROOT}/detail?${new URLSearchParams({ kind, id, version })}`
const stamp = (date: string) => new Date(date).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai' })
const button = 'inline-flex items-center justify-center gap-1.5 rounded-btn border border-border px-2.5 py-1.5 text-xs hover:bg-elevated focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent disabled:opacity-40'
const select = 'rounded-btn border border-border bg-surface px-2 py-1.5 text-xs text-foreground'
const action = 'text-xs text-accent hover:underline disabled:opacity-40'

function Status({ value, prefix }: { value: string; prefix?: string }) {
  // bull/bear 是 A 股涨跌语义色，不能拿来当 UI 状态色（绿色容易被读成"跌"）。
  const dot = ['ok', 'passed', 'succeeded'].includes(value) ? 'bg-secondary'
    : ['running', 'cancelling'].includes(value) ? 'bg-accent'
    : ['queued', 'cancelled', 'interrupted'].includes(value) ? 'bg-muted/40'
    : ['failed', 'not_passed'].includes(value) ? 'bg-danger'
    : value.startsWith('insufficient_') ? 'bg-warning' : 'bg-muted/30'
  return <span className="inline-flex items-center gap-1.5 text-xs">
    <span aria-hidden="true" className={`h-1.5 w-1.5 shrink-0 rounded-full ${dot}`} />
    {prefix}{statusLabel(value)}
  </span>
}

async function get<T>(url: string, signal: AbortSignal): Promise<T> {
  const response = await fetch(url, { signal, cache: 'no-store' })
  if (!response.ok) throw new Error([401, 403].includes(response.status) ? '无权查看，请确认登录状态。' : `读取失败（${response.status}）`)
  return response.json() as Promise<T>
}

type ReadState<T> = { url?: string; data?: T; error?: string; loading: boolean }
function useRead<T>(url: string, revision = 0) {
  const [result, setResult] = useState<ReadState<T>>({ loading: true })
  useEffect(() => {
    const controller = new AbortController()
    // 同一地址刷新时保留已有数据：请求期间不卸载列表，避免整页空白和滚动位置丢失。
    setResult(prev => (prev.url === url && prev.data !== undefined
      ? { url, data: prev.data, loading: true }
      : { url, loading: true }))
    get<T>(url, controller.signal)
      .then(data => setResult({ url, data, loading: false }))
      .catch((e: Error) => {
        if (controller.signal.aborted) return
        setResult(prev => (prev.url === url && prev.data !== undefined
          ? { url, data: prev.data, error: e.message, loading: false }
          : { url, error: e.message, loading: false }))
      })
    return () => controller.abort()
  }, [url, revision])
  // 就地改写已加载数据（例如初检提交后先把该行状态置为排队中），不触发整表刷新。
  const mutate = (updater: (data: T) => T) => setResult(prev =>
    prev.data === undefined ? prev : { ...prev, data: updater(prev.data) })
  return { ...result, mutate }
}

function value(row: Row, key: string) {
  const v = row.metrics?.[key]
  return v == null || !Number.isFinite(v) ? '—' : PCT.has(key) ? `${(v * 100).toFixed(2)}%` : RATIOS.has(key) ? v.toFixed(2) : Number.isInteger(v) ? String(v) : v.toFixed(2)
}

const EVENT_PAGE_SIZE = 24
const eventReasons: Record<string, string> = {
  outside_window: '到期日超出统计区间', missing_entry: '缺少次日有效开盘价', missing_valuation: '缺少到期估值',
  invalid_return: '收益不可计算', low_pool_coverage: '当日行情覆盖率不足',
}
type Bar = { date: string; open: number; high: number; low: number; close: number; volume?: number | null }
type TriggerEvent = {
  symbol: string; date: string; entry_day: string | null; end_day: string | null
  return: number | null; reason: string | null; bars?: Bar[]
}

const shortReasons: Record<string, string> = {
  outside_window: '窗口外', missing_entry: '缺开盘', missing_valuation: '缺估值',
  invalid_return: '收益异常', low_pool_coverage: '覆盖不足',
}
const percent = (v?: number | null) => v == null || !Number.isFinite(Number(v)) ? '—' : `${(Number(v) * 100).toFixed(2)}%`
/** 涨跌类数值带上正号，横向对比时正负更直观。 */
const signed = (v?: number | null) => Number(v) > 0 ? `+${percent(v)}` : percent(v)
const ratio = (v?: number | null) => v == null || !Number.isFinite(Number(v)) ? '—' : Number(v).toFixed(2)
/** A 股语义色只用于涨跌数值。 */
const sign = (v?: number | null) => v == null || !Number.isFinite(Number(v)) ? '' : v > 0 ? 'text-bull' : v < 0 ? 'text-bear' : ''

// 缩略图标注：黄=触发日、蓝=入场日、紫=出场日；holding=true 时把持有期染底。
function eventSpec(event: TriggerEvent) {
  const lines = [
    { date: event.date, color: '#eab308' },
    ...(event.entry_day ? [{ date: event.entry_day, color: '#38bdf8' }] : []),
    ...(event.end_day ? [{ date: event.end_day, color: '#a78bfa' }] : []),
  ]
  return {
    band: event.reason || !event.entry_day || !event.end_day ? undefined : { start: event.entry_day, end: event.end_day },
    vlines: lines,
  }
}

function SignalEvents({ jobId }: { jobId: string }) {
  const [page, setPage] = useState(0)
  const [zoom, setZoom] = useState<TriggerEvent | null>(null)
  const [zoomBars, setZoomBars] = useState<{ bars: Bar[]; lead: number } | null>(null)
  const modal = useRef<HTMLDialogElement>(null)
  const { data, loading, error } = useRead<{ available: boolean; total: number; events: TriggerEvent[] }>(
    `${API}/signal-events/${encodeURIComponent(jobId)}?offset=${page * EVENT_PAGE_SIZE}&limit=${EVENT_PAGE_SIZE}`,
  )
  useEffect(() => {
    if (zoom && !modal.current?.open) modal.current?.showModal()
    if (!zoom && modal.current?.open) modal.current.close()
  }, [zoom])
  // 放大图取更长窗口（前 90 根、后 60 根，另带 60 根前置供 MA60 预热）；失败就退回卡片里那 28 根。
  useEffect(() => {
    if (!zoom) { setZoomBars(null); return }
    let alive = true
    setZoomBars(null)
    fetch(`${API}/signal-events/${encodeURIComponent(jobId)}/zoom?symbol=${encodeURIComponent(zoom.symbol)}&day=${zoom.date}`,
      { cache: 'no-store' })
      .then(response => response.ok
        ? response.json() as Promise<{ bars?: Bar[]; lead?: number }>
        : Promise.reject(new Error('zoom')))
      .then(body => {
        if (!alive) return
        setZoomBars(body.bars?.length ? { bars: body.bars, lead: body.lead ?? 0 } : { bars: zoom.bars ?? [], lead: 0 })
      })
      .catch(() => { if (alive) setZoomBars({ bars: zoom.bars ?? [], lead: 0 }) })
    return () => { alive = false }
  }, [zoom, jobId])

  if (loading) return <p role="status" className="py-6 text-center text-xs text-muted">正在读取本页 K 线…</p>
  if (error) return <p role="alert" className="py-2 text-xs text-danger">{error}</p>
  if (!data?.available) return <p className="py-2 text-xs text-muted">此初检报告没有保存逐条触发明细。</p>
  if (data.total === 0) return <p className="py-2 text-xs text-muted">统计区间内没有合资格的触发。</p>
  const pages = Math.max(1, Math.ceil(data.total / EVENT_PAGE_SIZE))
  return <div className="space-y-3">
    <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 2xl:grid-cols-5">
      {data.events.map(event => <button key={`${event.symbol}/${event.date}`} type="button"
        onClick={() => setZoom(event)} aria-label={`放大 ${event.symbol} ${event.date} 的 K 线`}
        className="rounded-card border border-border bg-elevated/20 p-2 text-left transition-colors hover:border-accent/60 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent">
        <div className="flex items-baseline justify-between gap-2">
          <span className="truncate font-mono text-xs">{event.symbol}</span>
          <span className={`shrink-0 text-sm font-medium tabular-nums ${sign(event.return)}`}>{percent(event.return)}</span>
        </div>
        <div className="mt-0.5 flex items-center gap-1.5 text-[11px] text-muted">
          <span className="tabular-nums">{event.date}</span>
          {event.reason
            ? <span title={`未计入：${eventReasons[event.reason] ?? '数据不足'}`}
                className="cursor-help whitespace-nowrap rounded border border-warning/40 px-1 text-warning">
                {shortReasons[event.reason] ?? '数据不足'}</span>
            : <span>已计入</span>}
        </div>
        <div className="mt-1"><MiniChart bars={event.bars ?? []} spec={eventSpec(event)} stretch /></div>
      </button>)}
    </div>
    <div className="flex items-center justify-between gap-2 text-[11px] text-muted">
      <span className="tabular-nums">共 {data.total} 条 · 第 {page + 1}/{pages} 页</span>
      <div className="flex gap-1.5">
        <button className="rounded-btn border border-border px-2 py-0.5 hover:bg-elevated disabled:opacity-40"
          disabled={page === 0} onClick={() => setPage(page - 1)}>上一页</button>
        <button className="rounded-btn border border-border px-2 py-0.5 hover:bg-elevated disabled:opacity-40"
          disabled={page + 1 >= pages} onClick={() => setPage(page + 1)}>下一页</button>
      </div>
    </div>

    <dialog ref={modal} aria-label="放大 K 线" onClose={() => setZoom(null)}
      className="bottom-auto left-1/2 right-auto top-1/2 m-0 h-auto w-[min(1120px,94vw)] -translate-x-1/2 -translate-y-1/2 overflow-hidden rounded-dialog border border-border bg-surface p-0 text-foreground shadow-2xl backdrop:bg-black/60">
      {zoom && <>
        <div className="flex flex-wrap items-center gap-2 border-b border-border px-4 py-2.5">
          <span className="font-mono text-sm font-medium">{zoom.symbol}</span>
          <span className="text-xs text-muted">触发 {zoom.date}</span>
          <span className={`text-sm font-medium tabular-nums ${sign(zoom.return)}`}>{percent(zoom.return)}</span>
          {zoom.reason && <span className="rounded border border-warning/40 px-1 text-[11px] text-warning">
            未计入：{eventReasons[zoom.reason] ?? '数据不足'}</span>}
          <button className={`${button} ml-auto`} onClick={() => setZoom(null)}><X size={13} />关闭</button>
        </div>
        <div className="p-4">
          {zoomBars === null
            ? <div className="grid h-[420px] place-items-center text-xs text-muted">正在读取更长区间的 K 线…</div>
            : <ZoomChart key={`${zoom.symbol}/${zoom.date}`} bars={zoomBars.bars} lead={zoomBars.lead}
                spec={eventSpec(zoom)} />}
          <div className="mt-3 flex flex-wrap gap-x-6 gap-y-1 text-xs text-muted">
            <span>入场 {zoom.entry_day ?? '—'} 开盘价</span>
            <span>出场 {zoom.end_day ?? '—'} 收盘价</span>
            {zoomBars && zoomBars.bars.length > 0 && <span className="tabular-nums">
              {zoomBars.bars[zoomBars.lead].date} ~ {zoomBars.bars[zoomBars.bars.length - 1].date}</span>}
            <span>上涨为红、下跌为绿（A 股配色），价格为复权价，成交量单位与行情源一致。</span>
          </div>
        </div>
      </>}
    </dialog>
  </div>
}

function Stat({ label, text, tone, hint }: { label: string; text: string; tone?: string; hint?: string }) {
  return <div className="min-w-0 rounded-card border border-border/70 bg-elevated/30 px-2.5 py-2">
    <div className="flex items-center gap-0.5 truncate text-[11px] leading-4 text-muted">
      <span className="truncate">{label}</span>{hint && <FieldHint text={hint} />}
    </div>
    <div className={`mt-0.5 truncate text-lg font-semibold leading-6 tabular-nums ${tone ?? ''}`}>{text}</div>
  </div>
}

/** 分组标题：左侧小标题 + 右侧口径说明。 */
function GroupTitle({ title, note }: { title: string; note: string }) {
  return <div className="mb-1.5 flex items-baseline justify-between gap-2">
    <h3 className="text-sm font-medium">{title}</h3>
    <span className="text-[11px] text-muted">{note}</span>
  </div>
}

/** 单周期表现卡：3 日为主口径并高亮，1 / 5 日作旁证，替代原来的横向表格。 */
function HorizonCard({ horizon, metrics, primary }: {
  horizon: string; metrics?: HorizonMetrics[string]; primary?: boolean
}) {
  const rows: [string, string, string][] = [
    ['上涨占比', percent(metrics?.up_share), ''],
    ['下跌占比', percent(metrics?.down_share), ''],
    ['上涨均幅', signed(metrics?.up_avg), sign(metrics?.up_avg)],
    ['下跌均幅', signed(metrics?.down_avg), sign(metrics?.down_avg)],
    ['涨跌比', ratio(metrics?.up_down_ratio), ''],
    ['事件数', metrics?.valid_events == null ? '—' : metrics.valid_events.toLocaleString('zh-CN'), ''],
  ]
  return <div className={`rounded-card border px-3 py-2.5 ${primary ? 'border-accent/50 bg-accent/[0.07]' : 'border-border/70 bg-elevated/20'}`}>
    <div className="flex items-baseline justify-between gap-2">
      <span className={`text-xs ${primary ? 'font-medium text-foreground' : 'text-muted'}`}>{horizon} 日</span>
      <span className={`text-[10px] tracking-wide ${primary ? 'text-accent' : 'text-muted/70'}`}>{primary ? '主口径' : '旁证'}</span>
    </div>
    <div className="mt-0.5 flex items-baseline gap-1.5">
      <span className={`text-2xl font-semibold leading-8 tabular-nums ${sign(metrics?.mean)}`}>{signed(metrics?.mean)}</span>
      <span className="text-[11px] text-muted">平均涨跌</span>
    </div>
    <dl className="mt-2 grid grid-cols-2 gap-x-4 gap-y-1 border-t border-border/60 pt-2 text-[11px] leading-4 xl:grid-cols-3">
      {rows.map(([label, text, tone]) => <div key={label} className="flex items-baseline gap-1.5">
        <dt className="truncate text-muted">{label}</dt>
        <dd className={`shrink-0 tabular-nums ${tone}`}>{text}</dd>
      </div>)}
    </dl>
  </div>
}

function VersionDetail({ kind, id, initial }: { kind: Kind; id: string; initial?: string }) {
  const { data, error, loading } = useRead<{ versions: Row[] }>(`${API}/versions/${kind}/${encodeURIComponent(id)}`)
  const [selected, setSelected] = useState(initial)
  if (loading) return <p role="status" className="text-sm text-muted">正在读取计算版本…</p>
  if (error) return <p role="alert" className="text-sm text-danger">{error}</p>
  const row = data?.versions.find(r => r.version === selected) ?? data?.versions.find(r => r.current)
  if (!row) return <p className="text-sm text-muted">没有可用计算版本。</p>
  const hasReport = row.assessment_report_available ?? (row.assessment_status === 'succeeded')
  // 基准版本号形如 local:strategy:<hash>，只显示哈希前 10 位；完整值留在 title 里。
  const baseline = row.baseline_version ? (row.baseline_version.split(':').pop() ?? '').slice(0, 10) : '—'
  return <section className="space-y-5">
    {/* 顶部只保留一行身份信息：名称 + 计算版本 + 报告入口；状态与基准压到下面一行小字。 */}
    <div className="flex flex-wrap items-center gap-x-3 gap-y-2 border-b border-border/60 pb-2.5">
      <h2 className="min-w-0 break-words text-lg font-semibold">{row.name}</h2>
      {kind === 'signal' && row.definition && <span
        className="min-w-0 max-w-[min(40rem,100%)] truncate text-xs leading-5 text-muted sm:border-l sm:border-border sm:pl-3"
        title={`信号定义：${row.definition}`}>
        <span className="mr-1.5 select-none text-[11px] text-muted/70">定义</span>{row.definition}
      </span>}
      <label className="flex items-center gap-1.5 text-[11px] text-muted">计算版本
        <select className={select} value={row.version} onChange={e => setSelected(e.target.value)}>
          {data?.versions.map(v => <option key={v.version} value={v.version}>#{v.version} · {stamp(v.created_at)}{v.current && '（当前）'}</option>)}
        </select>
      </label>
      {row.assessment_job_id && <Link reloadDocument={kind === 'signal' && hasReport}
        className="ml-auto shrink-0 text-xs text-accent hover:underline"
        to={!hasReport ? '/backtest-tasks' : kind === 'signal'
          ? `/api/backtest-jobs/${encodeURIComponent(row.assessment_job_id)}/result`
          : `/backtest?tab=strategy&job_id=${encodeURIComponent(row.assessment_job_id)}`}>
        {hasReport ? (row.research_only ? '研究初检报告' : '正式初检报告') : '任务池'} →
      </Link>}
    </div>
    <p className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] leading-5 text-muted">
      <Status value={row.assessment_status} prefix={row.research_only ? '研究初检：' : '初检：'} />
      <span className="tabular-nums" title={row.baseline_version ?? undefined}>基准 {baseline}</span>
      {row.scan_job_id && <span className="flex items-center gap-1.5">扫参<Status value={row.research_status} />
        {row.research_status === 'succeeded' && <a className={action}
          href={`/api/backtest-jobs/${encodeURIComponent(row.scan_job_id)}/result`}>复核结果</a>}</span>}
      {row.assessment_reason && <span className="min-w-0 text-muted/80">{row.assessment_reason}</span>}
      {row.metrics_source === 'latest_backtest' && row.metrics_window && (
        <span className="min-w-0 text-warning">
          指标来自最近回测 {row.metrics_window.start ?? '—'} ~ {row.metrics_window.end ?? '—'}
          （任务 {row.metrics_job_id}，非同口径初检）
        </span>
      )}
    </p>

    {kind === 'signal' ? <div className="space-y-4">
      <div>
        <GroupTitle title="触发后表现" note="事件等权 · 不含基准 · 3 日为主口径" />
        <div className="grid gap-2 sm:grid-cols-3">
          {['1', '3', '5'].map(horizon => <HorizonCard key={horizon} horizon={horizon}
            metrics={row.horizons?.[horizon]} primary={horizon === '3'} />)}
        </div>
      </div>
      {(row.segments?.length ?? 0) > 1 && <div>
        <GroupTitle title="分段表现" note="仅作描述，不参与状态判定" />
        <div className="divide-y divide-border/60 overflow-hidden rounded-card border border-border text-xs">
          {row.segments?.map(segment => <div key={segment.start} className="flex flex-wrap items-center gap-x-3 gap-y-0.5 px-2 py-1.5">
            <span className="tabular-nums text-muted">{segment.start} ~ {segment.end}</span>
            <span className={`ml-auto tabular-nums ${sign(segment.mean)}`}>{percent(segment.mean)}</span>
            <span className="w-12 text-right tabular-nums text-muted" title="上涨占比">{percent(segment.up_share)}</span>
            <span className="w-14 text-right tabular-nums text-muted" title="有效事件数">{segment.valid_events} 次</span>
            {segment.thin && <span className="text-[11px] text-warning">样本少</span>}
          </div>)}
        </div>
      </div>}
    </div> : <div className="space-y-4">
      <div>
        <GroupTitle title="逐笔交易统计" note="全量独立执行 · 每笔交易单独计算" />
        <div className="grid grid-cols-2 gap-2 md:grid-cols-4 xl:grid-cols-7">
          {COLS.strategy.filter(([k]) => !STRATEGY_PORTFOLIO_KEYS.has(k)).map(([k, label, hint]) =>
            <Stat key={k} label={label} text={value(row, k)} hint={hint}
              tone={RETURNS.has(k) ? sign(row.metrics?.[k]) : undefined} />)}
        </div>
      </div>
      <div>
        <GroupTitle title="组合净值表现" note="逐日等权净值口径 · 与逐笔统计口径不同" />
        <div className="grid grid-cols-2 gap-2 md:grid-cols-3 xl:grid-cols-6">
          {COLS.strategy.filter(([k]) => STRATEGY_PORTFOLIO_KEYS.has(k)).map(([k, label, hint]) =>
            <Stat key={k} label={label} text={value(row, k)} hint={hint}
              tone={RETURNS.has(k) ? sign(row.metrics?.[k]) : undefined} />)}
        </div>
      </div>
    </div>}

    {/* 明细始终展开：详情页就是来看触发个案的，不再折叠。 */}
    {kind === 'signal' && hasReport && row.assessment_job_id && <div className="border-t border-border/60 pt-4">
      <GroupTitle title="逐条触发明细" note="黄线触发 · 蓝线入场 · 紫线出场 · 红底持有期 · 点击放大" />
      <SignalEvents key={row.assessment_job_id} jobId={row.assessment_job_id} />
    </div>}
  </section>
}

export function PerformanceDetail() {
  const [query] = useSearchParams()
  const kind = query.get('kind')
  const objectId = query.get('id')
  return <main className="flex h-full min-h-0 flex-col">
    <PageHeader className="shrink-0" title="回测详情" right={<Link className={button} to={ROOT}><ArrowLeft size={14} />返回列表</Link>} />
    <div className="min-h-0 flex-1 overflow-y-auto px-4 py-4 sm:px-5">
      <div className="mx-auto w-full max-w-[1560px]">
        {objectId && (kind === 'signal' || kind === 'strategy')
          ? <VersionDetail key={`${kind}/${objectId}/${query.get('version')}`} kind={kind} id={objectId} initial={query.get('version') ?? undefined} />
          : <p role="alert">该详情不存在。</p>}
      </div>
    </div>
  </main>
}

const defaults = { period: 'daily', status: 'all', order: 'new', page: 1, sortKey: '', sortDir: 'desc' as 'desc' | 'asc', query: '' }
export function PerformanceResearch() {
  const [tab, setTab] = useState<Tab>('signal')
  const [settings, setSettings] = useState({ signal: { ...defaults }, strategy: { ...defaults } })
  const [strategyCols, setStrategyCols] = useState<string[]>(loadStrategyCols)
  function toggleColumn(key: string) {
    const next = strategyCols.includes(key) ? strategyCols.filter(col => col !== key) : [...strategyCols, key]
    setStrategyCols(next)
    try { localStorage.setItem(COLUMN_KEY_V2, JSON.stringify(next)) } catch { /* Settings remain usable in this session. */ }
  }
  const [revision, setRevision] = useState(0)
  const { data, error, loading, mutate } = useRead<Catalog>(API, revision)
  // 提交初检后先把对应行就地改成排队中，再静默刷新校准；避免整表重载和滚动位置重置。
  function applyAssess(kind: Kind, outcomes: { object_id: string; job_id?: string; status?: string }[]) {
    const byId = new Map(outcomes.filter(item => item.job_id || item.status).map(item => [item.object_id, item]))
    if (byId.size === 0) return
    mutate(catalog => ({
      ...catalog,
      objects: catalog.objects.map(item => {
        const hit = item.kind === kind ? byId.get(item.id) : undefined
        if (!hit) return item
        return { ...item,
          assessment_status: (hit.status ?? 'queued') as Row['assessment_status'],
          assessment_job_id: hit.job_id ?? item.assessment_job_id }
      }),
    }))
  }
  const [researchDetail, setResearchDetail] = useState<{ id: string; name: string } | null>(null)
  const [selected, setSelected] = useState<string[]>([])
  const [assessSelected, setAssessSelected] = useState<string[]>([])
  const [scanMessage, setScanMessage] = useState('')
  const [assessMessage, setAssessMessage] = useState('')
  const [busy, setBusy] = useState(false)
  async function assess(row: Row) {
    setBusy(true)
    setAssessMessage('')
    try {
      const response = await fetch(`${API}/assess`, { method: 'POST',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ kind: row.kind, object_id: row.id }) })
      const result = await response.json()
      if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '初检提交失败')
      setAssessMessage(result.reused ? `${row.name} 已有初检任务在进行中。` : `已提交 ${row.name} 的初检任务，可在回测任务池查看进度。`)
      applyAssess(row.kind, [{ object_id: row.id, job_id: result.job_id, status: result.status }])
      setRevision(n => n + 1)
    } catch (error) {
      setAssessMessage(error instanceof Error ? error.message : '初检提交失败')
    } finally {
      setBusy(false)
    }
  }
  async function assessBatch(targetRows?: Row[]) {
    if (tab === 'candidate') return
    const chosen = targetRows ?? rows
    if (chosen.length === 0) return
    const targets = chosen.map(row => row.id)
    const note = tab === 'strategy' ? '策略初检为全市场回测，任务在队列中串行执行，可能耗时较长。' : ''
    const scope = targetRows ? `所选 ${targets.length} 个` : `当前筛选的 ${targets.length} 个`
    if (!window.confirm(`将提交${scope}${LABEL[tab]}初检任务（已有任务在运行的会复用）。${note}确定继续？`)) return
    setBusy(true)
    setAssessMessage('')
    try {
      const response = await fetch(`${API}/assess-batch`, { method: 'POST',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ kind: tab, object_ids: targets }) })
      const result = await response.json()
      if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '批量初检提交失败')
      const parts = [`已提交 ${result.submitted} 个初检任务`]
      if (result.reused) parts.push(`复用运行中 ${result.reused} 个`)
      if (result.failed) {
        const reason = result.results.find((item: { error?: string }) => item.error)?.error
        parts.push(`跳过 ${result.failed} 个${reason ? `（${reason}）` : ''}`)
      }
      setAssessMessage(`${parts.join('，')}，可在回测任务池查看进度。`)
      applyAssess(tab, result.results ?? [])
      if (targetRows) setAssessSelected([])
      setRevision(n => n + 1)
    } catch (error) {
      setAssessMessage(error instanceof Error ? error.message : '批量初检提交失败')
    } finally {
      setBusy(false)
    }
  }
  async function confirmScans(versions: string[]) {
    setBusy(true)
    setScanMessage('')
    try {
      const response = await fetch(`${API}/signal-scans/confirm`, { method: 'POST',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ versions: versions.map(Number) }) })
      const result = await response.json()
      if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '扫参确认失败')
      setSelected([])
      setScanMessage(`已确认 ${result.jobs.length} 项信号扫参。`)
      setRevision(n => n + 1)
    } catch (error) {
      setScanMessage(error instanceof Error ? error.message : '扫参确认失败')
    } finally {
      setBusy(false)
    }
  }
  const [baselineMessage, setBaselineMessage] = useState('')
  const [baselineBusy, setBaselineBusy] = useState(false)
  async function saveBaseline(form: HTMLFormElement) {
    const payload = new FormData(form)
    const start = String(payload.get('start') || '') || null
    const end = String(payload.get('end') || '') || null
    setBaselineBusy(true)
    setBaselineMessage('')
    try {
      const response = await fetch(`${API}/settings`, {
        method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ start, end }),
      })
      const result = await response.json()
      if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '保存失败')
      const applied = result.baseline as Baseline | undefined
      setBaselineMessage(`已生效：${applied?.start ?? '—'} ~ ${applied?.end ?? '—'}，${applied?.days ?? 0} 个交易日`
        + (result.detail ? `。${result.detail}` : ''))
      setRevision(n => n + 1)
    } catch (failure) {
      setBaselineMessage(failure instanceof Error ? failure.message : '保存失败')
    } finally {
      setBaselineBusy(false)
    }
  }
  const filter = settings[tab === 'candidate' ? 'signal' : tab]
  function adjust(changes: Partial<typeof defaults>) {
    if (tab !== 'candidate') setSettings(prev => ({ ...prev, [tab]: { ...prev[tab], ...changes } }))
  }
  function sortBy(key: string) {
    adjust({ sortKey: key, sortDir: filter.sortKey === key && filter.sortDir === 'desc' ? 'asc' : 'desc', page: 1 })
  }
  // 名称筛选只影响列表本身：分页、排序、快看的「上一条/下一条」都跟着过滤后的集合走。
  const keyword = filter.query.trim().toLowerCase()
  const rows = (data?.objects ?? []).filter(r => r.kind === tab && (filter.period === 'all' || filter.period === r.timeframe)
    && (filter.status === 'all' || filter.status === r.assessment_status)
    && matchesName(r.name, r.id, filter.query))
  const key = filter.sortKey
  const sorted = key
    ? [...rows].sort((a, b) => {
        const av = a.metrics?.[key]
        const bv = b.metrics?.[key]
        if (av == null && bv == null) return 0
        if (av == null) return 1
        if (bv == null) return -1
        return filter.sortDir === 'desc' ? bv - av : av - bv
      })
    : filter.order === 'old' ? [...rows].reverse() : rows
  const total = Math.max(1, Math.ceil(sorted.length / size))
  const page = Math.min(total, filter.page)
  const visible = sorted.slice((page - 1) * size, page * size)
  const cols = tab === 'candidate' ? [] : COLS[tab].filter(([key]) => tab === 'signal' || strategyCols.includes(key))
  // 多选只对当前筛选结果生效：筛选后不可见的已选项不计入提交。
  const selectedRows = rows.filter(row => assessSelected.includes(row.id))
  const visibleIds = visible.map(row => row.id)
  const allVisibleSelected = visibleIds.length > 0 && visibleIds.every(id => assessSelected.includes(id))
  const someVisibleSelected = visibleIds.some(id => assessSelected.includes(id))
  const allCheckRef = useRef<HTMLInputElement>(null)
  useEffect(() => {
    if (allCheckRef.current) allCheckRef.current.indeterminate = someVisibleSelected && !allVisibleSelected
  }, [someVisibleSelected, allVisibleSelected])
  function toggleAssess(id: string, checked: boolean) {
    setAssessSelected(prev => checked ? [...prev, id] : prev.filter(value => value !== id))
  }
  function toggleVisibleAssess(checked: boolean) {
    setAssessSelected(prev => checked
      ? [...prev, ...visibleIds.filter(id => !prev.includes(id))]
      : prev.filter(id => !visibleIds.includes(id)))
  }
  return <main className="flex h-full min-h-0 min-w-0 flex-col">
    <PageHeader className="shrink-0" title="回测表现" subtitle="信号 / 策略 / 候选" right={<Link to="/backtest-tasks" className={button}>回测任务池</Link>} />
    <nav aria-label="表现分类" className="flex shrink-0 gap-5 border-b border-border px-4 sm:px-5">{(Object.keys(LABEL) as Tab[]).map(kind =>
      <button type="button" key={kind} aria-pressed={tab === kind} className={`border-b-2 px-1 py-2.5 text-sm ${tab === kind ? 'border-accent font-semibold text-accent' : 'border-transparent text-muted hover:text-foreground'}`}
        onClick={() => { setTab(kind); setAssessMessage(''); setScanMessage(''); setAssessSelected([]) }}>{LABEL[kind]}</button>)}</nav>
    {/* 工具栏里的下拉弹框（基准区间 / 列设置）要盖住下方 sticky 表头，这一层必须高于 thead 的 z-20。 */}
    <div className="relative z-40 flex shrink-0 flex-wrap items-center gap-x-3 gap-y-2 border-b border-border/60 px-4 py-2 text-xs text-muted sm:px-5">
      {tab !== 'candidate' && <>
        <label className="flex items-center gap-1.5">名称
          <span className="relative inline-flex">
            <input type="text" value={filter.query} onChange={event => adjust({ query: event.target.value, page: 1 })}
              placeholder="搜索名称或编号" aria-label={`按名称筛选${LABEL[tab]}`}
              className={`${select} w-40 pr-6`} />
            {filter.query && <button type="button" aria-label="清除名称筛选" onClick={() => adjust({ query: '', page: 1 })}
              className="absolute right-1 top-1/2 -translate-y-1/2 rounded-sm p-0.5 text-muted hover:text-foreground"><X size={12} /></button>}
          </span>
        </label>
        <label className="flex items-center gap-1.5">周期<select className={select} value={filter.period} onChange={e => adjust({ period: e.target.value, page: 1 })}>
          <option value="daily">日线</option><option value="minute">分钟</option><option value="all">全部</option>
        </select></label>
        <label className="flex items-center gap-1.5">初检状态<select className={select} value={filter.status} onChange={e => adjust({ status: e.target.value, page: 1 })}>
          <option value="all">全部</option>{Object.entries(STATUS).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select></label>
        <label className="flex items-center gap-1.5">排序<select className={select} value={filter.sortKey ? '__metric' : filter.order} onChange={e => {
          if (e.target.value === '__metric') return
          adjust({ order: e.target.value, sortKey: '', page: 1 })
        }}>
          {filter.sortKey && <option value="__metric" disabled>按表头指标排序</option>}
          <option value="new">版本最新优先</option><option value="old">版本最早优先</option>
        </select></label>
      </>}
      <div className="ml-auto flex flex-wrap items-center gap-2 text-foreground">
        <details className="relative">
          <summary className={`${button} cursor-pointer list-none [&::-webkit-details-marker]:hidden`}><CalendarRange size={14} />基准区间</summary>
          <form key={data?.baseline?.version ?? 'none'} className="absolute right-0 z-20 mt-1 w-72 space-y-2.5 rounded-btn border border-border bg-surface p-3 shadow-lg"
            aria-label="回测基准区间设置" onSubmit={event => { event.preventDefault(); void saveBaseline(event.currentTarget) }}>
            <p className="text-xs leading-5 text-muted">初检、扫参与策略初检都使用该区间；留空 = 最近 270 个交易日。修改后会重建基准，并按新窗口重新初检日线信号。</p>
            <label className="block text-xs">起始日期<input type="date" name="start" defaultValue={data?.baseline?.start ?? ''}
              className="mt-1 w-full rounded-btn border border-border bg-base px-2 py-1.5 text-xs" /></label>
            <label className="block text-xs">结束日期<input type="date" name="end" defaultValue={data?.baseline?.end ?? ''}
              className="mt-1 w-full rounded-btn border border-border bg-base px-2 py-1.5 text-xs" /></label>
            <div className="flex gap-2">
              <button type="submit" className={button} disabled={baselineBusy}>{baselineBusy ? '重建中…' : '保存并重建'}</button>
              <button type="button" className={button} disabled={baselineBusy} onClick={event => {
                const form = event.currentTarget.form
                if (!form) return
                for (const name of ['start', 'end']) {
                  const field = form.elements.namedItem(name)
                  if (field instanceof HTMLInputElement) field.value = ''
                }
                void saveBaseline(form)
              }}>恢复默认</button>
            </div>
            {baselineMessage && <p className="text-xs leading-5" role="status">{baselineMessage}</p>}
          </form>
        </details>
        {tab === 'signal' && selected.length > 0 && <button className={button} disabled={busy || loading} onClick={() => void confirmScans(selected)}>
          确认所选扫参（{selected.length}）</button>}
        {tab === 'strategy' && <details className="relative">
          <summary className={`${button} cursor-pointer list-none [&::-webkit-details-marker]:hidden`}><Columns3 size={14} />列设置</summary>
          <fieldset className="absolute right-0 z-20 mt-1 max-h-80 w-44 space-y-2 overflow-auto rounded-btn border border-border bg-surface p-3 shadow-lg" aria-label="策略指标列">
            {COLS.strategy.map(([key, label]) => <label key={key} className="flex items-center gap-2">
              <input type="checkbox" className="accent-accent" checked={strategyCols.includes(key)} onChange={() => toggleColumn(key)} />{label}
            </label>)}
          </fieldset>
        </details>}
        {tab !== 'candidate' && selectedRows.length > 0 && <button type="button" className={button} disabled={loading || busy}
          onClick={() => void assessBatch(selectedRows)}>初检所选（{selectedRows.length}）</button>}
        {tab !== 'candidate' && <button type="button" className={button} disabled={loading || busy || rows.length === 0}
          onClick={() => void assessBatch()}>批量初检（{rows.length}）</button>}
        <button type="button" className={button} disabled={loading || busy} onClick={() => { adjust({ page: 1 }); setSelected([]); setAssessSelected([]); setRevision(n => n + 1) }}><RefreshCw size={14} className={loading && data ? 'animate-spin' : undefined} />刷新</button>
      </div>
    </div>
    {tab !== 'candidate' && (assessMessage || (tab === 'signal' && scanMessage)) && <p className="shrink-0 px-4 py-2 text-sm sm:px-5" role="status">{assessMessage || scanMessage}</p>}
    <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
      {loading && !data && <p className="py-12 text-center text-sm text-muted" role="status">正在读取回测表现…</p>}
      {error && !data && <p className="py-12 text-center text-sm text-danger" role="alert">{error}</p>}
      {error && data && <p className="shrink-0 border-b border-border/60 px-4 py-2 text-xs text-danger sm:px-5" role="alert">{error}</p>}
      {data && <>
        {data.baseline_gap && <p className="shrink-0 border-b border-border/60 px-4 py-2 text-xs leading-relaxed text-muted sm:px-5">{data.baseline_gap}</p>}
        {data.baseline?.start && <p className="shrink-0 border-b border-border/60 px-4 py-1.5 text-xs text-muted sm:px-5">
          数据区间 {data.baseline.start} ~ {data.baseline.end} · {data.baseline.days} 个交易日
          {data.baseline.coverage != null && ` · 有价覆盖 ${(data.baseline.coverage * 100).toFixed(1)}%`}
          {data.baseline.local ? ' · 仅研究' : ' · 正式'}
          {data.baseline.assessed && (data.baseline.assessed.days === data.baseline.days
            ? ' · 信号统计覆盖全部交易日（指标预热取窗口外行情）'
            : ` · 信号统计 ${data.baseline.assessed.start} ~ ${data.baseline.assessed.end}（${data.baseline.assessed.days} 个交易日）`)}
        </p>}
        {tab === 'candidate' ? <div className="min-h-0 flex-1 overflow-auto p-4 sm:px-5"><CandidateReview candidates={data.candidates} refresh={() => setRevision(n => n + 1)} /></div>
          : visible.length === 0 ? <p className="py-12 text-center text-sm text-muted">
            {keyword ? `没有名称包含「${filter.query.trim()}」的${LABEL[tab]}。` : `没有符合筛选条件的${LABEL[tab]}。`}</p> : <>
          <div className="min-h-0 flex-1 overflow-auto">
            <table className="w-full table-fixed whitespace-nowrap text-left text-sm" aria-label={`${LABEL[tab]}回测表现`}>
              <colgroup>
                <col style={{ width: 176 }} />
                {cols.map(([key]) => <col key={key} style={{ width: tab === 'signal' ? SIGNAL_COL_WIDTH[key] ?? 96 : 104 }} />)}
                <col style={{ width: 104 }} />
                <col style={{ width: 68 }} />
                <col style={{ width: 160 }} />
              </colgroup>
              <thead className="sticky top-0 z-20 border-b border-border bg-elevated text-[11px] text-muted"><tr>
                <th scope="col" className="sticky left-0 z-30 bg-elevated px-3 py-2.5 font-medium">
                  <div className="flex items-start gap-2">
                    <input ref={allCheckRef} type="checkbox" className="mt-0.5 accent-accent" aria-label={`全选本页${LABEL[tab]}`}
                      checked={allVisibleSelected} disabled={busy || visible.length === 0}
                      onChange={event => toggleVisibleAssess(event.target.checked)} />
                    <span className="min-w-0">{LABEL[tab]}名称<FieldHint text={HINTS.name} /></span>
                  </div>
                </th>
                {cols.map(([key, label, hint]) => {
                  const active = filter.sortKey === key
                  return <th scope="col" className="px-2 py-2.5 text-right font-medium" key={key}
                    aria-sort={active ? filter.sortDir === 'desc' ? 'descending' : 'ascending' : 'none'}>
                    <span className="inline-flex items-center gap-1">
                      <button type="button" title={`按${label}排序`} onClick={() => sortBy(key)}
                        className={`inline-flex items-center gap-0.5 rounded-sm hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent ${active ? 'text-foreground' : ''}`}>
                        {label}
                        {active ? (filter.sortDir === 'desc' ? <ArrowDown size={11} aria-hidden /> : <ArrowUp size={11} aria-hidden />)
                          : <ArrowUpDown size={11} className="opacity-50" aria-hidden />}
                      </button>
                      <FieldHint text={hint} />
                    </span>
                  </th>
                })}
                <th scope="col" className="px-2 py-2.5 font-medium">初检状态<FieldHint text={HINTS.assessment} /></th>
                <th scope="col" className="px-2 py-2.5 font-medium">深研状态<FieldHint text={HINTS.research} /></th>
                <th scope="col" className="px-2 py-2.5 font-medium">操作<FieldHint text={HINTS.actions} /></th>
              </tr></thead>
              <tbody className="divide-y divide-border/60">{visible.map(row => <tr className="group hover:bg-elevated/50" key={row.id}>
                <th className="sticky left-0 z-10 bg-base px-3 py-2 font-normal" scope="row">
                  <div className="flex items-start gap-2">
                    <input type="checkbox" className="mt-1 shrink-0 accent-accent" aria-label={`选择 ${row.name} 发起初检`}
                      checked={assessSelected.includes(row.id)} disabled={busy}
                      onChange={event => toggleAssess(row.id, event.target.checked)} />
                    <div className="min-w-0 flex-1">
                      <Link to={path(row.kind, row.id, row.version)} target="_blank" rel="noreferrer"
                        className="block max-w-36 truncate text-left font-medium hover:text-accent hover:underline sm:max-w-64" title={`${row.name}（在新标签页打开）`}>{row.name}</Link>
                      <span className="mt-0.5 block text-xs tabular-nums text-muted" title={stamp(row.created_at)}>#{row.version} · {row.timeframe === 'daily' ? '日线' : '分钟'}</span>
                      {row.research_state && row.research_state.state !== 'idle' && (
                        <span className="mt-1 block" title={row.research_state.locked ? `锁定原因：${row.research_state.lock_reason || '未填写'}` : undefined}>
                          <StrategyStateBadge state={row.research_state} />
                        </span>
                      )}
                    </div>
                  </div>
                </th>
                {cols.map(([key]) => {
                  const metric = row.metrics?.[key]
                  const color = metric != null && RETURNS.has(key) ? metric > 0 ? 'text-bull' : metric < 0 ? 'text-bear' : '' : ''
                  return <td className={`px-2 text-right tabular-nums ${color}`} key={key}>{value(row, key)}</td>
                })}
                <td className="px-2" title={row.assessment_reason || undefined}>
                  <span className={row.assessment_reason ? 'cursor-help' : undefined}>
                    <Status value={row.assessment_status} prefix={row.research_only ? '研究 · ' : undefined} />
                  </span>
                  {row.metrics_source === 'latest_backtest' && row.metrics_window && (
                    <span className="mt-0.5 block cursor-help text-[10px] leading-4 text-muted"
                      title={`指标来自最近回测 ${row.metrics_window.start ?? '—'} ~ ${row.metrics_window.end ?? '—'} · 任务 ${row.metrics_job_id} · 完成于 ${row.metrics_finished_at ? stamp(row.metrics_finished_at) : '—'}`}>
                      指标：最近回测
                    </span>
                  )}
                </td>
                <td className="px-2"><Status value={row.research_status} /></td>
                <td className="px-2"><div className="flex items-center gap-1">
                  <Link className={action} to={path(row.kind, row.id, row.version)} target="_blank" rel="noreferrer"
                    aria-label={`在新标签页查看 ${row.name}`}>快看</Link>
                  {row.kind === 'strategy' && (
                    <button type="button" className={action} onClick={() => setResearchDetail({ id: row.id, name: row.name })}>
                      研究档案
                    </button>
                  )}
                  <button type="button" className={action}
                    disabled={busy || ['queued', 'running', 'cancelling'].includes(row.assessment_status)}
                    onClick={() => void assess(row)}>{['queued', 'running', 'cancelling'].includes(row.assessment_status) ? '初检中' : '初检'}</button>
                  {row.can_scan && <>
                    <input type="checkbox" className="accent-accent" aria-label={`选择 ${row.name} 扫参`} checked={selected.includes(row.version)}
                      disabled={busy || (selected.length >= 20 && !selected.includes(row.version))}
                      onChange={event => setSelected(prev => event.target.checked ? [...prev, row.version] : prev.filter(v => v !== row.version))} />
                    <button type="button" className={action} disabled={busy} onClick={() => void confirmScans([row.version])}>确认扫参</button>
                  </>}
                </div></td>
              </tr>)}</tbody>
            </table>
          </div>
          <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-t border-border px-4 py-2 text-xs text-muted sm:px-5">
            <span>共 {rows.length} 条 · 本页 {visible.length} 条</span>
            <div className="flex items-center gap-2"><button className={button} disabled={page === 1} onClick={() => adjust({ page: page - 1 })}><ChevronLeft size={14} />上一页</button>
            <span className="tabular-nums">{page} / {total}</span><button className={button} disabled={page === total} onClick={() => adjust({ page: page + 1 })}>下一页<ChevronRight size={14} /></button></div>
          </div>
        </>}
      </>}
    </div>
    {researchDetail && (
      <StrategyResearchDrawer
        strategyId={researchDetail.id}
        strategyName={researchDetail.name}
        onClose={() => setResearchDetail(null)}
        onChanged={() => setRevision(n => n + 1)}
      />
    )}
  </main>
}

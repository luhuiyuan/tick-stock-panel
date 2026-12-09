import { useEffect, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { ArrowDown, ArrowLeft, ArrowUp, ArrowUpDown, CalendarRange, ChevronLeft, ChevronRight, Columns3, RefreshCw, X } from 'lucide-react'
import { PageHeader } from '@/components/PageHeader'
import { ResearchPlans } from './ResearchPlans'
import { FieldHint } from './FieldHint'
import { CandidateReview, type Candidate } from './CandidateReview'

const ROOT = '/performance-research'
const API = `/api${ROOT}`
type Kind = 'signal' | 'strategy'
type Tab = Kind | 'candidate'
type Row = {
  kind: Kind; id: string; name: string; version: string; current: boolean; created_at: string
  timeframe: 'daily' | 'minute'; baseline_version: string | null
  research_only?: boolean; assessment_status: keyof typeof STATUS; assessment_reason: string; assessment_job_id: string | null; assessment_report_available?: boolean
  horizons?: HorizonMetrics | null; segments?: Segment[] | null
  research_status: string; scan_job_id: string | null; can_scan: boolean; metrics: Record<string, number | null> | null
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
  ],
}
const HINTS = {
  name: '信号或策略的名称、计算版本号与行情周期；点击名称可在右侧快看中查看该版本详情。',
  assessment: '该计算版本最近一次初检任务的状态（已完成 / 样本不足 / 数据不足 / 仅支持手动 / 运行中）。初检不做达标判定，只给出触发后的绝对涨跌统计；统计区间由页面上方设置的数据区间去掉指标预热段后得出。',
  research: '该版本的独立复核（扫参）任务状态，与初检分别排队执行，慢但更严格。',
  actions: '单行操作：快看（右侧详情）、初检（提交一次初检任务）、确认扫参（提交参数扫描任务）。',
} as const

const PCT = new Set(['mean', 'up_share', 'down_share', 'up_avg', 'down_avg', 'avg_return', 'median_return', 'win_rate'])
const RETURNS = new Set(['mean', 'up_avg', 'down_avg', 'avg_return', 'median_return'])
const EXTRA_STRATEGY_COLS = ['n_days', 'avg_duration']
const SIGNAL_COL_WIDTH: Record<string, number> = { mean: 112, up_share: 84, up_avg: 84, down_share: 84, down_avg: 84, up_down_ratio: 76, valid_events: 76, trigger_days: 76 }
const COLUMN_KEY = 'performance-research:strategy-columns'
const size = 20
const manual = (kind: Kind) => kind === 'signal' ? '/signal-review' : '/backtest?tab=strategy'
const path = (kind: Kind, id: string, version: string) => `${ROOT}/detail?${new URLSearchParams({ kind, id, version })}`
const stamp = (date: string) => new Date(date).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai' })
const button = 'inline-flex items-center justify-center gap-1.5 rounded-btn border border-border px-2.5 py-1.5 text-xs hover:bg-elevated focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent disabled:opacity-40'
const select = 'rounded-btn border border-border bg-surface px-2 py-1.5 text-xs text-foreground'
const action = 'text-xs text-accent hover:underline disabled:opacity-40'

function Status({ value, prefix }: { value: string; prefix?: string }) {
  const dot = ['ok', 'passed', 'succeeded'].includes(value) ? 'bg-bear'
    : ['queued', 'running', 'cancelling'].includes(value) ? 'bg-accent'
    : ['failed', 'not_passed'].includes(value) ? 'bg-danger'
    : value.startsWith('insufficient_') ? 'bg-warning' : 'bg-muted/50'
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

function useRead<T>(url: string, revision = 0) {
  const [result, setResult] = useState<{ data?: T; error?: string; loading: boolean }>({ loading: true })
  useEffect(() => {
    const controller = new AbortController()
    setResult({ loading: true })
    get<T>(url, controller.signal).then(data => setResult({ data, loading: false })).catch((e: Error) => {
      if (!controller.signal.aborted) setResult({ error: e.message, loading: false })
    })
    return () => controller.abort()
  }, [url, revision])
  return result
}

function value(row: Row, key: string) {
  const v = row.metrics?.[key]
  return v == null || !Number.isFinite(v) ? '—' : PCT.has(key) ? `${(v * 100).toFixed(2)}%` : Number.isInteger(v) ? String(v) : v.toFixed(2)
}

const EVENT_PAGE_SIZE = 30
const eventReasons: Record<string, string> = {
  outside_window: '到期日超出统计区间', missing_entry: '缺少次日有效开盘价', missing_valuation: '缺少到期估值',
  invalid_return: '收益不可计算', low_pool_coverage: '当日行情覆盖率不足',
}
type TriggerEvent = { symbol: string; date: string; return: number | null; reason: string | null }

function SignalEvents({ jobId }: { jobId: string }) {
  const [page, setPage] = useState(0)
  const { data, loading, error } = useRead<{ available: boolean; total: number; events: TriggerEvent[] }>(
    `${API}/signal-events/${encodeURIComponent(jobId)}?offset=${page * EVENT_PAGE_SIZE}&limit=${EVENT_PAGE_SIZE}`,
  )
  const pct = (metric: number | null) => metric == null ? '—' : `${(metric * 100).toFixed(2)}%`
  return <div className="space-y-2 text-sm">
    <p className="text-muted">统计区间内合资格的触发，逐个列出触发后 3 个交易日的涨跌（不含基准）。</p>
    {loading ? <p role="status">正在读取明细…</p> : error ? <p role="alert">{error}</p> : !data?.available
      ? <p>此初检报告没有保存逐条触发明细。</p> : data.total === 0 ? <p>统计区间内没有合资格的触发。</p> : <>
        <div className="overflow-x-auto"><table className="w-full text-left">
          <thead><tr>{['股票', '触发日', '计入状态', '3日涨跌'].map(label => <th key={label} scope="col">{label}</th>)}</tr></thead>
          <tbody>{data.events.map(event => <tr key={`${event.symbol}/${event.date}`} className="border-t border-border">
            <th scope="row">{event.symbol}</th><td>{event.date}</td>
            <td>{event.reason ? `未计入：${eventReasons[event.reason] ?? '数据不足'}` : '已计入'}</td>
            <td className={event.return == null ? '' : event.return > 0 ? 'text-bull' : event.return < 0 ? 'text-bear' : ''}>{pct(event.return)}</td>
          </tr>)}</tbody>
        </table></div>
        <div className="flex flex-wrap items-center gap-2">
          <button className={button} disabled={page === 0} onClick={() => setPage(page - 1)}>上一页</button>
          <span>第 {page + 1} 页，共 {Math.ceil(data.total / EVENT_PAGE_SIZE)} 页（{data.total} 条）</span>
          <button className={button} disabled={(page + 1) * EVENT_PAGE_SIZE >= data.total} onClick={() => setPage(page + 1)}>下一页</button>
        </div>
      </>}
  </div>
}

function VersionDetail({ kind, id, initial, independent = false }: { kind: Kind; id: string; initial?: string; independent?: boolean }) {
  const { data, error, loading } = useRead<{ versions: Row[] }>(`${API}/versions/${kind}/${encodeURIComponent(id)}`)
  const [selected, setSelected] = useState(initial)
  const [showEvents, setShowEvents] = useState(false)
  if (loading) return <p role="status">正在读取计算版本…</p>
  if (error) return <p role="alert">{error}</p>
  const row = data?.versions.find(r => r.version === selected) ?? data?.versions.find(r => r.current)
  if (!row) return <p>没有可用计算版本。</p>
  const hasReport = row.assessment_report_available ?? (row.assessment_status === 'succeeded')
  return <section className="space-y-4">
    <h2 className="break-words text-lg font-semibold">{row.name}</h2>
    <label className="flex flex-wrap items-center gap-2">计算版本
      <select className={select} value={row.version} onChange={e => { setShowEvents(false); setSelected(e.target.value) }}>
        {data?.versions.map(v => <option key={v.version} value={v.version}>#{v.version} · {stamp(v.created_at)}{v.current && '（当前）'}</option>)}
      </select>
    </label>
    <div className="rounded border border-border p-3">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1"><Status value={row.assessment_status} prefix={row.research_only ? '研究初检：' : '初检：'} /><span className="text-xs text-muted">基准版本：{row.baseline_version ?? '—'}</span></div>
      <p className="text-muted">{row.assessment_reason}</p>
      {row.assessment_job_id && <Link reloadDocument={kind === 'signal' && hasReport} className="text-accent underline" to={!hasReport ? '/backtest-tasks' : kind === 'signal'
        ? `/api/backtest-jobs/${encodeURIComponent(row.assessment_job_id)}/result`
        : `/backtest?tab=strategy&job_id=${encodeURIComponent(row.assessment_job_id)}`}>
        {hasReport ? (row.research_only ? '查看研究初检报告' : '查看正式初检报告') : '查看任务池'}</Link>}
    </div>
    {row.scan_job_id && <p>扫参：{statusLabel(row.research_status)} {row.research_status === 'succeeded' &&
      <a className="text-accent underline" href={`/api/backtest-jobs/${encodeURIComponent(row.scan_job_id)}/result`}>查看独立复核结果</a>}</p>}
    <h3 className="font-medium">{kind === 'signal' ? '信号预测表现' : '全量独立执行表现（非账户净值）'}</h3>
    <dl className="grid grid-cols-2 gap-3 sm:grid-cols-3">{COLS[kind].map(([k, label]) => <div key={k}><dt className="text-muted">{label}</dt><dd>{value(row, k)}</dd></div>)}</dl>
    {kind === 'signal' && row.horizons && <div className="overflow-x-auto text-sm">
      <table className="w-full text-left">
        <caption className="text-left font-medium">统计区间表现（3 日主指标，1 / 5 日旁证；不含基准的绝对涨跌，按事件等权）</caption>
        <thead><tr>{['周期', '平均涨跌', '上涨占比', '下跌占比', '上涨均幅', '下跌均幅', '涨跌比', '事件数'].map(label => <th key={label} scope="col">{label}</th>)}</tr></thead>
        <tbody>{['1', '3', '5'].map(horizon => {
          const metrics = row.horizons?.[horizon]
          const pct = (key: 'mean' | 'up_share' | 'down_share' | 'up_avg' | 'down_avg') =>
            metrics?.[key] == null ? '—' : `${(Number(metrics[key]) * 100).toFixed(2)}%`
          return <tr key={horizon} className="border-t border-border"><th scope="row">{horizon} 日</th>
            <td className={metrics?.mean == null ? '' : metrics.mean > 0 ? 'text-bull' : metrics.mean < 0 ? 'text-bear' : ''}>{pct('mean')}</td>
            <td>{pct('up_share')}</td><td>{pct('down_share')}</td><td>{pct('up_avg')}</td><td>{pct('down_avg')}</td>
            <td>{metrics?.up_down_ratio == null ? '—' : Number(metrics.up_down_ratio).toFixed(2)}</td>
            <td>{metrics?.valid_events ?? '—'}</td>
          </tr>
        })}</tbody>
      </table>
    </div>}
    {kind === 'signal' && (row.segments?.length ?? 0) > 1 && <div className="overflow-x-auto text-sm">
      <table className="w-full text-left">
        <caption className="text-left font-medium">分段表现（描述性参考，不参与状态判定）</caption>
        <thead><tr>{['区间', '平均涨跌', '上涨占比', '事件数', '备注'].map(label => <th key={label} scope="col">{label}</th>)}</tr></thead>
        <tbody>{row.segments?.map(segment => <tr key={segment.start} className="border-t border-border">
          <th scope="row">{segment.start} ~ {segment.end}</th>
          <td className={segment.mean == null ? '' : segment.mean > 0 ? 'text-bull' : segment.mean < 0 ? 'text-bear' : ''}>
            {segment.mean == null ? '—' : `${(segment.mean * 100).toFixed(2)}%`}</td>
          <td>{segment.up_share == null ? '—' : `${(segment.up_share * 100).toFixed(1)}%`}</td>
          <td>{segment.valid_events}</td>
          <td className="text-muted">{segment.thin ? '事件偏少，仅供参考' : ''}</td>
        </tr>)}</tbody>
      </table>
    </div>}
    {kind === 'signal' && hasReport && row.assessment_job_id && <div className="space-y-2">
      <button className={button} aria-expanded={showEvents} onClick={() => setShowEvents(!showEvents)}>{showEvents ? '收起' : '查看'}逐条触发明细</button>
      {showEvents && <SignalEvents key={row.assessment_job_id} jobId={row.assessment_job_id} />}
    </div>}
    <div className="flex flex-wrap gap-4"><Link className="text-accent underline" to={manual(kind)}>打开现有手动回测</Link>
      {!independent && <Link className="text-accent underline" to={path(kind, id, row.version)}>打开独立详情</Link>}</div>
  </section>
}

export function PerformanceDetail() {
  const [query] = useSearchParams()
  const kind = query.get('kind')
  const objectId = query.get('id')
  return <main>
    <PageHeader title="回测详情" right={<Link className={button} to={ROOT}><ArrowLeft size={14} />返回列表</Link>} />
    <div className="max-w-4xl p-5">
    {objectId && (kind === 'signal' || kind === 'strategy')
      ? <VersionDetail key={`${kind}/${objectId}/${query.get('version')}`} kind={kind} id={objectId} independent initial={query.get('version') ?? undefined} />
      : <p role="alert">该详情不存在。</p>}
    </div>
  </main>
}

const defaults = { period: 'daily', status: 'all', order: 'new', page: 1, sortKey: '', sortDir: 'desc' as 'desc' | 'asc' }
export function PerformanceResearch() {
  const [tab, setTab] = useState<Tab>('signal')
  const [settings, setSettings] = useState({ signal: { ...defaults }, strategy: { ...defaults } })
  const [strategyCols, setStrategyCols] = useState<string[]>(() => {
    const standard = COLS.strategy.map(([key]) => key).filter(key => !EXTRA_STRATEGY_COLS.includes(key))
    try {
      const stored: unknown = JSON.parse(localStorage.getItem(COLUMN_KEY) ?? 'null')
      return Array.isArray(stored) ? COLS.strategy.map(([key]) => key).filter(key => stored.includes(key)) : standard
    } catch { return standard }
  })
  function toggleColumn(key: string) {
    const next = strategyCols.includes(key) ? strategyCols.filter(col => col !== key) : [...strategyCols, key]
    setStrategyCols(next)
    try { localStorage.setItem(COLUMN_KEY, JSON.stringify(next)) } catch { /* Settings remain usable in this session. */ }
  }
  const [revision, setRevision] = useState(0)
  const [selected, setSelected] = useState<string[]>([])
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
      setRevision(n => n + 1)
    } catch (error) {
      setAssessMessage(error instanceof Error ? error.message : '初检提交失败')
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
  const [detail, setDetail] = useState<Row | null>(null)
  const dialog = useRef<HTMLDialogElement>(null)
  const { data, error, loading } = useRead<Catalog>(API, revision)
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
  const rows = (data?.objects ?? []).filter(r => r.kind === tab && (filter.period === 'all' || filter.period === r.timeframe)
    && (filter.status === 'all' || filter.status === r.assessment_status))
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
  const index = visible.findIndex(row => row.id === detail?.id)
  const cols = tab === 'candidate' ? [] : COLS[tab].filter(([key]) => tab === 'signal' || strategyCols.includes(key))
  useEffect(() => {
    if (detail && !dialog.current?.open) dialog.current?.showModal()
    if (!detail && dialog.current?.open) dialog.current.close()
  }, [detail])
  return <main className="flex h-full min-h-0 min-w-0 flex-col">
    <PageHeader className="shrink-0" title="回测表现" subtitle="信号 / 策略 / 候选" right={<Link to="/backtest-tasks" className={button}>回测任务池</Link>} />
    <nav aria-label="表现分类" className="flex shrink-0 gap-5 border-b border-border px-4 sm:px-5">{(Object.keys(LABEL) as Tab[]).map(kind =>
      <button type="button" key={kind} aria-pressed={tab === kind} className={`border-b-2 px-1 py-2.5 text-sm ${tab === kind ? 'border-accent font-semibold text-accent' : 'border-transparent text-muted hover:text-foreground'}`}
        onClick={() => { setTab(kind); setDetail(null); setAssessMessage(''); setScanMessage('') }}>{LABEL[kind]}</button>)}</nav>
    {/* 工具栏里的下拉弹框（基准区间 / 列设置）要盖住下方 sticky 表头，这一层必须高于 thead 的 z-20。 */}
    <div className="relative z-40 flex shrink-0 flex-wrap items-center gap-x-3 gap-y-2 border-b border-border/60 px-4 py-2 text-xs text-muted sm:px-5">
      {tab !== 'candidate' && <>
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
          <fieldset className="absolute right-0 z-20 mt-1 w-44 space-y-2 rounded-btn border border-border bg-surface p-3 shadow-lg" aria-label="策略指标列">
            {COLS.strategy.map(([key, label]) => <label key={key} className="flex items-center gap-2">
              <input type="checkbox" className="accent-accent" checked={strategyCols.includes(key)} onChange={() => toggleColumn(key)} />{label}
            </label>)}
          </fieldset>
        </details>}
        <button type="button" className={button} disabled={loading || busy} onClick={() => { adjust({ page: 1 }); setSelected([]); setRevision(n => n + 1) }}><RefreshCw size={14} />刷新</button>
      </div>
    </div>
    {tab !== 'candidate' && (assessMessage || (tab === 'signal' && scanMessage)) && <p className="shrink-0 px-4 py-2 text-sm sm:px-5" role="status">{assessMessage || scanMessage}</p>}
    <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
      {loading && <p className="py-12 text-center text-sm text-muted" role="status">正在读取回测表现…</p>}
      {error && <p className="py-12 text-center text-sm text-danger" role="alert">{error}</p>}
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
          : visible.length === 0 ? <p className="py-12 text-center text-sm text-muted">没有符合筛选条件的{LABEL[tab]}。</p> : <>
          <div className="min-h-0 flex-1 overflow-auto">
            <table className="w-full table-fixed whitespace-nowrap text-left text-sm" aria-label={`${LABEL[tab]}回测表现`}>
              <colgroup>
                <col style={{ width: 144 }} />
                {cols.map(([key]) => <col key={key} style={{ width: tab === 'signal' ? SIGNAL_COL_WIDTH[key] ?? 96 : 104 }} />)}
                <col style={{ width: 104 }} />
                <col style={{ width: 68 }} />
                <col style={{ width: 160 }} />
              </colgroup>
              <thead className="sticky top-0 z-20 border-b border-border bg-elevated text-[11px] text-muted"><tr>
                <th scope="col" className="sticky left-0 z-30 bg-elevated px-3 py-2.5 font-medium">{LABEL[tab]}名称<FieldHint text={HINTS.name} /></th>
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
                  <button type="button" className="block max-w-36 truncate text-left font-medium hover:text-accent hover:underline sm:max-w-64" title={row.name} onClick={() => setDetail(row)}>{row.name}</button>
                  <span className="mt-0.5 block text-xs tabular-nums text-muted" title={stamp(row.created_at)}>#{row.version} · {row.timeframe === 'daily' ? '日线' : '分钟'}</span>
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
                </td>
                <td className="px-2"><Status value={row.research_status} /></td>
                <td className="px-2"><div className="flex items-center gap-1">
                  <button type="button" className={action} onClick={() => setDetail(row)} aria-label={`查看 ${row.name}`}>快看</button>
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
          {tab === 'strategy' && <div className="min-h-0 max-h-[38%] shrink-0 overflow-auto border-t border-border px-4 py-3 sm:px-5"><ResearchPlans revision={revision} /></div>}
          <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-t border-border px-4 py-2 text-xs text-muted sm:px-5">
            <span>共 {rows.length} 条 · 本页 {visible.length} 条</span>
            <div className="flex items-center gap-2"><button className={button} disabled={page === 1} onClick={() => adjust({ page: page - 1 })}><ChevronLeft size={14} />上一页</button>
            <span className="tabular-nums">{page} / {total}</span><button className={button} disabled={page === total} onClick={() => adjust({ page: page + 1 })}>下一页<ChevronRight size={14} /></button></div>
          </div>
        </>}
      </>}
    </div>
    <dialog ref={dialog} aria-label="回测表现快看" onClose={() => setDetail(null)} className="fixed inset-y-0 right-0 left-auto m-0 h-full max-h-none w-full max-w-lg overflow-y-auto border-l border-border bg-surface p-0 text-foreground shadow-xl backdrop:bg-black/40">
      <div className="sticky top-0 z-10 flex flex-wrap items-center gap-2 border-b border-border bg-surface px-4 py-2.5">
        <span className="mr-auto text-sm font-semibold">回测快看</span>
        <button className={button} disabled={index <= 0} onClick={() => setDetail(visible[index - 1])}>上一条</button>
        <button className={button} disabled={index < 0 || index + 1 >= visible.length} onClick={() => setDetail(visible[index + 1])}>下一条</button>
        <button className={button} aria-label="关闭快看" onClick={() => setDetail(null)}><X size={15} /></button>
      </div>
      <div className="p-4 sm:p-5">{detail && <VersionDetail key={`${detail.kind}/${detail.id}/${detail.version}`} kind={detail.kind} id={detail.id} initial={detail.version} />}</div>
    </dialog>
  </main>
}

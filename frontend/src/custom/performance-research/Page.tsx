import { useEffect, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { ArrowLeft, ChevronLeft, ChevronRight, Columns3, RefreshCw, X } from 'lucide-react'
import { PageHeader } from '@/components/PageHeader'
import { ResearchPlans } from './ResearchPlans'
import { CandidateReview, type Candidate } from './CandidateReview'

const ROOT = '/performance-research'
const API = `/api${ROOT}`
type Kind = 'signal' | 'strategy'
type Tab = Kind | 'candidate'
type Row = {
  kind: Kind; id: string; name: string; version: string; current: boolean; created_at: string
  timeframe: 'daily' | 'minute'; baseline_version: string | null
  research_only?: boolean; assessment_status: keyof typeof STATUS; assessment_reason: string; assessment_job_id: string | null; assessment_report_available?: boolean
  horizons?: Record<string, Record<string, number | null>> | null
  research_status: string; scan_job_id: string | null; can_scan: boolean; direction: number | null; metrics: Record<string, number | null> | null
}
type Catalog = { objects: Row[]; baseline_gap: string; candidates: Candidate[] }
const LABEL = { signal: '信号', strategy: '策略', candidate: '候选审核' }
const STATUS = { insufficient_data: '数据不足', manual_only: '仅支持手动', queued: '排队中', running: '运行中',
  cancelling: '正在取消', cancelled: '已取消', interrupted: '已中断', failed: '失败', succeeded: '已完成', passed: '达标', not_passed: '未达标', insufficient_samples: '样本不足' }
const statusLabel = (key: string) => STATUS[key as keyof typeof STATUS] ?? '未运行'
const COLS = {
  signal: [['corrected', '3 日校正超额'], ['hit_rate', '日均命中率'], ['valid_events', '有效事件数'], ['trigger_days', '触发日数']],
  strategy: [['avg_return', '平均交易收益'], ['median_return', '中位数收益'], ['win_rate', '胜率'], ['profit_factor', '盈亏比'], ['n_trades', '有效交易数'], ['n_days', '有效交易日'], ['avg_duration', '平均持有天数']],
}
const PCT = new Set(['corrected', 'hit_rate', 'avg_return', 'median_return', 'win_rate'])
const RETURNS = new Set(['corrected', 'avg_return', 'median_return'])
const EXTRA_STRATEGY_COLS = ['n_days', 'avg_duration']
const COLUMN_KEY = 'performance-research:strategy-columns'
const size = 20
const manual = (kind: Kind) => kind === 'signal' ? '/signal-review' : '/backtest?tab=strategy'
const path = (kind: Kind, id: string, version: string) => `${ROOT}/detail?${new URLSearchParams({ kind, id, version })}`
const stamp = (date: string) => new Date(date).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai' })
const button = 'inline-flex items-center justify-center gap-1.5 rounded-btn border border-border px-2.5 py-1.5 text-xs hover:bg-elevated focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent disabled:opacity-40'
const select = 'rounded-btn border border-border bg-background px-2 py-1.5 text-xs text-foreground'
const action = 'text-xs text-accent hover:underline disabled:opacity-40'
const direction = (row: Row) => row.direction ? (row.direction > 0 ? '预期跑赢' : '预期跑输') : '—'

function Status({ value, prefix }: { value: string; prefix?: string }) {
  const dot = ['passed', 'succeeded'].includes(value) ? 'bg-bear'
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
  outside_window: '到期日超出验证窗口', missing_entry: '缺少次日有效开盘价', missing_valuation: '缺少到期估值',
  invalid_return: '收益不可计算', low_pool_coverage: '当日基准覆盖率不足',
}
type TriggerEvent = { symbol: string; date: string; return: number | null; benchmark: number | null; excess: number | null; reason: string | null }

function SignalEvents({ jobId }: { jobId: string }) {
  const [page, setPage] = useState(0)
  const { data, loading, error } = useRead<{ available: boolean; total: number; events: TriggerEvent[] }>(
    `${API}/signal-events/${encodeURIComponent(jobId)}?offset=${page * EVENT_PAGE_SIZE}&limit=${EVENT_PAGE_SIZE}`,
  )
  const pct = (metric: number | null) => metric == null ? '—' : `${(metric * 100).toFixed(2)}%`
  return <div className="space-y-2 text-sm">
    <p className="text-muted">验证窗口内合资格的触发，按 3 个交易日展示；超额为未校正方向的原始超额。</p>
    {loading ? <p role="status">正在读取明细…</p> : error ? <p role="alert">{error}</p> : !data?.available
      ? <p>此初检报告没有保存逐条触发明细。</p> : data.total === 0 ? <p>验证窗口内没有合资格的触发。</p> : <>
        <div className="overflow-x-auto"><table className="w-full text-left">
          <thead><tr>{['股票', '触发日', '计入状态', '收益', '基准', '超额'].map(label => <th key={label} scope="col">{label}</th>)}</tr></thead>
          <tbody>{data.events.map(event => <tr key={`${event.symbol}/${event.date}`} className="border-t border-border">
            <th scope="row">{event.symbol}</th><td>{event.date}</td>
            <td>{event.reason ? `未计入：${eventReasons[event.reason] ?? '数据不足'}` : '已计入'}</td>
            <td>{pct(event.return)}</td><td>{pct(event.benchmark)}</td><td>{pct(event.excess)}</td>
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
    {kind === 'signal' && <p className="text-sm">相对基准方向：{direction(row)}</p>}
    {row.scan_job_id && <p>扫参：{statusLabel(row.research_status)} {row.research_status === 'succeeded' &&
      <a className="text-accent underline" href={`/api/backtest-jobs/${encodeURIComponent(row.scan_job_id)}/result`}>查看独立复核结果</a>}</p>}
    <h3 className="font-medium">{kind === 'signal' ? '信号预测表现' : '全量独立执行表现（非账户净值）'}</h3>
    <dl className="grid grid-cols-2 gap-3 sm:grid-cols-3">{COLS[kind].map(([k, label]) => <div key={k}><dt className="text-muted">{label}</dt><dd>{value(row, k)}</dd></div>)}</dl>
    {kind === 'signal' && row.horizons && <div className="overflow-x-auto text-sm">
      <table className="w-full text-left">
        <caption className="text-left font-medium">验证窗口表现（3 日主指标，1 / 5 日旁证）</caption>
        <thead><tr>{['周期', '原始收益', '等权基准', '原始超额', '方向校正超额', '估值与基准覆盖', '有效事件'].map(label => <th key={label} scope="col">{label}</th>)}</tr></thead>
        <tbody>{['1', '3', '5'].map(horizon => {
          const metrics = row.horizons?.[horizon]
          const pct = (key: string) => metrics?.[key] == null ? '—' : `${(Number(metrics[key]) * 100).toFixed(2)}%`
          return <tr key={horizon} className="border-t border-border"><th scope="row">{horizon} 日</th>
            <td>{pct('return')}</td><td>{pct('benchmark')}</td><td>{pct('excess')}</td>
            <td>{pct('corrected')}</td><td>{pct('coverage')}</td><td>{metrics?.valid_events ?? '—'}</td>
          </tr>
        })}</tbody>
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

const defaults = { period: 'daily', status: 'all', order: 'new', page: 1 }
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
  const [busy, setBusy] = useState(false)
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
  const filter = settings[tab === 'candidate' ? 'signal' : tab]
  function adjust(changes: Partial<typeof defaults>) {
    if (tab !== 'candidate') setSettings(prev => ({ ...prev, [tab]: { ...prev[tab], ...changes } }))
  }
  const rows = (data?.objects ?? []).filter(r => r.kind === tab && (filter.period === 'all' || filter.period === r.timeframe)
    && (filter.status === 'all' || filter.status === r.assessment_status))
  if (filter.order === 'old') rows.reverse()
  const total = Math.max(1, Math.ceil(rows.length / size))
  const page = Math.min(total, filter.page)
  const visible = rows.slice((page - 1) * size, page * size)
  const index = visible.findIndex(row => row.id === detail?.id)
  const cols = tab === 'candidate' ? [] : COLS[tab].filter(([key]) => tab === 'signal' || strategyCols.includes(key))
  useEffect(() => {
    if (detail && !dialog.current?.open) dialog.current?.showModal()
    if (!detail && dialog.current?.open) dialog.current.close()
  }, [detail])
  return <main className="min-w-0">
    <PageHeader title="回测表现" subtitle="信号 / 策略 / 候选" right={<Link to="/backtest-tasks" className={button}>回测任务池</Link>} />
    <nav aria-label="表现分类" className="flex gap-5 border-b border-border px-4 sm:px-5">{(Object.keys(LABEL) as Tab[]).map(kind =>
      <button type="button" key={kind} aria-pressed={tab === kind} className={`border-b-2 px-1 py-2.5 text-sm ${tab === kind ? 'border-accent font-semibold text-accent' : 'border-transparent text-muted hover:text-foreground'}`}
        onClick={() => { setTab(kind); setDetail(null) }}>{LABEL[kind]}</button>)}</nav>
    <div className="flex flex-wrap items-center gap-x-3 gap-y-2 border-b border-border/60 px-4 py-2 text-xs text-muted sm:px-5">
      {tab !== 'candidate' && <>
        <label className="flex items-center gap-1.5">周期<select className={select} value={filter.period} onChange={e => adjust({ period: e.target.value, page: 1 })}>
          <option value="daily">日线</option><option value="minute">分钟</option><option value="all">全部</option>
        </select></label>
        <label className="flex items-center gap-1.5">初检状态<select className={select} value={filter.status} onChange={e => adjust({ status: e.target.value, page: 1 })}>
          <option value="all">全部</option>{Object.entries(STATUS).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select></label>
        <label className="flex items-center gap-1.5">排序<select className={select} value={filter.order} onChange={e => adjust({ order: e.target.value, page: 1 })}>
          <option value="new">版本最新优先</option><option value="old">版本最早优先</option>
        </select></label>
      </>}
      <div className="ml-auto flex flex-wrap items-center gap-2 text-foreground">
        {tab === 'signal' && selected.length > 0 && <button className={button} disabled={busy || loading} onClick={() => void confirmScans(selected)}>
          确认所选扫参（{selected.length}）</button>}
        {tab === 'strategy' && <details className="relative">
          <summary className={`${button} cursor-pointer list-none [&::-webkit-details-marker]:hidden`}><Columns3 size={14} />列设置</summary>
          <fieldset className="absolute right-0 z-20 mt-1 w-44 space-y-2 rounded-btn border border-border bg-background p-3 shadow-lg" aria-label="策略指标列">
            {COLS.strategy.map(([key, label]) => <label key={key} className="flex items-center gap-2">
              <input type="checkbox" className="accent-accent" checked={strategyCols.includes(key)} onChange={() => toggleColumn(key)} />{label}
            </label>)}
          </fieldset>
        </details>}
        <button type="button" className={button} disabled={loading || busy} onClick={() => { adjust({ page: 1 }); setSelected([]); setRevision(n => n + 1) }}><RefreshCw size={14} />刷新</button>
      </div>
    </div>
    {tab === 'signal' && scanMessage && <p className="px-5 py-2 text-sm" role="status">{scanMessage}</p>}
    {loading && <p className="px-5 py-12 text-center text-sm text-muted" role="status">正在读取回测表现…</p>}
    {error && <p className="px-5 py-12 text-center text-sm text-danger" role="alert">{error}</p>}
    {data && <>
      {data.baseline_gap && <p className="border-b border-border/60 px-4 py-2 text-xs leading-relaxed text-muted sm:px-5">{data.baseline_gap}</p>}
      {tab === 'candidate' ? <div className="p-4 sm:px-5"><CandidateReview candidates={data.candidates} refresh={() => setRevision(n => n + 1)} /></div>
        : visible.length === 0 ? <p className="px-5 py-12 text-center text-sm text-muted">没有符合筛选条件的{LABEL[tab]}。</p> : <>
        <div className="overflow-x-auto border-b border-border"><table className="w-full whitespace-nowrap text-left text-sm" aria-label={`${LABEL[tab]}回测表现`}>
          <thead className="bg-elevated/50 text-xs text-muted"><tr>
            <th scope="col" className="sticky left-0 z-10 bg-background px-4 py-2.5 font-medium sm:px-5">{LABEL[tab]}名称</th>
            {tab === 'signal' && <th scope="col" className="px-3 py-2.5 font-medium">相对基准方向</th>}
            {cols.map(([key, label]) => <th scope="col" className="px-3 py-2.5 text-right font-medium" key={key}>{label}</th>)}
            {['初检状态', '深研状态', '操作'].map(label => <th className="px-3 py-2.5 font-medium" key={label} scope="col">{label}</th>)}
          </tr></thead>
          <tbody className="divide-y divide-border/60">{visible.map(row => <tr className="group hover:bg-elevated/50" key={row.id}>
            <th className="sticky left-0 z-10 bg-background px-4 py-2 font-normal sm:px-5" scope="row">
              <button type="button" className="block max-w-36 truncate text-left font-medium hover:text-accent hover:underline sm:max-w-64" title={row.name} onClick={() => setDetail(row)}>{row.name}</button>
              <span className="mt-0.5 block text-xs tabular-nums text-muted" title={stamp(row.created_at)}>#{row.version} · {row.timeframe === 'daily' ? '日线' : '分钟'}</span>
            </th>
            {tab === 'signal' && <td className={`px-3 text-xs ${row.direction ? 'text-accent' : 'text-muted'}`}>{direction(row)}</td>}
            {cols.map(([key]) => {
              const metric = row.metrics?.[key]
              const color = metric != null && RETURNS.has(key) ? metric > 0 ? 'text-bull' : metric < 0 ? 'text-bear' : '' : ''
              return <td className={`px-3 text-right tabular-nums ${color}`} key={key}>{value(row, key)}</td>
            })}
            <td className="px-3"><Status value={row.assessment_status} prefix={row.research_only ? '研究 · ' : undefined} /></td>
            <td className="px-3"><Status value={row.research_status} /></td>
            <td className="px-3"><div className="flex items-center gap-2">
              <button type="button" className={action} onClick={() => setDetail(row)} aria-label={`查看 ${row.name}`}>快看</button>
              {row.can_scan && <>
                <input type="checkbox" className="accent-accent" aria-label={`选择 ${row.name} 扫参`} checked={selected.includes(row.version)}
                  disabled={busy || (selected.length >= 20 && !selected.includes(row.version))}
                  onChange={event => setSelected(prev => event.target.checked ? [...prev, row.version] : prev.filter(v => v !== row.version))} />
                <button type="button" className={action} disabled={busy} onClick={() => void confirmScans([row.version])}>确认扫参</button>
              </>}
            </div></td>
          </tr>)}</tbody>
        </table></div>
        <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-2 text-xs text-muted sm:px-5">
          <span>共 {rows.length} 条</span>
          <div className="flex items-center gap-2"><button className={button} disabled={page === 1} onClick={() => adjust({ page: page - 1 })}><ChevronLeft size={14} />上一页</button>
          <span className="tabular-nums">{page} / {total}</span><button className={button} disabled={page === total} onClick={() => adjust({ page: page + 1 })}>下一页<ChevronRight size={14} /></button></div>
        </div>
      </>}
    </>}
    {tab === 'strategy' && <div className="px-4 py-3 sm:px-5"><ResearchPlans revision={revision} /></div>}
    <dialog ref={dialog} aria-label="回测表现快看" onClose={() => setDetail(null)} className="fixed inset-y-0 right-0 left-auto m-0 h-full max-h-none w-full max-w-lg overflow-y-auto border-l border-border bg-background p-0 text-foreground shadow-xl backdrop:bg-black/40">
      <div className="sticky top-0 z-10 flex flex-wrap items-center gap-2 border-b border-border bg-background px-4 py-2.5">
        <span className="mr-auto text-sm font-semibold">回测快看</span>
        <button className={button} disabled={index <= 0} onClick={() => setDetail(visible[index - 1])}>上一条</button>
        <button className={button} disabled={index < 0 || index + 1 >= visible.length} onClick={() => setDetail(visible[index + 1])}>下一条</button>
        <button className={button} aria-label="关闭快看" onClick={() => setDetail(null)}><X size={15} /></button>
      </div>
      <div className="p-4 sm:p-5">{detail && <VersionDetail key={`${detail.kind}/${detail.id}/${detail.version}`} kind={detail.kind} id={detail.id} initial={detail.version} />}</div>
    </dialog>
  </main>
}

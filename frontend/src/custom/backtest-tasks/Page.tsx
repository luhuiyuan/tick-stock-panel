import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { ResearchTasksView } from '@/pages/research/ResearchTasksView'
import {
  Activity, AlertTriangle, ArrowUpRight, Ban, CalendarRange, CheckCircle2,
  Clock3, Loader2, Play, RefreshCw, RotateCcw, Search, Trash2, XCircle,
} from 'lucide-react'
import { PageHeader } from '@/components/PageHeader'
import { cn } from '@/lib/cn'
import { fmtPct } from '@/lib/format'
import {
  backtestJobs, JOB_KIND_LABEL, JOB_STATUS_LABEL,
  type BacktestExecutor, type BacktestJobKind, type BacktestJobStats, type BacktestJobSummary,
} from '@/lib/backtestJobs'
import { workerApi } from '@/lib/worker'

const TABS: { kind: BacktestJobKind; label: string }[] = [
  { kind: 'strategy', label: '策略回测' },
  { kind: 'robust_optimize', label: '稳健优化' },
  { kind: 'walkforward', label: '滚动检验' },
  { kind: 'signal_assessment', label: '信号初检' },
  { kind: 'signal_scan', label: '信号扫参' },
]

const STATUS_ORDER = ['queued', 'running', 'cancelling', 'succeeded', 'failed', 'cancelled', 'interrupted']

const SIGNAL_OUTCOME_LABEL: Record<string, string> = {
  ok: '已完成',
  passed: '达标',
  not_passed: '未达标',
  insufficient_data: '数据不足',
  insufficient_samples: '样本不足',
}

const PAGE_SIZE_OPTIONS = [20, 50, 100]

function statusTone(status: string): string {
  if (status === 'succeeded') return 'text-pos bg-pos/10 border-pos/30'
  if (status === 'running' || status === 'queued' || status === 'cancelling') return 'text-accent bg-accent/10 border-accent/30'
  if (status === 'failed' || status === 'interrupted') return 'text-danger bg-danger/10 border-danger/30'
  return 'text-muted bg-elevated border-border'
}

function StatusBadge({ status }: { status: string }) {
  const Icon = status === 'succeeded' ? CheckCircle2
    : status === 'failed' || status === 'interrupted' ? AlertTriangle
      : status === 'cancelled' ? Ban
        : status === 'running' || status === 'queued' || status === 'cancelling' ? Loader2
          : Clock3
  return (
    <span className={cn('inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-xs', statusTone(status))}>
      <Icon className={cn('size-3', (status === 'running' || status === 'queued' || status === 'cancelling') && 'animate-spin')} />
      {JOB_STATUS_LABEL[status] ?? status}
    </span>
  )
}

function resultUrl(job: BacktestJobSummary): string {
  if (job.kind === 'signal_assessment' || job.kind === 'signal_scan') return `/api/backtest-jobs/${encodeURIComponent(job.job_id)}/result`
  if (job.kind === 'strategy' || job.kind === 'mcp_research') return `/backtest?tab=strategy&job_id=${encodeURIComponent(job.job_id)}`
  if (job.kind === 'robust_optimize') return `/backtest?tab=robustness&vmode=sensitivity&job_id=${encodeURIComponent(job.job_id)}`
  return `/backtest?tab=robustness&vmode=walkforward&job_id=${encodeURIComponent(job.job_id)}`
}

function fmtMetric(job: BacktestJobSummary): string {
  const m = (job.metrics ?? {}) as Record<string, any>
  if (job.kind === 'signal_scan') {
    if (typeof m.variants === 'number') return `${m.variants} 项复核变体`
    return '—'
  }
  if (job.kind === 'signal_assessment') {
    const outcome = SIGNAL_OUTCOME_LABEL[String(m.outcome)] ?? String(m.outcome ?? '')
    const primary = m.primary as Record<string, any> | null | undefined
    if (primary && typeof primary.mean === 'number') {
      const parts = [outcome]
      parts.push(`3日均涨跌 ${fmtPct(primary.mean)}`)
      if (typeof primary.up_share === 'number') parts.push(`上涨 ${(primary.up_share * 100).toFixed(1)}%`)
      if (typeof primary.eligible_events === 'number') parts.push(`${primary.eligible_events} 事件`)
      return parts.filter(Boolean).join(' · ')
    }
    return outcome || '—'
  }
  if (job.kind === 'strategy' || job.kind === 'mcp_research') {
    const parts: string[] = []
    if (typeof m.total_return === 'number') parts.push(`收益 ${fmtPct(m.total_return)}`)
    else if (typeof m.avg_return === 'number') parts.push(`均收益 ${fmtPct(m.avg_return)}`)
    if (typeof m.sharpe === 'number') parts.push(`夏普 ${m.sharpe.toFixed(2)}`)
    if (typeof m.win_rate === 'number') parts.push(`胜率 ${(m.win_rate * 100).toFixed(1)}%`)
    if (typeof m.max_drawdown === 'number') parts.push(`回撤 ${fmtPct(m.max_drawdown)}`)
    if (typeof m.n_trades === 'number') parts.push(`${m.n_trades} 笔`)
    return parts.join(' · ') || '—'
  }
  if (job.kind === 'robust_optimize') {
    const parts: string[] = []
    if (typeof m.best_score === 'number') parts.push(`稳健分 ${m.best_score.toFixed(3)}`)
    if (typeof m.n_combinations === 'number') parts.push(`${m.n_combinations} 组`)
    return parts.join(' · ') || '—'
  }
  if (typeof m.best_score === 'number') return `稳健分 ${m.best_score.toFixed(3)}`
  return '—'
}

function fmtParamValue(value: any): string {
  if (value == null) return 'null'
  if (typeof value === 'object') return JSON.stringify(value)
  return String(value)
}

function fmtParamObject(params: Record<string, any>): string {
  return Object.entries(params).map(([key, value]) => `${key}=${fmtParamValue(value)}`).join(', ')
}

function parameterSummary(job: BacktestJobSummary): { text: string; title: string } | null {
  const summary = job.parameter_summary
  if (!summary) return null
  const parts: string[] = []
  const titleParts: string[] = []
  if (summary.params) {
    parts.push(`参数 ${fmtParamObject(summary.params)}`)
    titleParts.push(`参数：${fmtParamObject(summary.params)}`)
  } else if (job.kind === 'mcp_research') {
    parts.push('默认参数')
    titleParts.push('默认参数（未覆盖策略默认值）')
  }
  if (summary.overrides) {
    parts.push(`覆盖 ${fmtParamObject(summary.overrides)}`)
    titleParts.push(`覆盖参数：${fmtParamObject(summary.overrides)}`)
  }
  if (!parts.length) return null
  return { text: parts.join(' · '), title: titleParts.join('\n') }
}

function fmtTime(value?: string | null): string {
  if (!value) return '—'
  const d = new Date(value)
  return Number.isNaN(d.getTime()) ? value : d.toLocaleString()
}

function fmtDuration(ms: number | null): string {
  if (ms == null) return '—'
  if (ms < 1000) return `${ms}ms`
  if (ms < 60000) return `${(ms / 1000).toFixed(1)}s`
  return `${(ms / 60000).toFixed(1)}min`
}

export function BacktestTasks() {
  const [params] = useSearchParams()
  const [runtime, setRuntime] = useState<{ mode: 'cloud' | 'worker'; cloud_url: string; sharecode: string } | null>(null)
  useEffect(() => {
    let alive = true
    workerApi.runtime().then((r) => { if (alive) setRuntime({ mode: r.mode, cloud_url: r.cloud_url, sharecode: r.sharecode || '' }) }).catch(() => {
      if (alive) setRuntime({ mode: 'cloud', cloud_url: '', sharecode: '' })
    })
    return () => { alive = false }
  }, [])
  if (params.get('view') === 'research') return <ResearchTasksView />
  if (!runtime) return <div className="py-12 text-center text-xs text-muted">加载中…</div>
  if (runtime.mode === 'worker') return <WorkerTasksView cloudUrl={runtime.cloud_url} sharecode={runtime.sharecode} />
  return <><Link className="inline-block px-3 pt-2 text-sm text-accent" to="/backtest-tasks?view=research">研究任务</Link><LegacyBacktestTasks /></>
}

function WorkerTasksView({ cloudUrl, sharecode }: { cloudUrl: string; sharecode: string }) {
  const [status, setStatus] = useState('')
  const [jobs, setJobs] = useState<BacktestJobSummary[]>([])
  const [total, setTotal] = useState(0)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const data = await workerApi.localTasks(200, 0)
      setJobs(data.jobs as BacktestJobSummary[])
      setTotal(data.total)
    } catch (err) {
      setError(String(err))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
    const timer = window.setInterval(() => { void load() }, 5000)
    return () => window.clearInterval(timer)
  }, [load])

  const shown = status ? jobs.filter((j) => j.status === status) : jobs
  return (
    <>
      <PageHeader title="本机领取的任务" subtitle="worker 模式只读视图；任务来自云端队列，结果与操作请到云端查看。" className="pl-14 md:pl-5" />
      <div className="px-4 py-4 sm:px-8">
        <div className="mb-3 flex flex-wrap items-center gap-2">
          <span className="rounded-full border border-accent/30 bg-accent/10 px-2 py-0.5 text-xs text-accent">仅策略回测</span>
          <select aria-label="任务状态" value={status} onChange={(e) => setStatus(e.target.value)} className="rounded-input border border-border bg-surface px-2 py-1.5 text-xs">
            <option value="">全部状态</option>
            {STATUS_ORDER.map((s) => <option key={s} value={s}>{JOB_STATUS_LABEL[s] ?? s}</option>)}
          </select>
          <button onClick={() => void load()} className="inline-flex items-center gap-1 rounded-btn border border-border px-2 py-1.5 text-xs text-secondary"><RefreshCw className={cn('size-3', loading && 'animate-spin')} />刷新</button>
          <span className="text-xs text-muted">共 {total} 条</span>
        </div>
        {error && <div className="mb-3 rounded-btn border border-danger/30 bg-danger/10 px-3 py-2 text-xs text-danger">{error}</div>}
        <div className="overflow-x-auto rounded-card border border-border bg-surface">
          <table className="w-full min-w-[900px] text-left text-xs">
            <thead className="text-muted">
              <tr className="border-b border-border">
                <th className="px-3 py-2">任务</th><th className="px-3 py-2">状态</th><th className="px-3 py-2">策略 / 区间</th><th className="px-3 py-2">指标</th><th className="px-3 py-2">开始 / 结束</th><th className="px-3 py-2">错误</th><th className="px-3 py-2">结果</th>
              </tr>
            </thead>
            <tbody>
              {shown.map((job) => (
                <tr key={job.job_id} className="border-b border-border/50 align-top">
                  <td className="px-3 py-2"><div className="font-medium text-foreground">{job.name || job.strategy_id || '策略回测'}</div><div className="font-mono text-muted">{job.job_id}</div></td>
                  <td className="px-3 py-2"><StatusBadge status={job.status} />{job.progress_count > 0 && <div className="mt-1 text-muted">进度 {job.progress_count} 条</div>}</td>
                  <td className="px-3 py-2"><div>{job.strategy_id || '—'}</div><div className="text-muted">{job.start || '—'} ~ {job.end || '—'}</div></td>
                  <td className="max-w-[260px] px-3 py-2">{fmtMetric(job)}</td>
                  <td className="px-3 py-2 text-muted"><div>{fmtTime(job.started_at)}</div><div>{fmtTime(job.finished_at)}</div></td>
                  <td className="max-w-[220px] px-3 py-2 text-danger">{job.error || '—'}</td>
                  <td className="px-3 py-2">{job.status === 'succeeded' && cloudUrl ? <a className="text-accent hover:underline" href={`${cloudUrl}/backtest?tab=strategy&job_id=${encodeURIComponent(job.job_id)}${sharecode ? `&sharecode=${encodeURIComponent(sharecode)}` : ''}`} target="_blank" rel="noreferrer">云端查看</a> : '—'}</td>
                </tr>
              ))}
              {!shown.length && !loading && <tr><td colSpan={7} className="px-3 py-10 text-center text-muted">暂无本机领取的任务</td></tr>}
            </tbody>
          </table>
        </div>
      </div>
    </>
  )
}

function statTone(status: string, active: boolean): string {
  if (active) return 'border-accent/60 bg-accent/15 text-foreground'
  if (status === 'succeeded') return 'border-pos/30 bg-pos/5 text-pos'
  if (status === 'failed' || status === 'interrupted') return 'border-danger/30 bg-danger/5 text-danger'
  if (status === 'running' || status === 'queued' || status === 'cancelling') return 'border-accent/30 bg-accent/5 text-accent'
  return 'border-border bg-base text-muted'
}

function ExecutorCell({ executor }: { executor?: BacktestExecutor | null }) {
  if (!executor) return <span className="text-xs text-muted">—</span>
  if (executor.type === 'local') return <span className="text-xs text-secondary">本机</span>
  if (executor.type === 'pending') return <span className="text-xs text-muted">等待 Worker</span>
  const details = [
    executor.worker_name || 'worker',
    executor.platform,
    executor.online ? '在线' : '离线',
    executor.worker_id ? `节点 ${executor.worker_id}` : '',
    executor.machine_fingerprint ? `机器 ${executor.machine_fingerprint}` : '',
    executor.data_revision ? `数据版本 ${executor.data_revision}` : '',
    executor.claimed_at
      ? `领取 ${new Date(executor.claimed_at).toLocaleString('zh-CN', { hour12: false })}`
      : '',
  ].filter(Boolean).join('\n')
  return (
    <div className="min-w-0" title={details}>
      <div className="flex items-center gap-1 text-xs text-secondary">
        <span className={cn('size-1.5 shrink-0 rounded-full', executor.online ? 'bg-pos' : 'bg-muted')} />
        <span className="truncate">{executor.worker_name || 'worker'}</span>
      </div>
      <div className="truncate font-mono text-[10px] text-muted">
        #{executor.worker_id ? executor.worker_id.slice(0, 8) : '—'}
        {executor.machine_fingerprint ? ` · ${executor.machine_fingerprint}` : ''}
      </div>
    </div>
  )
}

function LegacyBacktestTasks() {
  const [kind, setKind] = useState<BacktestJobKind>('strategy')
  const [status, setStatus] = useState('')
  // 每个 tab 各自记住搜索词，切换 tab 只显示该 tab 的内容，不串味。
  const [searchByKind, setSearchByKind] = useState<Partial<Record<BacktestJobKind, string>>>({})
  const [dateFrom, setDateFrom] = useState('')
  const [dateTo, setDateTo] = useState('')
  const [jobs, setJobs] = useState<BacktestJobSummary[]>([])
  const [total, setTotal] = useState(0)
  const [stats, setStats] = useState<BacktestJobStats | null>(null)
  const [page, setPage] = useState(0)
  const [pageSize, setPageSize] = useState(50)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const [batchBusy, setBatchBusy] = useState<'cancel' | 'delete' | null>(null)
  const selectAllRef = useRef<HTMLInputElement>(null)

  const strategy = searchByKind[kind] ?? ''
  const setStrategy = useCallback((value: string) => {
    setSearchByKind(prev => ({ ...prev, [kind]: value }))
  }, [kind])

  useEffect(() => {
    setSelected(new Set())
  }, [kind, status, strategy, dateFrom, dateTo, page, pageSize])

  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const data = await backtestJobs.list({
        kind, status: status || undefined, strategy: strategy || undefined,
        date_from: dateFrom || undefined, date_to: dateTo || undefined,
        limit: pageSize, offset: page * pageSize,
      })
      setJobs(data.jobs)
      setTotal(data.total ?? data.jobs.length)
      setStats(data.stats ?? null)
      setSelected(prev => {
        if (!prev.size) return prev
        const visible = new Set(data.jobs.map(j => j.job_id))
        const next = new Set([...prev].filter(id => visible.has(id)))
        return next.size === prev.size ? prev : next
      })
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setLoading(false)
    }
  }, [kind, status, strategy, dateFrom, dateTo, page, pageSize])

  useEffect(() => {
    void load()
    const timer = setInterval(() => void load(), 3000)
    return () => clearInterval(timer)
  }, [load])

  // 删除/筛选后当前页可能越界，回退到最后一页。
  useEffect(() => {
    const maxPage = Math.max(0, Math.ceil(total / pageSize) - 1)
    if (page > maxPage) setPage(maxPage)
  }, [total, pageSize, page])

  const act = async (jobId: string, action: 'cancel' | 'retry' | 'delete') => {
    setBusy(jobId + action)
    setNotice(null)
    try {
      if (action === 'cancel') await backtestJobs.cancel(jobId)
      else if (action === 'retry') await backtestJobs.retry(jobId)
      else await backtestJobs.delete(jobId)
      await load()
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setBusy(null)
    }
  }

  const isActive = (j: BacktestJobSummary) => ['queued', 'running', 'cancelling'].includes(j.status)
  const canCancel = (j: BacktestJobSummary) => j.status === 'queued' || j.status === 'running'
  const canDelete = (j: BacktestJobSummary) => !isActive(j) && (!j.research || j.kind === 'mcp_research')
  const selectableJobs = jobs.filter(j => canCancel(j) || canDelete(j))
  const selectedJobs = jobs.filter(j => selected.has(j.job_id))
  const cancelableCount = selectedJobs.filter(canCancel).length
  const deletableCount = selectedJobs.filter(canDelete).length
  const allSelected = selectableJobs.length > 0 && selectableJobs.every(j => selected.has(j.job_id))
  const someSelected = selectableJobs.some(j => selected.has(j.job_id))

  useEffect(() => {
    if (selectAllRef.current) selectAllRef.current.indeterminate = someSelected && !allSelected
  }, [someSelected, allSelected])

  const toggleAll = () => {
    setSelected(allSelected ? new Set() : new Set(selectableJobs.map(j => j.job_id)))
  }
  const toggleOne = (jobId: string) => {
    setSelected(prev => {
      const next = new Set(prev)
      if (next.has(jobId)) next.delete(jobId)
      else next.add(jobId)
      return next
    })
  }

  const runBatch = async (action: 'cancel' | 'delete') => {
    const targets = selectedJobs.filter(action === 'cancel' ? canCancel : canDelete).map(j => j.job_id)
    if (!targets.length) return
    const verb = action === 'cancel' ? '取消' : '删除'
    if (action === 'delete' && !window.confirm(`确定删除选中的 ${targets.length} 个任务？删除后任务与结果存档不可恢复。`)) return
    setBatchBusy(action)
    setError(null)
    setNotice(null)
    try {
      const resp = action === 'cancel'
        ? await backtestJobs.batchCancel(targets)
        : await backtestJobs.batchDelete(targets)
      const failed = resp.results.filter(r => !r.ok)
      const okIds = new Set(resp.results.filter(r => r.ok).map(r => r.job_id))
      setSelected(prev => new Set([...prev].filter(id => !okIds.has(id))))
      if (failed.length) {
        const detail = failed.slice(0, 3)
          .map(r => `${r.job_id.slice(0, 10)}：${r.message ?? '失败'}`)
          .join('；')
        setError(`批量${verb}完成 ${resp.succeeded} 个，失败 ${resp.failed} 个：${detail}${failed.length > 3 ? ' …' : ''}`)
      } else {
        setNotice(`已${verb} ${resp.succeeded} 个任务`)
      }
      await load()
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setBatchBusy(null)
    }
  }

  const totalPages = Math.max(1, Math.ceil(total / pageSize))
  const isSignalKind = kind === 'signal_assessment' || kind === 'signal_scan'

  return (
    <div className="flex h-full min-h-0 flex-col bg-base">
      <PageHeader
        title="回测任务池"
        subtitle="提交即返回，后台排队执行；结果落盘可随时回放"
        className="flex-wrap gap-y-2 px-3 lg:px-5"
        right={
          <button
            onClick={() => void load()}
            className="inline-flex min-h-9 items-center gap-1.5 rounded-btn border border-border bg-surface px-3 text-sm text-secondary hover:text-accent"
          >
            <RefreshCw className={cn('size-4', loading && 'animate-spin')} /> 刷新
          </button>
        }
      />

      <main className="flex min-h-0 flex-1 flex-col gap-3 overflow-hidden p-3 lg:p-4">
        {/* 类型 tab */}
        <div className="inline-flex shrink-0 rounded-btn border border-border bg-surface/80 p-0.5">
          {TABS.map(t => (
            <button
              key={t.kind}
              onClick={() => { setKind(t.kind); setPage(0) }}
              className={cn(
                'inline-flex items-center gap-1.5 rounded-[5px] px-3 py-1.5 text-xs font-medium transition-colors',
                kind === t.kind ? 'bg-accent text-white shadow-sm' : 'text-secondary hover:bg-elevated hover:text-foreground',
              )}
            >
              <Activity className="size-3.5" /> {t.label}
            </button>
          ))}
        </div>

        {/* 筛选栏 */}
        <div className="flex shrink-0 flex-wrap items-center gap-2 rounded-btn border border-border bg-surface p-2.5">
          <div className="relative">
            <Search className="pointer-events-none absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-muted" />
            <input
              value={strategy}
              onChange={e => { setStrategy(e.target.value); setPage(0) }}
              placeholder={isSignalKind ? '搜索信号名' : '搜索策略名'}
              className="h-9 w-44 rounded-btn border border-border bg-base pl-8 pr-2 text-sm placeholder:text-muted focus:border-accent focus:outline-none"
            />
          </div>
          <div className="flex items-center gap-1.5 text-xs text-secondary">
            <CalendarRange className="size-3.5" />
            <input type="date" value={dateFrom} onChange={e => { setDateFrom(e.target.value); setPage(0) }}
              className="h-9 rounded-btn border border-border bg-base px-2 text-sm focus:border-accent focus:outline-none" />
            <span>~</span>
            <input type="date" value={dateTo} onChange={e => { setDateTo(e.target.value); setPage(0) }}
              className="h-9 rounded-btn border border-border bg-base px-2 text-sm focus:border-accent focus:outline-none" />
          </div>
          <select value={status} onChange={e => { setStatus(e.target.value); setPage(0) }}
            className="h-9 rounded-btn border border-border bg-base px-2 text-sm focus:border-accent focus:outline-none">
            <option value="">全部状态</option>
            {STATUS_ORDER.map(s => <option key={s} value={s}>{JOB_STATUS_LABEL[s]}</option>)}
          </select>
          <button onClick={() => { setStrategy(''); setDateFrom(''); setDateTo(''); setStatus(''); setPage(0) }}
            className="h-9 rounded-btn border border-border bg-base px-3 text-sm text-secondary hover:text-accent">
            清除筛选
          </button>
          <span className="ml-auto text-xs text-muted">共 {total} 条 · 每 3 秒自动刷新</span>
        </div>

        {/* 状态统计：按当前 tab / 搜索 / 日期范围统计，不受状态筛选影响；点击可快捷筛选 */}
        <div className="flex shrink-0 flex-wrap items-center gap-2 rounded-btn border border-border bg-surface px-2.5 py-2 text-xs">
          <span className="text-muted">任务统计</span>
          {STATUS_ORDER.map(s => {
            const active = status === s
            const count = stats ? ((stats as unknown as Record<string, number>)[s] ?? 0) : 0
            return (
              <button
                key={s}
                type="button"
                onClick={() => { setStatus(active ? '' : s); setPage(0) }}
                title={active ? '点击取消状态筛选' : `只看${JOB_STATUS_LABEL[s] ?? s}`}
                className={cn(
                  'inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 transition-colors',
                  statTone(s, active),
                  !active && 'hover:border-accent/50',
                )}
              >
                <span>{JOB_STATUS_LABEL[s] ?? s}</span>
                <span className="font-semibold tabular-nums">{count}</span>
              </button>
            )
          })}
        </div>

        {selected.size > 0 && (
          <div className="flex shrink-0 flex-wrap items-center gap-2 rounded-btn border border-accent/30 bg-accent/5 px-3 py-2 text-xs">
            <span className="text-secondary">已选 <span className="font-semibold text-foreground">{selected.size}</span> 项</span>
            <button
              type="button"
              disabled={batchBusy !== null || cancelableCount === 0}
              onClick={() => void runBatch('cancel')}
              className="inline-flex items-center gap-1 rounded-btn border border-border bg-surface px-2.5 py-1.5 text-xs text-secondary hover:text-danger disabled:cursor-not-allowed disabled:opacity-40"
            >
              <XCircle className="size-3" /> 批量取消{cancelableCount > 0 ? ` (${cancelableCount})` : ''}
            </button>
            <button
              type="button"
              disabled={batchBusy !== null || deletableCount === 0}
              onClick={() => void runBatch('delete')}
              className="inline-flex items-center gap-1 rounded-btn border border-border bg-surface px-2.5 py-1.5 text-xs text-secondary hover:text-danger disabled:cursor-not-allowed disabled:opacity-40"
            >
              <Trash2 className="size-3" /> 批量删除{deletableCount > 0 ? ` (${deletableCount})` : ''}
            </button>
            <button
              type="button"
              disabled={batchBusy !== null}
              onClick={() => setSelected(new Set())}
              className="rounded-btn border border-border bg-surface px-2.5 py-1.5 text-xs text-secondary hover:text-accent disabled:opacity-40"
            >
              取消选择
            </button>
            {batchBusy && <Loader2 className="size-3.5 animate-spin text-accent" />}
          </div>
        )}

        {error && (
          <div className="shrink-0 rounded-btn border border-danger/30 bg-danger/5 px-3 py-2 text-sm text-danger">{error}</div>
        )}
        {notice && (
          <div className="shrink-0 rounded-btn border border-pos/30 bg-pos/5 px-3 py-2 text-sm text-pos">{notice}</div>
        )}

        {/* 任务表格：表头固定，仅表体滚动 */}
        <div className="min-h-0 flex-1 overflow-auto rounded-btn border border-border bg-surface">
          <table className="w-full table-fixed text-sm">
            <colgroup>
              <col className="w-[4%]" />
              <col className="w-[9%]" />
              <col className="w-[14%]" />
              <col className="w-[13%]" />
              <col className="w-[12%]" />
              <col className="w-[13%]" />
              <col className="w-[6%]" />
              <col className="w-[10%]" />
              <col className="w-[19%]" />
            </colgroup>
            <thead className="sticky top-0 z-10 border-b border-border bg-elevated text-left text-xs text-muted">
              <tr>
                <th className="px-3 py-2 font-medium">
                  <input
                    ref={selectAllRef}
                    type="checkbox"
                    aria-label="选择当前页可选任务"
                    checked={allSelected}
                    disabled={!selectableJobs.length}
                    onChange={toggleAll}
                    className="size-3.5 cursor-pointer disabled:cursor-not-allowed disabled:opacity-30"
                  />
                </th>
                <th className="px-3 py-2 font-medium">任务</th>
                <th className="px-3 py-2 font-medium">{isSignalKind ? '信号 / 区间' : '策略 / 区间'}</th>
                <th className="px-3 py-2 font-medium" title="排序：运行中 → 排队中 → 其它">状态</th>
                <th className="px-3 py-2 font-medium">执行 Worker</th>
                <th className="px-3 py-2 font-medium">指标</th>
                <th className="px-3 py-2 font-medium">耗时</th>
                <th className="px-3 py-2 font-medium">提交时间</th>
                <th className="px-3 py-2 text-right font-medium">操作</th>
              </tr>
            </thead>
            <tbody>
              {jobs.length === 0 && (
                <tr><td colSpan={9} className="px-3 py-10 text-center text-muted">
                  {loading ? '加载中…'
                    : strategy || status || dateFrom || dateTo
                      ? '没有符合条件的任务，试试调整关键词或筛选条件'
                      : '暂无任务，去回测页提交一个吧'}
                </td></tr>
              )}
              {jobs.map(job => (
                <tr key={job.job_id} className="border-b border-border/60 last:border-0 hover:bg-elevated/40">
                  <td className="px-3 py-2.5">
                    <input
                      type="checkbox"
                      aria-label={`选择任务 ${job.job_id}`}
                      checked={selected.has(job.job_id)}
                      disabled={!canCancel(job) && !canDelete(job)}
                      onChange={() => toggleOne(job.job_id)}
                      className="size-3.5 cursor-pointer disabled:cursor-not-allowed disabled:opacity-30"
                    />
                  </td>
                  <td className="px-3 py-2.5">
                    <div className="font-mono text-xs text-accent">{job.job_id.slice(0, 10)}{job.formal_assessment ? " · 正式初检" : job.kind === 'mcp_research' ? " · MCP 发起" : job.research && " · 研究"}</div>
                    <div className="text-[10px] text-muted">{JOB_KIND_LABEL[job.kind]}</div>
                  </td>
                  <td className="px-3 py-2.5">
                    <div className="truncate" title={job.strategy_id ?? job.name ?? ''}>
                      {job.name ?? job.strategy_id ?? '—'}
                    </div>
                    <div className="text-[10px] text-muted">{job.start ?? '…'} ~ {job.end ?? '…'}</div>
                    {(() => {
                      const info = parameterSummary(job)
                      return info ? (
                        <div className="mt-0.5 truncate text-[10px] text-accent/80" title={info.title}>
                          {info.text}
                        </div>
                      ) : null
                    })()}
                  </td>
                  <td className="px-3 py-2.5">
                    <StatusBadge status={job.status} />
                    {job.error && (
                      <div
                        className="mt-1 line-clamp-2 text-[10px] leading-snug text-danger/80"
                        title={job.error}
                      >
                        {job.error}
                      </div>
                    )}
                  </td>
                  <td className="px-3 py-2.5">
                    <ExecutorCell executor={job.executor} />
                  </td>
                  <td className="px-3 py-2.5 text-xs text-secondary" title={String((job.metrics as any)?.reason ?? '')}>
                    {fmtMetric(job)}
                  </td>
                  <td className="px-3 py-2.5 text-xs text-secondary">{fmtDuration(job.duration_ms)}</td>
                  <td className="px-3 py-2.5 text-xs text-muted">
                    {job.created_at ? new Date(job.created_at).toLocaleString('zh-CN', { hour12: false }) : '—'}
                  </td>
                  <td className="px-3 py-2.5">
                    <div className="flex items-center justify-end gap-1">
                      {job.status === 'succeeded' && job.has_result && (
                        <Link to={resultUrl(job)} reloadDocument={job.kind === 'signal_assessment' || job.kind === 'signal_scan'} title="查看结果"
                          className="inline-flex items-center gap-1 rounded-btn border border-accent/30 bg-accent/10 px-2 py-1 text-xs text-accent hover:bg-accent/20">
                          查看结果 <ArrowUpRight className="size-3" />
                        </Link>
                      )}
                      {isActive(job) && (
                        <button disabled={busy === job.job_id + 'cancel'} onClick={() => void act(job.job_id, 'cancel')}
                          title="取消" className="inline-flex items-center gap-1 rounded-btn border border-border px-2 py-1 text-xs text-secondary hover:text-danger disabled:opacity-50">
                          <XCircle className="size-3" /> 取消
                        </button>
                      )}
                      {!isActive(job) && (job.kind === 'mcp_research' || !job.research || !job.has_result) && (
                        <button disabled={busy === job.job_id + 'retry'} onClick={() => void act(job.job_id, 'retry')}
                          title="重跑" className="inline-flex items-center gap-1 rounded-btn border border-border px-2 py-1 text-xs text-secondary hover:text-accent disabled:opacity-50">
                          <RotateCcw className="size-3" /> 重跑
                        </button>
                      )}
                      {(!job.research || job.kind === 'mcp_research') && <button disabled={busy === job.job_id + 'delete'} onClick={() => void act(job.job_id, 'delete')}
                        title="删除" className="inline-flex items-center rounded-btn border border-border p-1 text-muted hover:text-danger disabled:opacity-50">
                        <Trash2 className="size-3" />
                      </button>}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>

        <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 rounded-btn border border-border bg-surface px-3 py-2 text-xs text-secondary">
          <div className="flex items-center gap-2">
            <span>共 {total} 条</span>
            <select
              value={pageSize}
              onChange={e => { setPageSize(Number(e.target.value)); setPage(0) }}
              className="h-8 rounded-btn border border-border bg-base px-2 text-xs focus:border-accent focus:outline-none"
            >
              {PAGE_SIZE_OPTIONS.map(n => <option key={n} value={n}>每页 {n} 条</option>)}
            </select>
          </div>
          <div className="flex items-center gap-1">
            <button
              disabled={page === 0}
              onClick={() => setPage(p => Math.max(0, p - 1))}
              className="rounded-btn border border-border px-2 py-1 text-xs disabled:opacity-40 hover:text-accent"
            >
              上一页
            </button>
            <span className="px-2 tabular-nums text-muted">{page + 1} / {totalPages}</span>
            <button
              disabled={page + 1 >= totalPages}
              onClick={() => setPage(p => p + 1)}
              className="rounded-btn border border-border px-2 py-1 text-xs disabled:opacity-40 hover:text-accent"
            >
              下一页
            </button>
          </div>
        </div>

        <div className="flex shrink-0 items-center gap-1.5 text-xs text-muted">
          <Play className="size-3" /> 提示：点击「查看结果」会在回测页回放当时的完整结果快照；「重跑」用相同配置生成新任务。
        </div>
      </main>
    </div>
  )
}

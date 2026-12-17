import { useCallback, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { Lock, LockOpen, Loader2, RefreshCw, ShieldAlert, X } from 'lucide-react'
import { Modal } from '@/components/Modal'
import { cn } from '@/lib/cn'

const API = '/api/performance-research/strategies'

type ResearchStateValue = 'idle' | 'queued' | 'running' | 'studying' | 'locked'

type ResearchLease = {
  state: 'active' | 'expired' | 'released'
  subject: string
  client: string
  acquired_at: string
  last_active_at: string
  expires_at: string
  remaining_seconds: number
  last_job_id: string | null
  released_at?: string | null
  release_reason?: string | null
}

type ResearchJobBrief = {
  job_id: string
  state: string
  start?: string | null
  end?: string | null
  params?: Record<string, unknown> | null
  created_at?: string | null
  started_at?: string | null
  finished_at?: string | null
}

type ResearchState = {
  strategy_id: string
  state: ResearchStateValue
  lock: { locked: boolean; reason?: string; locked_by?: string; locked_at?: string }
  lease: ResearchLease | null
  active_job: ResearchJobBrief | null
  latest_job: ResearchJobBrief | null
}

type HistorySource = 'panel' | 'mcp_baseline' | 'mcp_candidate'

type HistoryItem = {
  job_id: string
  source: HistorySource
  status: string
  error?: string | null
  params: Record<string, unknown> | null
  overrides: Record<string, unknown> | null
  start?: string | null
  end?: string | null
  is_baseline: boolean
  metrics: Record<string, number>
  vs_baseline: Record<string, number> | null
  created_at?: string | null
  finished_at?: string | null
  duration_ms?: number | null
}

type HistoryPage = { items: HistoryItem[]; total: number; next_offset: number | null }

const STATE_LABEL: Record<ResearchStateValue, string> = {
  idle: '空闲', queued: '排队中', running: '运行中', studying: '研究中', locked: '已锁定',
}
const STATE_TONE: Record<ResearchStateValue, string> = {
  idle: 'border-border bg-elevated text-muted',
  queued: 'border-accent/30 bg-accent/10 text-accent',
  running: 'border-accent/30 bg-accent/10 text-accent',
  studying: 'border-warning/30 bg-warning/10 text-warning',
  locked: 'border-danger/30 bg-danger/10 text-danger',
}
const JOB_STATUS_LABEL: Record<string, string> = {
  queued: '排队中', running: '运行中', cancelling: '取消中', succeeded: '已完成',
  failed: '失败', cancelled: '已取消', interrupted: '已中断',
}
const SOURCE_LABEL: Record<HistorySource, string> = {
  panel: '页面回测', mcp_baseline: 'MCP 基线', mcp_candidate: 'MCP 候选',
}
const SOURCE_TONE: Record<HistorySource, string> = {
  panel: 'border-border text-muted',
  mcp_baseline: 'border-accent/30 text-accent',
  mcp_candidate: 'border-warning/30 text-warning',
}

const fmtPct = (v: number | null | undefined): string =>
  v == null || !Number.isFinite(v) ? '—' : `${v >= 0 ? '+' : ''}${(v * 100).toFixed(2)}%`
const fmtNum = (v: number | null | undefined, digits = 2): string =>
  v == null || !Number.isFinite(v) ? '—' : v.toFixed(digits)
const fmtSigned = (v: number | null | undefined, digits = 2): string =>
  v == null || !Number.isFinite(v) ? '—' : `${v >= 0 ? '+' : ''}${v.toFixed(digits)}`
const fmtTime = (iso: string | null | undefined): string =>
  iso ? new Date(iso).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false }) : '—'
const fmtParams = (params: Record<string, unknown> | null): string => {
  if (!params || Object.keys(params).length === 0) return '默认参数'
  return Object.entries(params).map(([k, v]) => `${k}=${typeof v === 'object' ? JSON.stringify(v) : String(v)}`).join(' ')
}
const toneByReturn = (v: number | null | undefined): string =>
  v == null || !Number.isFinite(v) ? '' : v > 0 ? 'text-bull' : v < 0 ? 'text-bear' : ''

async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, { ...init, headers: { 'Content-Type': 'application/json', ...(init?.headers ?? {}) } })
  const payload = await response.json().catch(() => null)
  if (!response.ok) {
    const detail = payload && typeof payload === 'object' && 'detail' in payload
      ? (payload as { detail?: unknown }).detail : null
    const message = typeof detail === 'string' ? detail
      : detail && typeof detail === 'object' && typeof (detail as { message?: unknown }).message === 'string'
        ? (detail as { message: string }).message
        : `请求失败（${response.status}）`
    throw new Error(message)
  }
  return payload as T
}

export function StrategyStateBadge({ state }: { state?: { state?: string; client?: string | null } | null }) {
  const value = (state?.state ?? 'idle') as ResearchStateValue
  if (!state || value === 'idle') return null
  return (
    <span className={cn('inline-flex items-center gap-1 rounded-full border px-1.5 py-px text-[10px]', STATE_TONE[value] ?? STATE_TONE.idle)}>
      {(value === 'running' || value === 'queued') && <Loader2 className="size-2.5 animate-spin" />}
      {value === 'locked' && <Lock className="size-2.5" />}
      {STATE_LABEL[value] ?? value}
      {state.client && value !== 'locked' ? ` · ${state.client}` : ''}
    </span>
  )
}

interface Props {
  strategyId: string
  strategyName?: string
  onClose: () => void
  onChanged?: () => void
}

/** 策略研究档案抽屉：人工锁、当前研究租约、当前任务与按策略汇总的历史回测（参数/指标/相对基线）。 */
export function StrategyResearchDrawer({ strategyId, strategyName, onClose, onChanged }: Props) {
  const [state, setState] = useState<ResearchState | null>(null)
  const [stateError, setStateError] = useState('')
  const [history, setHistory] = useState<HistoryItem[]>([])
  const [total, setTotal] = useState(0)
  const [nextOffset, setNextOffset] = useState<number | null>(null)
  const [historyLoading, setHistoryLoading] = useState(false)
  const [historyError, setHistoryError] = useState('')
  const [statusFilter, setStatusFilter] = useState('')
  const [sourceFilter, setSourceFilter] = useState('')
  const [onlyBetter, setOnlyBetter] = useState(false)
  const [lockOpen, setLockOpen] = useState(false)
  const [lockReason, setLockReason] = useState('')
  const [busy, setBusy] = useState(false)
  const [actionError, setActionError] = useState('')
  const previousStateRef = useRef<string>('')
  const pageSize = 20

  const loadState = useCallback(async () => {
    try {
      const next = await requestJson<ResearchState>(`${API}/${encodeURIComponent(strategyId)}/research-state`)
      setState(next)
      setStateError('')
      const active = next.state === 'running' || next.state === 'queued'
      const prev = previousStateRef.current
      if (prev && (prev === 'running' || prev === 'queued') && !active) {
        // 任务结束：刷新历史
        window.dispatchEvent(new CustomEvent('strategy-research-refresh'))
      }
      previousStateRef.current = next.state
    } catch (error) {
      setStateError(error instanceof Error ? error.message : '读取研究状态失败')
    }
  }, [strategyId])

  const loadHistory = useCallback(async (offset = 0, append = false) => {
    setHistoryLoading(true)
    setHistoryError('')
    try {
      const params = new URLSearchParams({ offset: String(offset), limit: String(pageSize) })
      if (statusFilter) params.set('status', statusFilter)
      if (sourceFilter) params.set('source', sourceFilter)
      if (onlyBetter) params.set('only_better', 'true')
      const page = await requestJson<HistoryPage>(
        `${API}/${encodeURIComponent(strategyId)}/research-history?${params.toString()}`)
      setHistory(prev => (append ? [...prev, ...page.items] : page.items))
      setTotal(page.total)
      setNextOffset(page.next_offset)
    } catch (error) {
      setHistoryError(error instanceof Error ? error.message : '读取历史回测失败')
    } finally {
      setHistoryLoading(false)
    }
  }, [strategyId, statusFilter, sourceFilter, onlyBetter, pageSize])

  useEffect(() => {
    previousStateRef.current = ''
    void loadState()
    const timer = window.setInterval(() => void loadState(), 5000)
    return () => window.clearInterval(timer)
  }, [loadState])

  useEffect(() => {
    void loadHistory(0, false)
  }, [loadHistory])

  useEffect(() => {
    const handler = () => { void loadHistory(0, false) }
    window.addEventListener('strategy-research-refresh', handler)
    return () => window.removeEventListener('strategy-research-refresh', handler)
  }, [loadHistory])

  async function toggleLock() {
    setBusy(true)
    setActionError('')
    try {
      if (state?.lock.locked) {
        await requestJson(`${API}/${encodeURIComponent(strategyId)}/lock`, { method: 'DELETE' })
      } else {
        const reason = lockReason.trim()
        if (!reason) {
          setActionError('请填写锁定原因')
          return
        }
        await requestJson(`${API}/${encodeURIComponent(strategyId)}/lock`, {
          method: 'POST', body: JSON.stringify({ reason }),
        })
        setLockReason('')
        setLockOpen(false)
      }
      await loadState()
      onChanged?.()
    } catch (error) {
      setActionError(error instanceof Error ? error.message : '操作失败')
    } finally {
      setBusy(false)
    }
  }

  const stateValue = state?.state ?? 'idle'
  const lease = state?.lease && state.lease.state === 'active' ? state.lease : null

  return (
    <Modal
      active={!!strategyId}
      onClose={onClose}
      ariaLabel="策略研究档案"
      overlayClassName="fixed inset-0 z-50 flex justify-end bg-black/50 backdrop-blur-sm"
      panelClassName="flex h-full w-[96%] max-w-3xl flex-col overflow-hidden rounded-l-card border-y border-l border-border bg-surface shadow-2xl"
    >
      <header className="flex shrink-0 items-start justify-between gap-3 border-b border-border px-4 py-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <h3 className="truncate text-sm font-semibold text-foreground" title={strategyName ?? strategyId}>
              {strategyName ?? strategyId}
            </h3>
            <span className={cn('inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px]', STATE_TONE[stateValue])}>
              {stateValue === 'locked' && <Lock className="size-3" />}
              {STATE_LABEL[stateValue] ?? stateValue}
            </span>
          </div>
          <p className="mt-0.5 truncate text-[10px] text-muted">{strategyId}</p>
        </div>
        <div className="flex shrink-0 items-center gap-1">
          <button type="button" aria-label="刷新" onClick={() => { void loadState(); void loadHistory(0, false) }}
            className="rounded p-1 text-muted hover:bg-elevated hover:text-foreground">
            <RefreshCw className="h-4 w-4" />
          </button>
          <button type="button" aria-label="关闭研究档案" onClick={onClose}
            className="rounded p-1 text-muted hover:bg-elevated hover:text-foreground">
            <X className="h-4 w-4" />
          </button>
        </div>
      </header>

      <div className="min-h-0 flex-1 overflow-y-auto px-4 py-3">
        {stateError && <p role="alert" className="mb-2 rounded-btn border border-danger/30 bg-danger/5 px-3 py-2 text-xs text-danger">{stateError}</p>}
        {actionError && <p role="alert" className="mb-2 rounded-btn border border-danger/30 bg-danger/5 px-3 py-2 text-xs text-danger">{actionError}</p>}

        {/* 人工锁与当前研究持有者 */}
        <section className="mb-4 grid gap-2" aria-label="研究锁">
          <div className="rounded-btn border border-border bg-base/40 px-3 py-2.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2 text-xs">
                <ShieldAlert className="size-3.5 text-muted" />
                <span className="font-medium text-secondary">人工锁定</span>
                {state?.lock.locked ? (
                  <span className="inline-flex items-center gap-1 rounded border border-danger/30 px-1.5 py-px text-[10px] text-danger">
                    <Lock className="size-3" /> 已于 {fmtTime(state.lock.locked_at)} 锁定
                  </span>
                ) : (
                  <span className="text-[11px] text-muted">未锁定（仅限制 MCP 研究提交，不影响页面回测）</span>
                )}
              </div>
              <div className="flex items-center gap-2">
                {state?.lock.locked ? (
                  <button type="button" disabled={busy} onClick={() => void toggleLock()}
                    className="inline-flex items-center gap-1 rounded-btn border border-border bg-surface px-2.5 py-1 text-xs text-secondary hover:border-danger/40 hover:text-danger disabled:opacity-40">
                    <LockOpen className="size-3.5" /> 解锁
                  </button>
                ) : (
                  <button type="button" disabled={busy} onClick={() => setLockOpen(v => !v)}
                    className="inline-flex items-center gap-1 rounded-btn border border-border bg-surface px-2.5 py-1 text-xs text-secondary hover:border-danger/40 hover:text-danger disabled:opacity-40">
                    <Lock className="size-3.5" /> 锁定策略
                  </button>
                )}
              </div>
            </div>
            {state?.lock.locked && (
              <p className="mt-1.5 text-[11px] leading-5 text-secondary">锁定原因：{state.lock.reason || '未填写'}（操作人：{state.lock.locked_by || '面板'}）</p>
            )}
            {!state?.lock.locked && lockOpen && (
              <div className="mt-2 flex flex-wrap items-center gap-2">
                <input value={lockReason} onChange={event => setLockReason(event.target.value)}
                  placeholder="填写锁定原因（必填）" maxLength={200}
                  className="min-w-0 flex-1 rounded-btn border border-border bg-base px-2 py-1.5 text-xs focus:border-accent focus:outline-none" />
                <button type="button" disabled={busy || !lockReason.trim()} onClick={() => void toggleLock()}
                  className="rounded-btn border border-danger/40 bg-danger/10 px-2.5 py-1 text-xs text-danger disabled:opacity-40">
                  {busy ? '提交中…' : '确认锁定'}
                </button>
                <button type="button" onClick={() => { setLockOpen(false); setLockReason('') }}
                  className="rounded-btn border border-border px-2.5 py-1 text-xs text-muted hover:text-foreground">取消</button>
              </div>
            )}
          </div>

          <div className="rounded-btn border border-border bg-base/40 px-3 py-2.5">
            <div className="flex flex-wrap items-baseline justify-between gap-2">
              <span className="text-xs font-medium text-secondary">当前研究占用</span>
              {lease ? (
                <span className="text-[11px] text-muted">租约剩余约 {Math.max(1, Math.ceil(lease.remaining_seconds / 60))} 分钟（到期 {fmtTime(lease.expires_at)}）</span>
              ) : (
                <span className="text-[11px] text-muted">当前无人研究</span>
              )}
            </div>
            {lease ? (
              <p className="mt-1 text-[11px] leading-5 text-secondary">
                持有电脑 <span className="font-medium text-foreground">{lease.client}</span>
                {' · '}最近活动 {fmtTime(lease.last_active_at)}
                {' · '}获得于 {fmtTime(lease.acquired_at)}
                {lease.remaining_seconds <= 0 ? '（已过期）' : ''}
              </p>
            ) : state?.lease ? (
              <p className="mt-1 text-[11px] leading-5 text-muted">
                上次研究：{state.lease.client}
                {state.lease.state === 'expired' ? '（租约已过期）' : `（已释放${state.lease.release_reason === 'manual_lock' ? '：人工锁定' : ''}）`}
                {state.lease.released_at ? ` · ${fmtTime(state.lease.released_at)}` : ''}
              </p>
            ) : null}
            {state?.active_job && (
              <div className="mt-2 rounded border border-accent/30 bg-accent/5 px-2.5 py-2 text-[11px]">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-medium text-accent">当前任务 {JOB_STATUS_LABEL[state.active_job.state] ?? state.active_job.state}</span>
                  <Link to={`/backtest?tab=strategy&job_id=${encodeURIComponent(state.active_job.job_id)}`} target="_blank" rel="noreferrer"
                    className="text-accent hover:underline">查看结果 ↗</Link>
                </div>
                <p className="mt-1 text-secondary">
                  {fmtParams(state.active_job.params ?? null)} · {state.active_job.start ?? '—'} ~ {state.active_job.end ?? '—'}
                  <span className="ml-2 font-mono text-muted">{state.active_job.job_id.slice(0, 10)}</span>
                </p>
              </div>
            )}
          </div>
        </section>

        {/* 历史回测 */}
        <section aria-label="策略历史回测">
          <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
            <h4 className="text-xs font-semibold text-secondary">历史回测 · {total}</h4>
            <div className="flex flex-wrap items-center gap-2 text-[11px]">
              <select value={statusFilter} onChange={event => setStatusFilter(event.target.value)}
                className="rounded-btn border border-border bg-base px-2 py-1 text-xs text-secondary focus:border-accent focus:outline-none">
                <option value="">全部状态</option>
                {Object.entries(JOB_STATUS_LABEL).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
              </select>
              <select value={sourceFilter} onChange={event => setSourceFilter(event.target.value)}
                className="rounded-btn border border-border bg-base px-2 py-1 text-xs text-secondary focus:border-accent focus:outline-none">
                <option value="">全部来源</option>
                {Object.entries(SOURCE_LABEL).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
              </select>
              <label className="inline-flex items-center gap-1 text-secondary">
                <input type="checkbox" className="accent-accent" checked={onlyBetter} onChange={event => setOnlyBetter(event.target.checked)} />
                仅优于基线
              </label>
            </div>
          </div>

          {historyError && <p role="alert" className="mb-2 rounded-btn border border-danger/30 bg-danger/5 px-3 py-2 text-xs text-danger">{historyError}</p>}
          {historyLoading && history.length === 0 && (
            <p className="flex items-center justify-center gap-2 py-8 text-xs text-muted"><Loader2 className="h-4 w-4 animate-spin" />历史回测加载中…</p>
          )}
          {!historyLoading && history.length === 0 && !historyError && (
            <p className="py-10 text-center text-xs text-muted">该策略还没有回测记录。</p>
          )}

          {history.length > 0 && (
            <div className="overflow-x-auto rounded-btn border border-border">
              <table className="w-full min-w-max text-left text-[11px]">
                <thead className="border-b border-border bg-elevated text-muted">
                  <tr>
                    <th className="px-2 py-2 font-medium">时间</th>
                    <th className="px-2 py-2 font-medium">来源</th>
                    <th className="px-2 py-2 font-medium">参数</th>
                    <th className="px-2 py-2 font-medium">区间</th>
                    <th className="px-2 py-2 font-medium">状态</th>
                    <th className="px-2 py-2 text-right font-medium">Sharpe</th>
                    <th className="px-2 py-2 text-right font-medium">收益</th>
                    <th className="px-2 py-2 text-right font-medium">最大回撤</th>
                    <th className="px-2 py-2 text-right font-medium">交易</th>
                    <th className="px-2 py-2 text-right font-medium">较基线</th>
                    <th className="px-2 py-2 text-right font-medium">操作</th>
                  </tr>
                </thead>
                <tbody>
                  {history.map(item => {
                    const m = item.metrics ?? {}
                    const delta = item.vs_baseline ?? null
                    return (
                      <tr key={item.job_id} className="border-b border-border/60 align-top last:border-0 hover:bg-elevated/40">
                        <td className="px-2 py-2 whitespace-nowrap text-muted">{fmtTime(item.created_at)}</td>
                        <td className="px-2 py-2">
                          <span className={cn('rounded border px-1.5 py-px text-[10px]', SOURCE_TONE[item.source] ?? SOURCE_TONE.panel)}>
                            {SOURCE_LABEL[item.source] ?? item.source}
                          </span>
                        </td>
                        <td className="max-w-[200px] px-2 py-2">
                          <span className="block truncate font-medium text-secondary" title={fmtParams(item.params)}>
                            {item.is_baseline ? '默认参数' : fmtParams(item.params)}
                          </span>
                          {item.overrides && (
                            <span className="block truncate text-[10px] text-muted" title={JSON.stringify(item.overrides)}>
                              覆盖 {Object.keys(item.overrides).join(', ')}
                            </span>
                          )}
                        </td>
                        <td className="px-2 py-2 whitespace-nowrap text-muted">{item.start ?? '—'} ~ {item.end ?? '—'}</td>
                        <td className="px-2 py-2 whitespace-nowrap">
                          <span className={cn('inline-flex items-center gap-1',
                            item.status === 'succeeded' ? 'text-secondary'
                              : item.status === 'failed' || item.status === 'interrupted' ? 'text-danger'
                                : 'text-accent')}>
                            {JOB_STATUS_LABEL[item.status] ?? item.status}
                          </span>
                          {item.error && <span className="block max-w-[150px] truncate text-[10px] text-danger" title={item.error}>{item.error}</span>}
                        </td>
                        <td className="px-2 py-2 text-right tabular-nums">{fmtNum(m.sharpe)}</td>
                        <td className={cn('px-2 py-2 text-right tabular-nums', toneByReturn(m.total_return))}>{fmtPct(m.total_return)}</td>
                        <td className="px-2 py-2 text-right tabular-nums text-muted">{fmtPct(m.max_drawdown)}</td>
                        <td className="px-2 py-2 text-right tabular-nums">{m.n_trades ?? '—'}</td>
                        <td className={cn('px-2 py-2 text-right tabular-nums', delta ? toneByReturn(delta.sharpe) : 'text-muted')}>
                          {item.is_baseline ? '基线' : delta ? fmtSigned(delta.sharpe) : '—'}
                        </td>
                        <td className="px-2 py-2 text-right whitespace-nowrap">
                          <Link to={`/backtest?tab=strategy&job_id=${encodeURIComponent(item.job_id)}`} target="_blank" rel="noreferrer"
                            className="text-accent hover:underline">查看结果</Link>
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          )}
          {nextOffset != null && (
            <div className="mt-2 flex justify-center">
              <button type="button" disabled={historyLoading} onClick={() => void loadHistory(nextOffset, true)}
                className="rounded-btn border border-border bg-surface px-3 py-1.5 text-xs text-secondary hover:text-accent disabled:opacity-40">
                {historyLoading ? '加载中…' : '加载更多'}
              </button>
            </div>
          )}
        </section>
      </div>
    </Modal>
  )
}

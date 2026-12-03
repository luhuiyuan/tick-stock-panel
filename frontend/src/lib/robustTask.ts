import { useSyncExternalStore } from 'react'
import { backtestJobs, type BacktestJobStatus } from './backtestJobs'

/**
 * 稳健优化任务管理 (异步队列 + 轮询)。结果为 K 段稳健分排名
 * (设计: docs/robust-optimizer-plan.md)。对外接口与旧 SSE 版一致。
 */

export interface RobustProgress {
  type: string   // robust_optimizer_prepare | robust_optimizer_progress | robust_optimizer_stage2
  done: number
  total: number
  best_score?: number | null
  prepare_ms?: number
}

export interface RobustSegmentStat {
  start: string
  end: string
  objective_raw: number | null
  n_trades: number | null
  total_return?: number | null
  sharpe?: number | null
  max_drawdown?: number | null
}

export interface RobustResultRow {
  params: Record<string, any>
  rank: number
  score: number | null
  median: number | null
  worst: number | null
  spread: number | null
  oos_values: (number | null)[]
  segments: RobustSegmentStat[]
  trades_total: number | null
  disqualified?: boolean
  disqualify_reason?: string | null
  error?: string | null
  is_full?: { objective_raw?: number | null; score_norm?: number | null; n_trades?: number | null; total_return?: number | null; error?: string }
  degradation?: number
  degradation_pct?: number | null
}

export interface RobustConvergence {
  label: 'unanimous' | 'majority' | 'scattered' | 'no_data'
  champions: { segment: number; params: Record<string, any>; objective_raw: number }[]
  max_count: number
  k: number
}

export interface RobustPlateau {
  label: 'plateau' | 'slope' | 'peak' | 'isolated'
  ratio: number | null
  tolerance: number | null
  n_valid: number
  neighbors: { params: Record<string, any>; score: number | null; decay?: number; disqualified?: boolean; error?: string | null }[]
}

export interface RobustResult {
  objective: string
  direction: string
  k_segments: number
  windows: { start: string; end: string }[]
  n_combinations: number
  n_completed: number
  min_trades_total: number
  best_params: Record<string, any> | null
  best_score: number | null
  convergence: RobustConvergence
  plateau: RobustPlateau | null
  stage2: { top_n: number; evaluated: number }
  cancelled: boolean
  elapsed_ms: number
  results: RobustResultRow[]
}

export interface RobustTask {
  id: number
  jobId?: string
  isPending: boolean
  result: RobustResult | null
  progress: RobustProgress | null
  error: string | null
}

export interface StartRobustParams {
  strategy_id: string
  param_grid: Record<string, any>
  objective: string
  direction?: string
  k_segments?: number
  min_trades_total?: number
  stage2_top_n?: number
  max_workers?: number
  matrix_cache_max_mb?: number
  params?: Record<string, any> | null
  overrides?: Record<string, any> | null
  symbols?: string[] | null
  start?: string | null
  end?: string | null
  matching?: string
  fees_pct?: number
  commission_pct?: number
  stamp_tax_pct?: number
  slippage_bps?: number
  max_positions?: number
  max_exposure_pct?: number
  initial_capital?: number
  position_sizing?: string
  mode?: 'position' | 'full'
  holding_days?: number
}

let current: RobustTask | null = null
const listeners = new Set<() => void>()
let taskSeq = 0
let pollTimer: ReturnType<typeof setInterval> | null = null
const RECONNECT_KEY = 'robust_optimizer_reconnect_job'
const TERMINAL: BacktestJobStatus[] = ['succeeded', 'failed', 'cancelled', 'interrupted']

function emit() { listeners.forEach(fn => fn()) }
function subscribe(fn: () => void) { listeners.add(fn); return () => listeners.delete(fn) }
function stopPolling() { if (pollTimer) { clearInterval(pollTimer); pollTimer = null } }
function terminalError(status: BacktestJobStatus, error: string | null) {
  const msg = error || (status === 'cancelled' ? '已取消' : status === 'interrupted' ? '任务被中断, 请重新运行' : '稳健优化失败')
  current = { ...(current as RobustTask), isPending: false, error: msg }
  emit(); stopPolling(); localStorage.removeItem(RECONNECT_KEY)
}

function pollJob(jobId: string, id: number) {
  stopPolling()
  let ticks = 0
  const tick = async () => {
    if (current?.id !== id) return
    ticks += 1
    try {
      const detail = await backtestJobs.get(jobId)
      if (current?.id !== id) return
      const prog = detail.progress?.[detail.progress.length - 1] as RobustProgress | undefined
      if (prog && typeof prog.done === 'number') {
        current = { ...current, progress: prog }
        emit()
      }
      if (TERMINAL.includes(detail.status)) {
        stopPolling()
        if (detail.status === 'succeeded') {
          const result = await backtestJobs.result(jobId) as RobustResult
          if (current?.id !== id) return
          current = { ...current, isPending: false, result, error: null }
          emit()
        } else {
          terminalError(detail.status, detail.error)
        }
        localStorage.removeItem(RECONNECT_KEY)
        return
      }
    } catch (e) {
      if (ticks > 30 && current?.id === id) terminalError('failed', `轮询失败: ${(e as Error).message}`)
    }
  }
  void tick()
  pollTimer = setInterval(() => void tick(), 1500)
}

export function startRobust(params: StartRobustParams): void {
  stopPolling()
  const id = ++taskSeq
  current = { id, isPending: true, result: null, progress: null, error: null }
  emit()
  const config: Record<string, any> = {
    strategy_id: params.strategy_id,
    param_grid: params.param_grid,
    objective: params.objective,
    direction: params.direction,
    k_segments: params.k_segments,
    min_trades_total: params.min_trades_total,
    stage2_top_n: params.stage2_top_n,
    max_workers: params.max_workers,
    matrix_cache_max_mb: params.matrix_cache_max_mb,
    params: params.params ?? undefined,
    overrides: params.overrides ?? undefined,
    symbols: params.symbols?.join(',') ?? undefined,
    start: params.start ?? undefined,
    end: params.end ?? undefined,
    matching: params.matching,
    fees_pct: params.fees_pct,
    commission_pct: params.commission_pct,
    stamp_tax_pct: params.stamp_tax_pct,
    slippage_bps: params.slippage_bps,
    max_positions: params.max_positions,
    max_exposure_pct: params.max_exposure_pct,
    initial_capital: params.initial_capital,
    position_sizing: params.position_sizing,
    mode: params.mode,
    holding_days: params.holding_days,
  }
  Object.keys(config).forEach(k => config[k] === undefined && delete config[k])
  backtestJobs.submit('robust_optimize', config)
    .then(({ job_id }) => {
      if (current?.id !== id) return
      current = { ...current, jobId: job_id }
      emit()
      localStorage.setItem(RECONNECT_KEY, job_id)
      pollJob(job_id, id)
    })
    .catch((e: Error) => { if (current?.id === id) terminalError('failed', e.message) })
}

export function stopRobust(): void {
  const jobId = current?.jobId
  if (jobId) backtestJobs.cancel(jobId).catch(() => {})
  stopPolling()
  if (current?.isPending) {
    current = { ...current, isPending: false, error: '已取消' }
    emit()
  }
  localStorage.removeItem(RECONNECT_KEY)
}

export function clearRobust(): void {
  stopPolling()
  current = null
  emit()
}

export async function loadRobustResult(jobId: string): Promise<boolean> {
  stopPolling()
  const id = ++taskSeq
  current = { id, jobId, isPending: true, result: null, progress: null, error: null }
  emit()
  try {
    const detail = await backtestJobs.get(jobId)
    if (detail.status !== 'succeeded') { terminalError(detail.status, detail.error); return false }
    const result = await backtestJobs.result(jobId) as RobustResult
    if (current?.id !== id) return false
    current = { id, jobId, isPending: false, result, progress: null, error: null }
    emit()
    return true
  } catch (e) {
    if (current?.id === id) terminalError('failed', (e as Error).message)
    return false
  }
}

export function tryReconnectRobust(): boolean {
  const jobId = localStorage.getItem(RECONNECT_KEY)
  if (!jobId) return false
  const id = ++taskSeq
  current = { id, jobId, isPending: true, result: null, progress: null, error: null }
  emit()
  pollJob(jobId, id)
  return true
}

export function useRobustTask(): RobustTask | null {
  return useSyncExternalStore(subscribe, () => current, () => null)
}

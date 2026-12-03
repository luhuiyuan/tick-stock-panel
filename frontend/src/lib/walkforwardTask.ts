import { useSyncExternalStore } from 'react'
import { backtestJobs, type BacktestJobStatus } from './backtestJobs'

/** Walk-forward 任务管理 (异步队列 + 轮询)。与 robustTask 同构。 */

export interface WFProgress {
  type: string
  done: number
  total: number
  fold: number
}

export interface WFFold {
  index: number
  train_start: string
  train_end: string
  test_start: string
  test_end: string
  best_params: Record<string, any> | null
  is_score: number | null
  oos_objective: number | null
  oos_degraded: boolean | null
  oos_stats: Record<string, any>
}

export interface WFSummary {
  n_folds: number
  compounded_oos_return: number
  avg_is_objective: number | null
  avg_oos_objective: number | null
  degradation: number | null
  consistency: number
  oos_equity_curve: { fold: number; date: string; value: number }[]
}

export interface WalkForwardResult {
  objective: string
  direction: string
  n_folds: number
  n_skipped: number
  n_planned_folds: number
  folds: WFFold[]
  skipped: { index: number; test_start: string; test_end: string; reason: string }[]
  summary: WFSummary
  elapsed_ms: number
}

export interface WalkForwardTask {
  id: number
  jobId?: string
  isPending: boolean
  result: WalkForwardResult | null
  progress: WFProgress | null
  error: string | null
}

export interface StartWalkForwardParams {
  strategy_id: string
  param_grid: Record<string, any>
  objective: string
  train_days: number
  test_days: number
  step_days: number
  params?: Record<string, any> | null
  overrides?: Record<string, any> | null
  symbols?: string[] | null
  start?: string | null
  end?: string | null
  mode?: 'position' | 'full'
}

let current: WalkForwardTask | null = null
const listeners = new Set<() => void>()
let taskSeq = 0
let pollTimer: ReturnType<typeof setInterval> | null = null
const RECONNECT_KEY = 'walkforward_reconnect_job'
const TERMINAL: BacktestJobStatus[] = ['succeeded', 'failed', 'cancelled', 'interrupted']

function emit() { listeners.forEach(fn => fn()) }
function subscribe(fn: () => void) { listeners.add(fn); return () => listeners.delete(fn) }
function stopPolling() { if (pollTimer) { clearInterval(pollTimer); pollTimer = null } }
function terminalError(status: BacktestJobStatus, error: string | null) {
  const msg = error || (status === 'cancelled' ? '已取消' : status === 'interrupted' ? '任务被中断, 请重新运行' : '滚动检验失败')
  current = { ...(current as WalkForwardTask), isPending: false, error: msg }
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
      const prog = detail.progress?.[detail.progress.length - 1] as WFProgress | undefined
      if (prog && typeof prog.done === 'number') {
        current = { ...current, progress: prog }
        emit()
      }
      if (TERMINAL.includes(detail.status)) {
        stopPolling()
        if (detail.status === 'succeeded') {
          const result = await backtestJobs.result(jobId) as WalkForwardResult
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

export function startWalkForward(params: StartWalkForwardParams): void {
  stopPolling()
  const id = ++taskSeq
  current = { id, isPending: true, result: null, progress: null, error: null }
  emit()
  const config: Record<string, any> = {
    strategy_id: params.strategy_id,
    param_grid: params.param_grid,
    objective: params.objective,
    train_days: params.train_days,
    test_days: params.test_days,
    step_days: params.step_days,
    params: params.params ?? undefined,
    overrides: params.overrides ?? undefined,
    symbols: params.symbols?.join(',') ?? undefined,
    start: params.start ?? undefined,
    end: params.end ?? undefined,
    mode: params.mode,
  }
  Object.keys(config).forEach(k => config[k] === undefined && delete config[k])
  backtestJobs.submit('walkforward', config)
    .then(({ job_id }) => {
      if (current?.id !== id) return
      current = { ...current, jobId: job_id }
      emit()
      localStorage.setItem(RECONNECT_KEY, job_id)
      pollJob(job_id, id)
    })
    .catch((e: Error) => { if (current?.id === id) terminalError('failed', e.message) })
}

export function stopWalkForward(): void {
  const jobId = current?.jobId
  if (jobId) backtestJobs.cancel(jobId).catch(() => {})
  stopPolling()
  if (current?.isPending) {
    current = { ...current, isPending: false, error: '已取消' }
    emit()
  }
  localStorage.removeItem(RECONNECT_KEY)
}

export function clearWalkForward(): void {
  stopPolling()
  current = null
  emit()
}

export async function loadWalkForwardResult(jobId: string): Promise<boolean> {
  stopPolling()
  const id = ++taskSeq
  current = { id, jobId, isPending: true, result: null, progress: null, error: null }
  emit()
  try {
    const detail = await backtestJobs.get(jobId)
    if (detail.status !== 'succeeded') { terminalError(detail.status, detail.error); return false }
    const result = await backtestJobs.result(jobId) as WalkForwardResult
    if (current?.id !== id) return false
    current = { id, jobId, isPending: false, result, progress: null, error: null }
    emit()
    return true
  } catch (e) {
    if (current?.id === id) terminalError('failed', (e as Error).message)
    return false
  }
}

export function tryReconnectWalkForward(): boolean {
  const jobId = localStorage.getItem(RECONNECT_KEY)
  if (!jobId) return false
  const id = ++taskSeq
  current = { id, jobId, isPending: true, result: null, progress: null, error: null }
  emit()
  pollJob(jobId, id)
  return true
}

export function useWalkForwardTask(): WalkForwardTask | null {
  return useSyncExternalStore(subscribe, () => current, () => null)
}

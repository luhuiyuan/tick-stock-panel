import { useSyncExternalStore } from 'react'
import type { BacktestPriceBasis, StrategyBacktestResult } from './api'
import type { DailySnapshotRef } from './engineJobTypes'
import type { EntryFilters } from './entryFilterTypes'
import { backtestJobs, type BacktestJobStatus } from './backtestJobs'

/**
 * 全局回测任务管理 (异步队列模式 + 轮询 + 重连支持)。
 *
 * 提交立即返回 job_id, 后台 owner 线程排队执行并落盘结果; 本模块轮询任务
 * 状态直到终态, 再拉取完整结果注入 — 对外 API / 状态结构与旧 SSE 版一致,
 * 页面渲染代码零改动。
 */
export interface BacktestProgress {
  phase?: 'dynamic_prepare' | 'dynamic_signals'
  day: number
  total: number
  date: string
  equity: number
}

export interface BacktestTask {
  id: number
  snapshotId?: string
  jobId?: string
  isPending: boolean
  result: StrategyBacktestResult | null
  progress: BacktestProgress | null
  error: string | null
  errorStats?: StrategyBacktestResult['stats']
  reconnecting: boolean
}

let current: BacktestTask | null = null
const listeners = new Set<() => void>()
let taskSeq = 0
let pollTimer: ReturnType<typeof setInterval> | null = null

const RECONNECT_KEY = 'backtest_reconnect_job'

const TERMINAL: BacktestJobStatus[] = ['succeeded', 'failed', 'cancelled', 'interrupted']

function emit() {
  listeners.forEach(fn => fn())
}
function subscribe(fn: () => void) {
  listeners.add(fn)
  return () => listeners.delete(fn)
}
function getSnapshot() {
  return current
}
function getServerSnapshot() {
  return null
}

function stopPolling() {
  if (pollTimer) {
    clearInterval(pollTimer)
    pollTimer = null
  }
}

function storeReconnect(jobId: string, snapshotId?: string) {
  localStorage.setItem(RECONNECT_KEY, JSON.stringify({ jobId, snapshotId }))
}

function clearReconnect() {
  localStorage.removeItem(RECONNECT_KEY)
}

function applyTerminalError(status: BacktestJobStatus, error: string | null) {
  const msg = error || (
    status === 'cancelled' ? '已取消'
      : status === 'interrupted' ? '任务被中断, 请重新运行'
        : '任务失败'
  )
  current = { ...(current as BacktestTask), isPending: false, error: msg, reconnecting: false }
  emit()
  clearReconnect()
  stopPolling()
}

/** 轮询一个 job 直到终态。status 由调用方注入当前 task 的 id 做竞态校验。 */
function pollJob(jobId: string, id: number) {
  stopPolling()
  let ticks = 0
  const tick = async () => {
    if (current?.id !== id) return
    ticks += 1
    try {
      const detail = await backtestJobs.get(jobId)
      if (current?.id !== id) return
      // 进度: 取最后一条原始消息映射为 UI 进度
      const prog = detail.progress?.[detail.progress.length - 1]
      if (prog && typeof prog.day === 'number') {
        current = { ...current, progress: prog as BacktestProgress }
        emit()
      }
      if (TERMINAL.includes(detail.status)) {
        stopPolling()
        if (detail.status === 'succeeded') {
          const result = await backtestJobs.result(jobId) as StrategyBacktestResult
          if (current?.id !== id) return
          current = { ...current, isPending: false, result, error: null, reconnecting: false }
          emit()
        } else {
          applyTerminalError(detail.status, detail.error)
        }
        clearReconnect()
        return
      }
    } catch (e) {
      // 临时网络错误: 容忍若干次, 持续失败则报错
      if (ticks > 30 && current?.id === id) {
        applyTerminalError('failed', `轮询任务状态失败: ${(e as Error).message}`)
      }
    }
  }
  void tick()
  pollTimer = setInterval(() => void tick(), 1500)
}

export function startBacktest(params: {
  strategy_id: string
  symbols?: string[] | null
  start?: string | null
  end?: string | null
  matching?: string
  entry_fill?: string
  exit_fill?: string
  fees_pct?: number
  commission_pct?: number
  stamp_tax_pct?: number
  slippage_bps?: number
  max_positions?: number
  max_exposure_pct?: number
  initial_capital?: number
  position_sizing?: string
  params?: Record<string, any> | null
  overrides?: Record<string, any> | null
  mode?: 'position' | 'full'
  holding_days?: number
  asset_type?: 'stock' | 'etf'
  minute_fill?: boolean
  price_basis?: BacktestPriceBasis
  snapshot?: DailySnapshotRef
  regime_filter?: { states?: string[]; min_score?: number } | null
  entry_filters?: EntryFilters
  filter_data_version?: string
  audit_future_leak?: boolean
  /** 重跑标记。每次主动提交生成请求编号，预检、重连和取消共用同一编号。 */
  force?: boolean
}): void {
  stopPolling()
  const id = ++taskSeq
  const snapshotId = params.snapshot?.snapshot_id
  current = {
    id, snapshotId, isPending: true,
    result: null, progress: null, error: null, reconnecting: false,
  }
  emit()

  // params 对象直接作为 config 提交 (后端 _build_strategy_config 接受对象/JSON 字符串)
  const config: Record<string, any> = {
    strategy_id: params.strategy_id,
    symbols: params.symbols?.join(',') ?? undefined,
    start: params.start ?? undefined,
    end: params.end ?? undefined,
    matching: params.matching,
    entry_fill: params.entry_fill,
    exit_fill: params.exit_fill,
    fees_pct: params.fees_pct,
    commission_pct: params.commission_pct,
    stamp_tax_pct: params.stamp_tax_pct,
    slippage_bps: params.slippage_bps,
    max_positions: params.max_positions,
    max_exposure_pct: params.max_exposure_pct,
    initial_capital: params.initial_capital,
    position_sizing: params.position_sizing,
    params: params.params ?? undefined,
    overrides: params.overrides ?? undefined,
    mode: params.mode,
    holding_days: params.holding_days,
    asset_type: params.asset_type,
    minute_fill: params.minute_fill,
    price_basis: params.price_basis,
    snapshot: params.snapshot,
    regime_filter: params.regime_filter ?? undefined,
    entry_filters: params.entry_filters,
    filter_data_version: params.filter_data_version,
    audit_future_leak: params.audit_future_leak,
  }
  Object.keys(config).forEach(k => config[k] === undefined && delete config[k])

  backtestJobs.submit('strategy', config, !!params.force)
    .then(({ job_id }) => {
      if (current?.id !== id) return
      current = { ...current, jobId: job_id }
      emit()
      storeReconnect(job_id, snapshotId)
      pollJob(job_id, id)
    })
    .catch((e: Error) => {
      if (current?.id !== id) return
      applyTerminalError('failed', e.message)
    })
}

/** 停止当前回测任务 */
export async function stopBacktest(): Promise<void> {
  const jobId = current?.jobId
  if (jobId) {
    try {
      await backtestJobs.cancel(jobId)
    } catch { /* ignore */ }
  }
  stopPolling()
  if (current?.isPending) {
    current = { ...current, isPending: false, error: '已取消', reconnecting: false }
    emit()
  }
  clearReconnect()
}

/** 清除任务状态 */
export function clearBacktest(): void {
  stopPolling()
  current = null
  emit()
}

/** 历史结果回放: 把落盘的任务结果注入到与实时任务相同的结构, 供现有页面渲染。 */
export async function loadJobResult(jobId: string): Promise<boolean> {
  stopPolling()
  const id = ++taskSeq
  current = { id, jobId, isPending: true, result: null, progress: null, error: null, reconnecting: false }
  emit()
  try {
    const detail = await backtestJobs.get(jobId)
    if (detail.status !== 'succeeded') {
      applyTerminalError(detail.status, detail.error)
      return false
    }
    const result = await backtestJobs.result(jobId) as StrategyBacktestResult
    if (current?.id !== id) return false
    current = { id, jobId, isPending: false, result, progress: null, error: null, reconnecting: false }
    emit()
    return true
  } catch (e) {
    if (current?.id === id) applyTerminalError('failed', (e as Error).message)
    return false
  }
}

/** 恢复: 刷新后从 localStorage 读取 job_id 继续轮询。 */
export function tryReconnect(): boolean {
  const raw = localStorage.getItem(RECONNECT_KEY)
  if (!raw) return false
  let saved: { jobId: string; snapshotId?: string }
  try {
    saved = JSON.parse(raw)
  } catch {
    clearReconnect()
    return false
  }
  if (!saved?.jobId) {
    clearReconnect()
    return false
  }
  const id = ++taskSeq
  current = {
    id, jobId: saved.jobId, snapshotId: saved.snapshotId,
    isPending: true, result: null, progress: null, error: null, reconnecting: false,
  }
  emit()
  pollJob(saved.jobId, id)
  return true
}

export function useBacktestTask(): BacktestTask | null {
  return useSyncExternalStore(subscribe, getSnapshot, getServerSnapshot)
}

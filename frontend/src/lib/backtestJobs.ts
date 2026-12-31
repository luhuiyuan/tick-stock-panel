/** Client for the unified async backtest job queue (strategy / robust / walkforward). */
import type { StrategyBacktestResult } from './api'

export type BacktestJobKind = 'strategy' | 'robust_optimize' | 'walkforward' | 'signal_assessment' | 'signal_scan' | 'mcp_research'
export type BacktestJobStatus =
  | 'queued' | 'running' | 'cancelling'
  | 'succeeded' | 'failed' | 'cancelled' | 'interrupted'

export interface BacktestJobParameterSummary {
  params: Record<string, any> | null
  overrides: Record<string, any> | null
}

export interface BacktestExecutor {
  type: 'local' | 'remote' | 'pending'
  worker_id: string | null
  worker_name: string | null
  platform: string | null
  machine_fingerprint: string | null
  online: boolean
  claimed_at: string | null
  data_revision?: string | null
}

export interface BacktestJobStats {
  queued: number
  running: number
  cancelling: number
  succeeded: number
  failed: number
  cancelled: number
  interrupted: number
  total: number
}

export interface BacktestJobSummary {
  job_id: string
  kind: BacktestJobKind
  status: BacktestJobStatus
  /** 展示名：信号中文名 / 策略中文名，缺失时回退为原始 id。 */
  name: string | null
  strategy_id: string | null
  start: string | null
  end: string | null
  mode: string | null
  objective: string | null
  created_at: string | null
  started_at: string | null
  finished_at: string | null
  duration_ms: number | null
  error: string | null
  metrics: Record<string, any> | null
  progress_count: number
  has_result: boolean
  research?: boolean
  formal_assessment?: boolean
  reupload_requested_at?: string | null
  reupload_error?: string | null
  parameter_summary?: BacktestJobParameterSummary | null
  executor?: BacktestExecutor | null
}

export interface BacktestJobDetail extends BacktestJobSummary {
  progress: Record<string, any>[]
}

export interface BatchJobActionItem {
  job_id: string
  ok: boolean
  message: string | null
}

export interface BatchJobActionResponse {
  results: BatchJobActionItem[]
  succeeded: number
  failed: number
}

export interface ListJobsParams {
  kind?: BacktestJobKind
  status?: string
  strategy?: string
  date_from?: string
  date_to?: string
  limit?: number
  offset?: number
}

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(path, {
    ...init,
    headers: { 'Content-Type': 'application/json', ...(init?.headers ?? {}) },
  })
  if (!resp.ok) {
    let detail = `请求失败 (${resp.status})`
    try {
      const data = await resp.json()
      detail = data?.detail ?? detail
    } catch { /* ignore */ }
    throw new Error(detail)
  }
  return resp.json() as Promise<T>
}

export const backtestJobs = {
  submit(kind: BacktestJobKind, config: Record<string, any>, force = false): Promise<{ job_id: string; status: string; reused: boolean }> {
    return req('/api/backtest-jobs/submit', {
      method: 'POST',
      body: JSON.stringify({ kind, config, force }),
    })
  },
  list(params: ListJobsParams = {}): Promise<{ jobs: BacktestJobSummary[]; total: number; stats?: BacktestJobStats }> {
    const sp = new URLSearchParams()
    Object.entries(params).forEach(([k, v]) => {
      if (v != null && v !== '') sp.set(k, String(v))
    })
    const qs = sp.toString()
    return req(`/api/backtest-jobs/list${qs ? '?' + qs : ''}`)
  },
  get(jobId: string): Promise<BacktestJobDetail> {
    return req(`/api/backtest-jobs/${encodeURIComponent(jobId)}`)
  },
  async result(jobId: string): Promise<StrategyBacktestResult | Record<string, any>> {
    const resp = await fetch(`/api/backtest-jobs/${encodeURIComponent(jobId)}/result`)
    if (!resp.ok) {
      let detail = `读取结果失败 (${resp.status})`
      try {
        const data = await resp.json()
        detail = data?.detail ?? detail
      } catch { /* ignore */ }
      throw new Error(detail)
    }
    return resp.json()
  },
  cancel(jobId: string): Promise<{ ok: boolean; message?: string }> {
    return req(`/api/backtest-jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST' })
  },
  retry(jobId: string): Promise<{ job_id: string; status: string }> {
    return req(`/api/backtest-jobs/${encodeURIComponent(jobId)}/retry`, { method: 'POST' })
  },
  reuploadResult(jobId: string): Promise<{ ok: boolean; message?: string; reupload_requested_at?: string | null }> {
    return req(`/api/backtest-jobs/${encodeURIComponent(jobId)}/reupload-result`, { method: 'POST' })
  },
  delete(jobId: string): Promise<{ ok: boolean }> {
    return req(`/api/backtest-jobs/${encodeURIComponent(jobId)}`, { method: 'DELETE' })
  },
  batchCancel(jobIds: string[]): Promise<BatchJobActionResponse> {
    return req('/api/backtest-jobs/batch/cancel', {
      method: 'POST',
      body: JSON.stringify({ job_ids: jobIds }),
    })
  },
  batchDelete(jobIds: string[]): Promise<BatchJobActionResponse> {
    return req('/api/backtest-jobs/batch/delete', {
      method: 'POST',
      body: JSON.stringify({ job_ids: jobIds }),
    })
  },
}

export const JOB_KIND_LABEL: Record<BacktestJobKind, string> = {
  strategy: '策略回测',
  robust_optimize: '稳健优化',
  walkforward: '滚动检验',
  signal_assessment: '信号初检',
  signal_scan: '信号扫参',
  mcp_research: 'MCP 研究回测',
}

export const JOB_STATUS_LABEL: Record<string, string> = {
  queued: '排队中',
  running: '运行中',
  cancelling: '取消中',
  succeeded: '已完成',
  failed: '失败',
  cancelled: '已取消',
  interrupted: '已中断',
}

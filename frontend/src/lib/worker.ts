import { request } from './api'

export type RuntimeMode = 'cloud' | 'worker'

export interface WorkerNode {
  id: string
  name: string
  status: 'pending' | 'enabled' | 'disabled'
  last_seen_at?: string | null
  app_version?: string | null
  protocol_version?: string | null
  platform?: string | null
  data_revision?: string | null
  approved_at?: string | null
  current_job_id?: string | null
  activity?: string | null
  activity_progress?: {
    phase?: string
    current?: number
    total?: number
    percent?: number
    detail?: string
  } | null
  online?: boolean
  protocol_ok?: boolean
  data_revision_matches?: boolean
  machine_fingerprint?: string | null
}

export interface RuntimeState {
  mode: RuntimeMode
  cloud_url: string
  sharecode?: string
  allow_local_strategy_backtest: boolean
  restart_required?: boolean
  worker?: Record<string, any>
}

export interface RuntimeResult {
  mode: RuntimeMode
  cloud_url: string
  sharecode?: string
  restart_required: boolean
}

export const workerApi = {
  runtime: () => request<RuntimeState>('/api/backtest-workers/runtime'),
  saveRuntime: (mode: RuntimeMode, cloud_url: string, sharecode = '') =>
    request<RuntimeResult>('/api/backtest-workers/runtime', {
      method: 'PUT', body: JSON.stringify({ mode, cloud_url, sharecode }),
    }),
  setLocalBacktest: (enabled: boolean) =>
    request<{ allow_local_strategy_backtest: boolean }>('/api/backtest-workers/settings', {
      method: 'PUT', body: JSON.stringify({ enabled }),
    }),
  nodes: () => request<{ nodes: WorkerNode[]; current_manifest_revision: string }>('/api/backtest-workers/nodes'),
  approve: (id: string) => request<{ ok: boolean }>(`/api/backtest-workers/nodes/${encodeURIComponent(id)}/approve`, { method: 'POST' }),
  enable: (id: string) => request<{ ok: boolean }>(`/api/backtest-workers/nodes/${encodeURIComponent(id)}/enable`, { method: 'POST' }),
  disable: (id: string) => request<{ ok: boolean }>(`/api/backtest-workers/nodes/${encodeURIComponent(id)}/disable`, { method: 'POST' }),
  remove: (id: string) => request<{ ok: boolean }>(`/api/backtest-workers/nodes/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  localTasks: (limit = 50, offset = 0) =>
    request<{ jobs: any[]; total: number }>(`/api/worker-tasks/list?limit=${limit}&offset=${offset}`),
}

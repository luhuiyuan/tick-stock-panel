import { request } from '@/lib/api'

export type Category = 'strategy' | 'factor'
export type Value = string | number | boolean
export type Domain = { label?: string; baseline: Value; type: string; optimizable: boolean; options?: Value[]; min?: number; max?: number; step?: number }
export type Job = { id: string; state: string; source: 'panel' | 'external'; category: Category; strategy_id?: string; factor_ids?: string[]; factor_mode?: string; candidate_method?: string; start?: string; end?: string; evaluation_calls: number; stop_reason?: string }
export type InferredSources = Record<string, { source?: string; step_source?: string }>
export type Plan = { plan_id: string; evaluation_calls: number; input_versions: Record<string, string>; request: object; strategy_windows?: object; factor_exploration_plan?: object; factor_confirmation_plan?: object; budget: object; inferred_parameter_sources?: InferredSources; recommendation_budget?: { status: string; maximum_trials?: number; minimum_trials?: number } }
export type Candidate = { kind: string; factor_id?: string; members?: {factor_id: string; weight: number; weight_fraction?: string; direction: string}[] }
export type Scoring = { rank?: number | null; score?: number | null; delta_vs_baseline?: number | null; units?: {score: string}; inputs?: {return_pct?: number; max_drawdown_pct?: number} }
export type WindowReport = { plan?: { mode?: string }; locked_winner?: { run_id?: string }; recommendation?: {status: string; blind_passed?: {status: string}; blind_improved?: {status: string}}; cost_stress?: { multiplier: number; status: string; net_return_pct?: number | null }[] }
export type Row = { kind: string; inferred_parameter_sources?: InferredSources; run_id?: string; parameters?: Record<string, Value>; stats?: object; equity_curve?: Point[]; research_cash_curve?: Point[]; qd_scoring?: Scoring; window_report?: WindowReport; candidate?: Candidate; coverage?: { end_to_end_coverage?: number | null; valid_factor_and_label?: number; expected?: number }; mean_rank_ic?: number | null; valid_rank_ic_sections?: number; effective_groups?: number | null; training_diagnostic?: object; confirmation_test?: object; portfolio_nav?: Record<string, Record<string, number>>; periods?: {exit?: string; groups?: ({ group: string } & Record<string, unknown>)[]}[]; confirmation_summary?: object; plan?: object }
export type Point = { date: string; value: number }
const base = '/api/panel/research/v1'
const post = <T,>(path: string, body?: object) => request<T>(`${base}${path}`, { method: 'POST', body: body && JSON.stringify(body), quiet: true })
const read = <T,>(path: string) => request<T>(`${base}${path}`, { quiet: true })
export const panelResearch = {
  capabilities: () => read<{ submission_enabled: boolean; cancel_enabled: boolean }>('/capabilities'),
  parameters: (id: string) => read<{ strategy_version: string; parameter_domain: { parameters: Record<string, Domain> } }>(`/strategies/${encodeURIComponent(id)}/parameters`),
  preflight: (body: object) => post<Plan>('/preflight', body),
  submit: (plan_id: string, idempotency_key: string) => post<Job>('/tasks', { plan_id, idempotency_key }),
  list: (params: URLSearchParams) => read<{ items: Job[]; total: number }>(`/tasks?${params}`),
  task: (id: string) => read<Job>(`/tasks/${encodeURIComponent(id)}`),
  result: (id: string, offset: number) => read<{ result_id: string; items: Row[]; next_offset: number | null; drafts: object }>(`/tasks/${encodeURIComponent(id)}/result?offset=${offset}&limit=10`),
  cancel: (id: string) => post<{ accepted: boolean }>(`/tasks/${encodeURIComponent(id)}/cancel`),
}
export function researchUrl(id: string) {
  return `/backtest-tasks?${new URLSearchParams({ view: 'research', job_id: id })}`
}
export const researchStates = ['queued', 'running', 'cancelling', 'succeeded', 'failed', 'cancelled', 'interrupted']

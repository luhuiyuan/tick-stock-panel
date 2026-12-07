import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { ScreeningEvidence, type ComparisonPlan, type Evidence } from './ScreeningEvidence'

type Plan = {
  research_only?: boolean; baselines?: string[]; id: string; status: string; job_id: string | null; batch: string; baseline: string; template: string; start: string; end: string; versions: Record<string, string>; error?: string | null; screening_error?: string | null
  screening_evidence?: Evidence | null; comparison_plans?: ComparisonPlan[]
}
type Generation = { status: string; reason: string }
type Batch = {
  batch: string; baseline: string; template: string; plans_total: number; awaiting_confirmation: number
  queued: number; running: number; succeeded: number; failed: number; interrupted: number; cancelled: number
  candidates_pending: number; candidates_research_only: number; candidates_not_retained: number
  candidates_reviewed: number; screening_failed: number; failure_sample: string | null
}
const API = '/api/performance-research/plans'
const classes = 'rounded border border-border px-3 py-1.5 disabled:opacity-40'

export function ResearchPlans({ revision }: { revision: number }) {
  const [plans, setPlans] = useState<Plan[]>([])
  const [batches, setBatches] = useState<Batch[]>([])
  const [batchError, setBatchError] = useState('')
  const [generation, setGeneration] = useState<Generation | null>(null)
  const [selected, setSelected] = useState<string[]>([])
  const [refresh, setRefresh] = useState(0)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    fetch(API, { signal: controller.signal, cache: 'no-store' }).then(async response => {
      if (!response.ok) throw new Error('无法读取研究计划。')
      const data = await response.json() as { plans: Plan[]; generation?: Generation }
      if (!controller.signal.aborted) {
        setPlans(data.plans)
        setGeneration(data.generation ?? null)
        setSelected(ids => ids.filter(id => data.plans.some(plan => plan.id === id && plan.status === 'awaiting_confirmation')))
      }
    }).catch((error: Error) => { if (!controller.signal.aborted) setMessage(error.message) })
    fetch('/api/performance-research/batches', { signal: controller.signal, cache: 'no-store' }).then(async response => {
      if (!response.ok) throw new Error('无法读取研究批次汇总。')
      const data = await response.json() as { batches: Batch[] }
      if (!controller.signal.aborted) {
        setBatches(data.batches)
        setBatchError('')
      }
    }).catch(() => {
      if (!controller.signal.aborted) {
        setBatches([])
        setBatchError('无法读取研究批次汇总。')
      }
    })
    return () => controller.abort()
  }, [revision, refresh])
  async function confirm(ids: string[]) {
    setBusy(true)
    setMessage('')
    try {
      const response = await fetch(`${API}/confirm`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ plan_ids: ids }),
      })
      const data = await response.json()
      if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '确认研究失败。')
      setSelected([])
      setMessage(`已确认 ${data.jobs.length} 项研究，请到回测任务池查看。`)
      setRefresh(value => value + 1)
    } catch (error) {
      setMessage(error instanceof Error ? error.message : '确认研究失败。')
    } finally {
      setBusy(false)
    }
  }
  return <section className="space-y-2 rounded border border-border p-3" aria-label="策略组合研究计划">
    <h2 className="font-semibold">策略组合研究计划</h2>
    {batchError && <p className="text-sm text-muted" role="status">{batchError}</p>}
    {batches.length > 0 && <div className="space-y-2" aria-label="策略研究批次汇总">
      <h3 className="text-sm font-medium">批次进度</h3>
      <ul className="divide-y divide-border rounded border border-border">{batches.map(batch => <li key={`${batch.batch}/${batch.baseline}/${batch.template}`} className="space-y-1 p-2 text-sm">
        <p className="break-all font-medium">批次 {batch.batch}</p>
        <p className="text-xs text-muted">基准 {batch.baseline} · 卖出模板 {batch.template} · 共 {batch.plans_total} 项</p>
        <p className="text-xs">待确认 {batch.awaiting_confirmation} · 排队 {batch.queued} · 运行 {batch.running} · 回测完成 {batch.succeeded} · 失败 {batch.failed} · 中断 {batch.interrupted} · 取消 {batch.cancelled}</p>
        <p className="text-xs">待审核候选 {batch.candidates_pending} · 仅研究 {batch.candidates_research_only} · 未保留 {batch.candidates_not_retained} · 已审核 {batch.candidates_reviewed} · 筛选失败 {batch.screening_failed}</p>
        {batch.failure_sample && <p className="break-words text-xs text-bear">失败原因示例：{batch.failure_sample}</p>}
      </li>)}</ul>
    </div>}
    {generation && <p className={`text-sm ${generation.status === 'data_insufficient' ? 'text-bear' : 'text-muted'}`} role="status">{generation.reason}</p>}
    {plans.some(plan => plan.research_only || (plan.baselines?.length ?? 0) > 0) && <p className="text-sm text-muted">确认双信号组合时，请一并选中对应的两个单信号对照，或先确认对照。</p>}
    {message && <p role="status">{message}</p>}
    {plans.length === 0 ? <p className="text-muted">暂无可确认的研究计划。</p> : <>
      <button className={classes} disabled={busy || selected.length === 0} onClick={() => void confirm(selected)}>确认所选并入队（{selected.length}）</button>
      <ul className="divide-y divide-border">{plans.map(plan => <li key={plan.id} className="space-y-1 py-2">
        <p>{Object.entries(plan.versions).map(([id, version]) => `${id} #${version}`).join(' 且 ')}</p>
        <p className="text-sm text-muted">{plan.research_only && '现有数据研究 · '}批次 {plan.batch} · 基准 {plan.baseline} · 卖出模板 {plan.template} · {plan.start} 至 {plan.end} · 双侧次日开盘</p>
        {plan.status === 'awaiting_confirmation' ? <div className="flex gap-3">
          <label><input type="checkbox" checked={selected.includes(plan.id)} disabled={busy || (selected.length >= 20 && !selected.includes(plan.id))}
            onChange={e => setSelected(ids => e.target.checked ? [...ids, plan.id] : ids.filter(id => id !== plan.id))} /> 选择本项</label>
          <button className={classes} disabled={busy} onClick={() => void confirm([plan.id])}>确认并入队</button>
        </div> : <div className="space-y-1">
          <Link to="/backtest-tasks" className="text-accent underline">任务 {plan.job_id?.slice(0, 10)} · 查看回测任务池</Link>
          {plan.error && <p className="break-words text-xs text-bear">回测失败：{plan.error}</p>}
          {plan.screening_error && <p className="break-words text-xs text-bear">候选筛选失败：{plan.screening_error}</p>}
          {plan.job_id && plan.status === 'succeeded' && <p><a className="text-accent underline" href={`/api/backtest-jobs/${encodeURIComponent(plan.job_id)}/result`}>查看原报告（JSON）</a></p>}
          {(plan.screening_evidence || !!plan.comparison_plans?.length) && <details>
            <summary className="cursor-pointer text-sm">{plan.screening_evidence?.status === 'not_passed' ? '未保留 · 查看判定依据' : '筛选依据和单信号对照'}</summary>
            {!plan.screening_evidence && !plan.screening_error && plan.status === 'succeeded' && <p className="text-sm text-muted">尚无筛选结论，请核对下方对照任务状态。</p>}
            <ScreeningEvidence evidence={plan.screening_evidence} references={plan.comparison_plans} />
          </details>}
        </div>}
      </li>)}</ul>
    </>}
  </section>
}

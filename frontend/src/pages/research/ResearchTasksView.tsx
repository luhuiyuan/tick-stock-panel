import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link, useSearchParams } from 'react-router-dom'
import { JOB_STATUS_LABEL } from '@/lib/backtestJobs'
import { button, Evidence, field, Field, InferredParameterNotice } from './ResearchLaunch'
import { FactorOverview, StrategyOverview } from './ResearchOverview'
import { panelResearch, researchStates, researchUrl, type Point, type Row, type Value } from './panelResearch'

const active = ['queued', 'running', 'cancelling']
const summary = (state: string) => JOB_STATUS_LABEL[state] ?? state
function Curve({ points }: { points?: Point[] }) {
  if (!points?.length) return <p>无可用账户权益曲线</p>
  const values = points.map(p => p.value)
  const low = Math.min(...values), high = Math.max(...values)
  const coords = values.map((value, i) => `${12 + i * 616 / Math.max(1, values.length - 1)},${12 + (high - value) * 136 / (high - low || 1)}`).join(' ')
  return <figure><svg viewBox="0 0 640 160" role="img" aria-label="账户权益曲线" className="w-full max-w-2xl rounded-btn border border-border text-accent"><polyline fill="none" stroke="currentColor" strokeWidth="2" points={coords} /></svg><figcaption>{points[0].date} 至 {points.at(-1)?.date} · {low.toLocaleString()} – {high.toLocaleString()}</figcaption></figure>
}

function ReportItem({ row, baseline }: { row: Row; baseline?: Record<string, Value> }) {
  const delta = Object.fromEntries(Object.entries(row.parameters ?? {}).filter(([k, v]) => baseline?.[k] !== v).map(([k, v]) => [k, { baseline: baseline?.[k], candidate: v }]))
  const test = row.confirmation_test as { testable?: boolean; valid_sections?: number; reasons?: string[]; p_value?: number; q_value?: number } | undefined
  const coverage = row.coverage as { end_to_end_coverage?: number | null; valid_factor_and_label?: number; expected?: number } | undefined
  return <article className="grid gap-2 rounded-btn border border-border p-3">
    <h3 className="font-semibold">{({ baseline: '账户基线', candidate: '策略候选', factor_independent_confirmation: '样本外独立确认', factor_exploration: '探索（非独立证据）', factor_confirmation_plan: '独立确认计划', factor_exploration_plan: '冻结探索计划' } as Record<string, string>)[row.kind] ?? row.kind}</h3>
    <InferredParameterNotice sources={row.inferred_parameter_sources} />
    {row.parameters && <><Curve points={row.equity_curve?.length ? row.equity_curve : row.research_cash_curve} /><Evidence title="参数差异（相对基线）" value={delta} /><Evidence title="账户原生指标" value={row.stats} /><Evidence title="QD 分数与证据" value={row.qd_scoring} /><Evidence title="分段、盲测与费用压力" value={row.window_report} /></>}
    {coverage && <p>端到端覆盖：{coverage.end_to_end_coverage == null ? '不可判定' : `${(coverage.end_to_end_coverage * 100).toFixed(1)}%`}（{coverage.valid_factor_and_label}/{coverage.expected}）</p>}
    {test && <p>{test.testable ? `可检验 · p=${test.p_value} · q=${test.q_value}` : `不可检验 · ${test.reasons?.join('、')}`} · 有效截面 {test.valid_sections}</p>}
    <Evidence title="候选与方向" value={row.candidate} />
    <Evidence title="覆盖分母与价格/条件覆盖" value={row.coverage} />
    <Evidence title="训练诊断与跨界剔除" value={row.training_diagnostic} />
    <Evidence title="样本外检验明细（未校正时间自相关）" value={row.confirmation_test} />
    <Evidence title="分组期末净值（毛收益、QD 扣费、适用时 A 股扣税口径）" value={row.portfolio_nav} />
    <Evidence title="逐期标签与分组证据" value={row.periods} />
    <Evidence title="同批检验汇总" value={row.confirmation_summary} />
    <Evidence title="锁定计划与数据证据" value={row.plan} />
  </article>
}

function ResearchReport({ id, canCancel }: { id: string; canCancel: boolean }) {
  const [offset, setOffset] = useState(0)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const task = useQuery({ queryKey: ['panel-research', 'job', id], queryFn: () => panelResearch.task(id), retry: false,
    refetchInterval: q => q.state.data && active.includes(q.state.data.state) ? 1500 : false })
  const publication = task.data?.state === 'succeeded'
  const result = useQuery({ queryKey: ['panel-research', 'result', id, offset], queryFn: () => panelResearch.result(id, offset), enabled: publication, retry: false })
  const firstPage = useQuery({ queryKey: ['panel-research', 'result', id, 0], queryFn: () => panelResearch.result(id, 0), enabled: publication && task.data?.category === 'strategy' && offset > 0, retry: false })
  const baseline = (offset === 0 ? result.data : firstPage.data)?.items.find(row => row.kind === 'baseline')
  const cancel = async () => {
    setBusy(true); setError('')
    try { await panelResearch.cancel(id); await task.refetch() }
    catch (e) { setError((e as Error).message) }
    finally { setBusy(false) }
  }
  return <section className="grid gap-3 p-3" aria-label="研究报告">
    <Link to="/backtest-tasks?view=research">返回研究任务</Link>
    <h2 className="text-lg font-semibold">研究报告</h2><p>任务编号：{id}</p>
    {task.data && <p>{task.data.source === 'panel' ? '网页提交' : '外部 Agent 提交'} · {task.data.strategy_id ?? task.data.factor_ids?.join(' + ') ?? '因子研究'} · {task.data.start ?? '—'} 至 {task.data.end ?? '—'}</p>}
    {task.data && <p>{summary(task.data.state)} · 已评价 {task.data.evaluation_calls} 次 {task.data.stop_reason && `· ${task.data.stop_reason}`}</p>}
    {task.data && canCancel && ['queued', 'running'].includes(task.data.state) && <button className={button} disabled={busy} onClick={() => void cancel()}>取消研究任务</button>}
    {(error || task.error || result.error) && <p role="alert">{error || task.error?.message || result.error?.message}</p>}
    {!publication && !task.error && <p>结果尚未发布。</p>}
    {result.data && <><p>结果编号：{result.data.result_id}</p>
      {!!Object.keys(result.data.drafts).length && <Evidence title="外部 DSL 草稿（只读）" value={result.data.drafts} />}
      {task.data?.category === 'strategy' && <StrategyOverview rows={result.data.items} baseline={baseline} job={task.data} />}
      {task.data?.category === 'factor' && <FactorOverview rows={result.data.items} drafts={result.data.drafts} />}
      {result.data.items.map((row, index) => <ReportItem key={offset + index} row={row} baseline={baseline?.parameters} />)}
      <div className="flex gap-2"><button className={button} disabled={!offset} onClick={() => setOffset(offset - 10)}>上一页</button><button className={button} disabled={result.data.next_offset == null} onClick={() => setOffset(result.data!.next_offset!)}>下一页</button></div></>}
  </section>
}

const filters = [
  ['source', '任务来源', [['panel', '网页'], ['external', '外部 Agent']]],
  ['category', '研究类别', [['strategy', '策略进化'], ['factor', '因子研究']]],
  ['status', '任务状态', researchStates.map(s => [s, summary(s)])],
] as const

export function ResearchTasksView() {
  const [params, setParams] = useSearchParams()
  const id = params.get('job_id')
  const caps = useQuery({ queryKey: ['panel-research', 'capabilities'], queryFn: panelResearch.capabilities, retry: false })
  const query = new URLSearchParams()
  for (const [key] of filters) if (params.get(key)) query.set(key, params.get(key)!)
  const offset = Math.max(0, Number.parseInt(params.get('offset') ?? '', 10) || 0)
  query.set('limit', '20'); query.set('offset', String(offset))
  const jobs = useQuery({ queryKey: ['panel-research', 'list', query.toString()], queryFn: () => panelResearch.list(query), enabled: !id && !!caps.data, retry: false, refetchInterval: 3000 })
  if (id && caps.data) return <ResearchReport key={id} id={id} canCancel={caps.data.cancel_enabled} />
  const patch = (key: string, value: string) => {
    const next = new URLSearchParams(params)
    if (key !== 'offset') next.delete('offset')
    if (value) next.set(key, value); else next.delete(key)
    setParams(next)
  }
  return <section className="grid gap-3 p-3" aria-label="研究任务池">
    <Link to="/backtest-tasks">返回旧回测任务</Link><h2 className="text-lg font-semibold">研究任务</h2>
    {caps.error && <p role="status">研究任务不可用，或需要有效的面板会话。</p>}
    {caps.data && <><div className="flex flex-wrap gap-2">{filters.map(([name, label, options]) => <Field key={name} label={label}><select className={field} value={params.get(name) ?? ''} onChange={e => patch(name, e.target.value)}><option value="">全部</option>{options.map(([k, v]) => <option value={k} key={k}>{v}</option>)}</select></Field>)}</div>
      {jobs.error && <p role="alert">{jobs.error.message}</p>}
      {jobs.data && <><p>共 {jobs.data.total} 项</p><ul className="grid gap-2">{jobs.data.items.map(job => <li key={job.id} className="rounded-btn border border-border p-2"><Link className="text-accent" to={researchUrl(job.id)}>{job.strategy_id ?? job.factor_ids?.join(' + ') ?? '因子研究'} · {job.id}</Link><p>{job.source === 'panel' ? '网页' : '外部 Agent'} · {job.category === 'strategy' ? '策略进化' : '因子研究'} · {summary(job.state)} · {job.start ?? '—'} 至 {job.end ?? '—'}</p></li>)}</ul>
        <div className="flex gap-2"><button className={button} disabled={!offset} onClick={() => patch('offset', String(Math.max(0, offset - 20)))}>上一页</button><button className={button} disabled={offset + 20 >= jobs.data.total} onClick={() => patch('offset', String(offset + 20))}>下一页</button></div></>}
    </>}
  </section>
}

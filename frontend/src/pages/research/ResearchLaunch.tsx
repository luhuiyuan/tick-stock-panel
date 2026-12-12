import { useState, type FormEvent, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { api } from '@/lib/api'
import { panelResearch, researchUrl, type Category, type Plan, type Value } from './panelResearch'

export const field = 'rounded-btn border border-border bg-surface px-2 py-1 text-foreground'
export const button = 'rounded-btn border border-border bg-surface px-3 py-1.5 hover:text-accent disabled:opacity-50'
export function Field({ label, children }: { label: string; children: ReactNode }) {
  return <label className="grid gap-1 text-sm">{label}{children}</label>
}
export function InferredParameterNotice({ sources }: { sources?: import('./panelResearch').InferredSources }) {
  const entries = Object.entries(sources ?? {})
  if (!entries.length) return null
  return <p>使用 QD 规则推断的参数：{entries.map(([name, source]) => `${name}（${[source.source === 'qd_inferred' && '范围', source.step_source === 'qd_inferred' && '步长'].filter(Boolean).join('、')}）`).join('、')}。推断不代表人工审核。</p>
}

export function Evidence({ title, value }: { title: string; value: unknown }) {
  if (value == null) return null
  return <details className="rounded-btn border border-border p-2"><summary>{title}</summary><pre className="max-h-80 overflow-auto whitespace-pre-wrap break-all text-xs">{JSON.stringify(value, null, 2)}</pre></details>
}

export function ResearchLaunch({ category }: { category: Category }) {
  const [params] = useSearchParams()
  const navigate = useNavigate()
  const [jobId, setJobId] = useState(params.get('snapshotJob') ?? '')
  const [nodeId, setNodeId] = useState(params.get('snapshotNode') ?? '')
  const [snapshotRef, setSnapshotRef] = useState(() => jobId && nodeId ? { jobId, nodeId } : null)
  const caps = useQuery({ queryKey: ['panel-research', 'capabilities'], queryFn: panelResearch.capabilities, retry: false })
  const snapshot = useQuery({ queryKey: ['panel-research', 'snapshot', snapshotRef],
    queryFn: () => api.engineJobSnapshot(snapshotRef!.jobId, snapshotRef!.nodeId), enabled: !!snapshotRef && !!caps.data?.submission_enabled, retry: false })
  const ref = snapshot.data?.backtest && snapshotRef && { snapshot_id: snapshot.data.snapshot_id, job_id: snapshotRef.jobId, node_id: snapshotRef.nodeId }
  return <section className="grid max-w-5xl gap-3 overflow-auto p-3" aria-label={category === 'strategy' ? '策略进化' : '因子研究'}>
    <h2 className="text-lg font-semibold">{category === 'strategy' ? '策略进化' : '因子研究'}</h2>
    <Link to="/backtest-tasks?view=research">研究任务池</Link>
    {!caps.data?.submission_enabled ? <p role="status">{caps.isPending ? '正在检查研究能力…' : '研究提交未启用，或需要有效的面板会话。'}</p> : <>
      <p>使用 <Link className="text-accent" to="/research/engines">引擎研究</Link> 中已发布的日 K 与复权快照。</p>
      <div className="flex flex-wrap items-end gap-2">
        <Field label="快照任务编号"><input className={field} value={jobId} onChange={e => { setJobId(e.target.value); setSnapshotRef(null) }} /></Field>
        <Field label="快照节点编号"><input className={field} value={nodeId} onChange={e => { setNodeId(e.target.value); setSnapshotRef(null) }} /></Field>
        <button type="button" className={button} disabled={!jobId.trim() || !nodeId.trim()} onClick={() => setSnapshotRef({ jobId: jobId.trim(), nodeId: nodeId.trim() })}>读取已发布快照</button>
      </div>
      {snapshot.error && <p role="alert">{snapshot.error.message}</p>}
      {snapshot.data && !snapshot.data.backtest && <p role="alert">该快照没有受支持的日 K 和复权范围。</p>}
      {ref && snapshot.data?.backtest && <FrozenForm key={`${category}:${ref.snapshot_id}:${ref.job_id}:${ref.node_id}`} category={category} scope={snapshot.data.backtest} snapshotRef={ref} onResult={id => navigate(researchUrl(id))} />}
    </>}
  </section>
}

function FrozenForm({ category, scope, snapshotRef, onResult }: { category: Category; scope: { start: string; end: string; symbols: string[] }; snapshotRef: object; onResult: (id: string) => void }) {
  const [strategy, setStrategy] = useState('')
  const [method, setMethod] = useState('explicit')
  const [objective, setObjective] = useState('balanced')
  const [window, setWindow] = useState('full')
  const [trials, setTrials] = useState(3)
  const [axes, setAxes] = useState<string[]>([])
  const [candidates, setCandidates] = useState<Record<string, Value>[]>([{}])
  const [mode, setMode] = useState('exploration')
  const [series, setSeries] = useState('')
  const [holding, setHolding] = useState(5)
  const [selected, setSelected] = useState<Record<string, 'positive' | 'negative'>>({})
  const [combos, setCombos] = useState<Record<string, number>[]>([])
  const [factor, setFactor] = useState('')
  const [plan, setPlan] = useState<Plan>()
  const [key, setKey] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const strategies = useQuery({ queryKey: ['panel-research', 'strategies'], queryFn: () => api.strategyList('stock'), enabled: category === 'strategy', retry: false })
  const factors = useQuery({ queryKey: ['panel-research', 'factors'], queryFn: () => api.factorLibrary('stock'), enabled: category === 'factor', retry: false })
  const domain = useQuery({ queryKey: ['panel-research', 'parameters', strategy], queryFn: () => panelResearch.parameters(strategy), enabled: !!strategy, retry: false })
  const parameters = Object.entries(domain.data?.parameter_domain.parameters ?? {}).filter(([, meta]) => meta.optimizable)
  const ids = Object.keys(selected)
  const reset = () => { setPlan(undefined); setError('') }
  const run = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    const base = { snapshot_ref: snapshotRef, start: data.get('start'), end: data.get('end'), symbols: data.getAll('symbol') }
    const body = category === 'strategy' ? { ...base, strategy_id: strategy, expected_strategy_version: domain.data?.strategy_version,
      objective, evaluation_mode: window, ...(method === 'explicit' ? { candidates } : { search_method: method, search_parameters: axes, trials }) }
      : { ...base, factor_ids: ids, factor_mode: mode, ...(series ? { research_series: series } : {}),
        factor_exploration: { directions: selected, holding_period: holding, combinations: combos } }
    setBusy(true); reset()
    try { setPlan(await panelResearch.preflight(body)); setKey(crypto.randomUUID()) }
    catch (e) { setError((e as Error).message) }
    finally { setBusy(false) }
  }
  const confirm = async () => {
    if (!plan || busy) return
    setBusy(true); setError('')
    try { onResult((await panelResearch.submit(plan.plan_id, key)).id) }
    catch (e) { setError((e as Error).message) }
    finally { setBusy(false) }
  }
  return <form className="grid gap-3" onChange={reset} onSubmit={run}>
    <fieldset disabled={busy} className="grid gap-2 rounded-btn border border-border p-3">
      <legend>冻结输入</legend>
      <p className="text-xs break-all">快照适用范围：{scope.start} 至 {scope.end} · {scope.symbols.length} 标的</p>
      <div className="flex flex-wrap gap-2">
        <Field label="起始日期"><input className={field} type="date" name="start" defaultValue={scope.start} min={scope.start} max={scope.end} required /></Field>
        <Field label="结束日期"><input className={field} type="date" name="end" defaultValue={scope.end} min={scope.start} max={scope.end} required /></Field>
      </div>
      <div className="flex max-h-32 flex-wrap gap-2 overflow-auto" aria-label="快照标的">{scope.symbols.map((symbol, i) => <label key={symbol}><input type="checkbox" name="symbol" value={symbol} defaultChecked={i < 10} /> {symbol}</label>)}</div>
      {category === 'strategy' ? <>
        <Field label="研究策略"><select className={field} value={strategy} required onChange={e => { setStrategy(e.target.value); setAxes([]); setCandidates([{}]) }}><option value="">选择策略</option>{strategies.data?.strategies.filter(s => s.execution_backend === 'matrix_native' && !s.research_only).map(s => <option key={s.id} value={s.id}>{s.name} · {s.id}</option>)}</select></Field>
        <div className="flex flex-wrap gap-2">
          <Field label="候选方式"><select className={field} value={method} onChange={e => setMethod(e.target.value)}><option value="explicit">显式候选</option><option value="grid">网格搜索</option><option value="random">分层随机</option><option value="tpe">TPE</option></select></Field>
          <Field label="排名目标"><select className={field} value={objective} onChange={e => setObjective(e.target.value)}><option value="balanced">综合</option><option value="return">账户收益</option><option value="drawdown">回撤</option></select></Field>
          <Field label="评价区间"><select className={field} value={window} onChange={e => setWindow(e.target.value)}><option value="full">整段探索</option><option value="segmented">分段、盲测与费用压力</option></select></Field>
          {method !== 'explicit' && <Field label="最多试验数"><input type="number" className={field} min="1" max="8" value={trials} onChange={e => setTrials(e.target.valueAsNumber)} required /></Field>}
        </div>
        {domain.error && <p role="alert">{domain.error.message}</p>}
        {method === 'explicit' ? candidates.map((candidate, i) => <div className="flex flex-wrap items-end gap-2" key={i}>
          {parameters.map(([name, meta]) => <Field key={name} label={`候选 ${i + 1} · ${name}（基线 ${meta.baseline}）`}>
            {meta.options ? <select className={field} value={name in candidate ? JSON.stringify(candidate[name]) : ''} onChange={e => setCandidates(prev => prev.map((row, j) => { if (j !== i) return row; const next = { ...row }; if (e.target.value) next[name] = JSON.parse(e.target.value); else delete next[name]; return next }))}><option value="">沿用基线</option>{meta.options.map(value => <option key={String(value)} value={JSON.stringify(value)}>{String(value)}</option>)}</select>
              : <input className={field} type="number" value={(candidate[name] as number | undefined) ?? ''} min={meta.min} max={meta.max} step={meta.step ?? 'any'} onChange={e => setCandidates(prev => prev.map((row, j) => { if (j !== i) return row; const next = { ...row }; if (e.target.value === '') delete next[name]; else next[name] = e.target.valueAsNumber; return next }))} />}
          </Field>)}
          {candidates.length > 1 && <button type="button" className={button} onClick={() => { setCandidates(candidates.filter((_, j) => i !== j)); reset() }}>移除候选 {i + 1}</button>}
        </div>) : <div className="flex flex-wrap gap-2">{parameters.map(([name]) => <label key={name}><input type="checkbox" checked={axes.includes(name)} onChange={e => setAxes(e.target.checked ? [...axes, name] : axes.filter(n => n !== name))} /> {name}</label>)}</div>}
        {method === 'explicit' && parameters.length > 0 && <button type="button" className={button} onClick={() => { setCandidates([...candidates, {}]); reset() }} disabled={candidates.length >= 8}>增加显式候选</button>}
      </> : <>
        <div className="flex flex-wrap items-end gap-2">
          <Field label="因子模式"><select className={field} value={mode} onChange={e => setMode(e.target.value)}><option value="exploration">探索</option><option value="independent_confirmation">严格独立确认</option></select></Field>
          <Field label="研究系列"><input className={field} value={series} pattern={'[A-Za-z0-9][A-Za-z0-9_.\\-]{0,63}'} required={mode === 'independent_confirmation'} onChange={e => setSeries(e.target.value)} /></Field>
          <Field label="持有期"><input type="number" className={field} min="1" max="60" value={holding} required onChange={e => setHolding(e.target.valueAsNumber)} /></Field>
          <Field label="已有因子"><select className={field} value={factor} onChange={e => setFactor(e.target.value)}><option value="">选择已有因子</option>{factors.data?.factors.filter(f => !f.archived && !ids.includes(f.id)).map(f => <option key={f.id} value={f.id}>{f.label} · {f.id}</option>)}</select></Field>
          <button type="button" className={button} disabled={!factor || ids.length >= 8} onClick={() => { setSelected({ ...selected, [factor]: 'positive' }); setFactor(''); reset() }}>加入候选</button>
        </div>
        {ids.map(id => <div className="flex items-end gap-2" key={id}><Field label={`${id} 方向`}><select className={field} value={selected[id]} onChange={e => setSelected({ ...selected, [id]: e.target.value as 'positive' | 'negative' })}><option value="positive">正向</option><option value="negative">负向</option></select></Field><button type="button" className={button} onClick={() => { const next = { ...selected }; delete next[id]; setSelected(next); setCombos(combos.filter(c => !(id in c))); reset() }}>移除 {id}</button></div>)}
        {combos.map((combo, i) => <div className="flex flex-wrap items-end gap-2" key={i}>{Object.entries(combo).map(([id, weight]) => <Field key={id} label={`组合 ${i + 1} · ${id} 权重`}><input type="number" className={field} min="0.000001" step="any" required value={weight} onChange={e => setCombos(combos.map((row, j) => j === i ? { ...row, [id]: e.target.valueAsNumber } : row))} /></Field>)}<button type="button" className={button} onClick={() => { setCombos(combos.filter((_, j) => j !== i)); reset() }}>移除组合 {i + 1}</button></div>)}
        <button type="button" className={button} disabled={ids.length < 2 || ids.length + combos.length >= 8} onClick={() => { setCombos([...combos, Object.fromEntries(ids.map(id => [id, 1]))]); reset() }}>以所选因子增加固定组合</button>
      </>}
      {(strategies.error || factors.error) && <p role="alert">{(strategies.error ?? factors.error)?.message}</p>}
      <button type="submit" className={button} disabled={category === 'strategy' ? !domain.data || (method === 'explicit' ? candidates.some(row => !Object.keys(row).length) : !axes.length) : !ids.length}>预检研究</button>
    </fieldset>
    {error && <p role="alert" className="text-danger">{error}</p>}
    {plan && <section className="grid gap-2 rounded-btn border border-border p-3" aria-label="冻结计划">
      <strong>冻结计划 · 最多 {plan.evaluation_calls} 次评价</strong>
      {plan.recommendation_budget?.status === 'budget_below_minimum' && <p role="status">当前使用隔离验证配额，本计划最多评价 {plan.recommendation_budget.maximum_trials} 个候选；达到 {plan.recommendation_budget.minimum_trials} 次才进入推荐判定。排名、盲测与费用压力结果仍会报告。</p>}
      <Evidence title="请求、输入版本和预算" value={{ request: plan.request, versions: plan.input_versions, budget: plan.budget }} />
      <InferredParameterNotice sources={plan.inferred_parameter_sources} />
      <Evidence title="冻结窗口和候选" value={plan.strategy_windows ?? plan.factor_confirmation_plan ?? plan.factor_exploration_plan} />
      <button type="button" className={button} disabled={busy} onClick={() => void confirm()}>确认提交研究</button>
    </section>}
  </form>
}

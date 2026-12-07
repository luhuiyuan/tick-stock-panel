import { useState } from 'react'
import { Link } from 'react-router-dom'
import { formatMetric, ScreeningEvidence, type ComparisonPlan, type Evidence } from './ScreeningEvidence'

export type Candidate = {
  id: string; job_id: string; state: 'pending' | 'approved' | 'rejected' | 'archived' | 'research_only'; submitted_at: string
  strategy_id?: string; formal_job_id?: string; research_only?: boolean; locked_config: Record<string, unknown>
  versions: Record<string, string>; baseline: string; template: string
  evidence: Evidence; comparison_plans?: ComparisonPlan[]
}
const status = { pending: '待审核', approved: '已入库', rejected: '已拒绝', archived: '已归档', research_only: '仅研究' }
export function CandidateReview({ candidates, refresh }: { candidates: Candidate[]; refresh: () => void }) {
  const [filter, setFilter] = useState<Candidate['state'] | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [approval, setApproval] = useState<{ id: string; name: string } | null>(null)
  const activeFilter = filter ?? 'pending'
  const rows = candidates.filter(item => item.state === activeFilter)
  async function review(id: string, action: string, name = '') {
    setBusy(true)
    setError('')
    try {
      const response = await fetch(`/api/performance-research/candidates/${encodeURIComponent(id)}${action === 'approve' ? '/approve' : ''}`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(action === 'approve' ? { name } : { action }),
      })
      if (!response.ok) {
        const body = await response.json()
        throw new Error(typeof body.detail === 'string' ? body.detail : '审核操作失败。')
      }
      setApproval(null)
      refresh()
    } catch (e) {
      setError(e instanceof Error ? e.message : '审核操作失败。')
    } finally { setBusy(false) }
  }
  return <section className="space-y-3" aria-label="候选审核">
    <label>审核状态 <select value={activeFilter} onChange={e => setFilter(e.target.value as Candidate['state'])}>
      {Object.entries(status).map(([key, value]) => <option key={key} value={key}>{value}</option>)}
    </select></label>
    {error && <p role="alert">{error}</p>}
    {rows.length === 0 ? <p>暂无{status[activeFilter]}候选。</p> : <ul className="space-y-2">{rows.map(item => <li key={item.id} className="rounded border border-border p-3">
      <details><summary className="cursor-pointer space-y-1">
        <span className="font-medium">{Object.entries(item.versions).map(([signal, version]) => `${signal} #${version}`).join(' 且 ')}</span>
        <span className="block text-sm text-muted">{item.research_only ? '现有数据研究' : '自动组合研究'} · 首次送审 {new Date(item.submitted_at).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai' })}</span>
        <span className="block text-sm">平均交易收益 {formatMetric('avg_return', item.evidence.metrics?.avg_return)} · 中位数 {formatMetric('median_return', item.evidence.metrics?.median_return)} · 胜率 {formatMetric('win_rate', item.evidence.metrics?.win_rate)} · 有效交易 {formatMetric('n_trades', item.evidence.metrics?.n_trades)}</span>
      </summary>
        <p>基准 {item.baseline} · 卖出模板 {item.template} · 双侧次日开盘 · 研究成绩，不是最终验证</p>
        {item.state === 'research_only' && <p>现有数据研究 · 不可入库</p>}
        <ScreeningEvidence evidence={item.evidence} references={item.comparison_plans} />
        {item.research_only
          ? <a className="text-accent underline" href={`/api/backtest-jobs/${encodeURIComponent(item.job_id)}/result`}>打开原报告（JSON）</a>
          : <Link className="text-accent underline" to={`/backtest?tab=strategy&job_id=${encodeURIComponent(item.job_id)}`}>打开原报告</Link>}
        <details className="my-2"><summary>锁定回测输入</summary>
          <pre className="max-h-60 overflow-auto text-xs">{JSON.stringify(item.locked_config, null, 2)}</pre>
        </details>
        {item.formal_job_id && <p><Link className="text-accent underline" to={`/backtest?tab=strategy&job_id=${encodeURIComponent(item.formal_job_id)}`}>查看独立的正式初检任务</Link></p>}
        {item.state === 'pending' && approval?.id === item.id && <form className="my-2 flex flex-wrap gap-2" onSubmit={event => {
          event.preventDefault()
          void review(item.id, 'approve', approval.name)
        }}>
          <label>正式策略名称 <input maxLength={120} value={approval.name} onChange={event => setApproval({ id: item.id, name: event.target.value })} /></label>
          <button type="submit" disabled={busy}>确认入库</button>
          <button type="button" disabled={busy} onClick={() => setApproval(null)}>取消</button>
        </form>}
        <div className="mt-3 flex flex-wrap gap-3">
          {item.state === 'pending' && <button disabled={busy} className="rounded border border-border px-2" onClick={() => setApproval({ id: item.id, name: Object.keys(item.versions).join(' 且 ') })}>批准入库</button>}
          {item.state === 'pending' && <button disabled={busy} className="rounded border border-border px-2" onClick={() => void review(item.id, 'reject')}>拒绝</button>}
          <button disabled={busy} className="rounded border border-border px-2" onClick={() => void review(item.id, item.state === 'archived' ? 'restore' : 'archive')}>{item.state === 'archived' ? '恢复' : '归档'}</button>
        </div>
      </details>
    </li>)}</ul>}
  </section>
}

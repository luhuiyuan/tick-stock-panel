import type { Job, Point, Row } from './panelResearch'

type Series = { name: string; points: Point[] }
const palette = ['#00a0b0', '#c8553d', '#799720', '#8863c8', '#da9d00', '#367bd3', '#bb559f', '#607d8b', '#ad6452']
const fmt = (n?: number | null, unit = '') => n == null || !Number.isFinite(n) ? '—' : `${n.toFixed(3)}${unit}`
const statuses: Record<string, string> = {passed: '通过', recommended: '推荐', not_met: '未达到', insufficient: '证据不足', not_applicable: '不适用', complete: '已完成', not_run: '未运行'}
const statusLabel = (status?: string) => status ? (statuses[status] ?? status) : '未知'

function CompareChart({ title, series }: { title: string; series: Series[] }) {
  const valid = series.map((line, i) => ({ ...line, color: palette[i % palette.length], points: line.points.filter(p => Number.isFinite(p.value) && p.date) })).filter(line => line.points.length)
  if (!valid.length) return <p>{title}：无可用曲线</p>
  const dates = [...new Set(valid.flatMap(line => line.points.map(p => p.date)))].sort()
  const axis = new Map(dates.map((date, i) => [date, 58 + i * 552 / Math.max(1, dates.length - 1)]))
  const values = valid.flatMap(line => line.points.map(p => p.value))
  const lo = Math.min(...values), hi = Math.max(...values)
  return <figure aria-label={title} className="grid gap-1"><figcaption className="font-medium">{title}</figcaption>
    <svg viewBox="0 0 630 160" role="img" aria-label={title} className="w-full max-w-3xl rounded-btn border border-border">
      <text x="5" y="17" fontSize="10" fill="currentColor">{fmt(hi)}</text><text x="5" y="145" fontSize="10" fill="currentColor">{fmt(lo)}</text>
      {valid.map(line => <polyline key={line.name} fill="none" stroke={line.color} strokeWidth="2" points={line.points.map(p => `${axis.get(p.date)},${lo === hi ? 80 : 12 + (hi - p.value) * 132 / (hi - lo)}`).join(' ')} />)}
    </svg><p className="text-xs">{dates[0]} 至 {dates.at(-1)}</p><ul className="flex flex-wrap gap-3 text-sm">{valid.map(line => <li key={line.name}><span aria-hidden style={{ color: line.color }}>● </span>{line.name}</li>)}</ul></figure>
}

export function strategyOrigin(job: Job, row: Row) {
  if (row.kind === 'baseline') return '原始基线'
  if (job.candidate_method === 'explicit') return job.source === 'external' ? '外部显式提案' : '网页显式提案'
  if (['grid', 'random', 'tpe'].includes(job.candidate_method ?? '')) return `程序搜索 · ${job.candidate_method!.toUpperCase()}`
  return '候选来源未知'
}

export function factorOrigin(row: Row, drafts: object) {
  const candidate = row.candidate
  if (candidate?.kind === 'combination') {
    const members = candidate.members ?? []
    const name = members.map(m => `${m.factor_id} (${m.weight_fraction ?? m.weight}${Object.hasOwn(drafts, m.factor_id) ? '，DSL 草稿' : ''})`).join(' + ')
    return { name: name || '组合', origin: '固定组合（归一权重）' }
  }
  const id = candidate?.factor_id
  return { name: id ?? '未记录因子', origin: !id ? '候选来源未知' : Object.hasOwn(drafts, id) ? '外部 DSL 草稿' : id.startsWith('draft_') ? '草稿来源未核实' : '已有因子' }
}

export function StrategyOverview({ rows, baseline, job }: { rows: Row[]; baseline?: Row; job: Job }) {
  const ranked = rows.filter(row => row.kind === 'candidate').sort((a, b) => (a.qd_scoring?.rank ?? Infinity) - (b.qd_scoring?.rank ?? Infinity))
  const tableRows = [...(baseline ? [baseline] : []), ...ranked]
  const names = tableRows.map((row, i) => row.kind === 'baseline' ? '原始基线' : row.qd_scoring?.rank != null ? `第 ${row.qd_scoring.rank} 名 · ${i + 1}` : `未排名候选 ${i + 1}`)
  const report = baseline?.window_report
  const comparisonPeriod = report?.plan?.mode === 'segmented' ? '基线与候选账户权益（开发段；分段排名按验证窗评分）' : '基线与候选账户权益（已归档评价区间）'
  return <section className="grid gap-3" aria-label="策略表现概览">
    <div className="overflow-auto"><table className="w-full min-w-max text-left text-sm"><caption className="text-left font-semibold">策略候选排名</caption><thead><tr>{['候选', '候选来源', '评分', '评分较基线', '评分区间收益', '评分区间最大回撤'].map(title => <th scope="col" className="px-2" key={title}>{title}</th>)}</tr></thead><tbody>
      {tableRows.map((row, i) => <tr key={row.run_id ?? i} className="border-t border-border"><th scope="row" className="px-2">{names[i]}</th><td>{strategyOrigin(job, row)}</td><td>{fmt(row.qd_scoring?.score)}</td><td>{fmt(row.qd_scoring?.delta_vs_baseline, row.qd_scoring?.units?.score === 'percentage_points' ? ' 个百分点' : '')}</td><td>{fmt(row.qd_scoring?.inputs?.return_pct, '%')}</td><td>{fmt(row.qd_scoring?.inputs?.max_drawdown_pct, '%')}</td></tr>)}
    </tbody></table></div>
    <CompareChart title={comparisonPeriod} series={tableRows.map((row, i) => ({ name: names[i], points: row.equity_curve?.length ? row.equity_curve : row.research_cash_curve ?? [] }))} />
    {report && <section className="grid gap-1 rounded-btn border border-border p-2" aria-label="稳健性与费用压力"><h3 className="font-semibold">稳健性与费用压力</h3>
      <p>盲测：{statusLabel(report.recommendation?.blind_passed?.status)} · 盲测优于基线：{statusLabel(report.recommendation?.blind_improved?.status)} · 推荐判定：{statusLabel(report.recommendation?.status)}</p>
      <ul className="flex flex-wrap gap-3">{report.cost_stress?.map(stage => <li key={stage.multiplier}>{stage.multiplier}×：{fmt(stage.net_return_pct, '%')}（{statusLabel(stage.status)}）</li>)}</ul>
    </section>}
  </section>
}

function factorMode(row: Row) {
  if (row.kind === 'factor_independent_confirmation') return '样本外独立确认'
  if (row.kind === 'factor_exploration') return '探索（非独立证据）'
  return '评价模式未知'
}

function factorCurves(row: Row) {
  const lines = new Map<string, Point[]>()
  for (const period of row.periods ?? []) {
    if (!period.exit) continue
    for (const group of period.groups ?? []) {
      if (typeof group.qd_net_nav !== 'number' || !Number.isFinite(group.qd_net_nav)) continue
      const points = lines.get(group.group) ?? []
      points.push({ date: period.exit, value: group.qd_net_nav })
      lines.set(group.group, points)
    }
  }
  return lines
}

export function FactorOverview({ rows, drafts }: { rows: Row[]; drafts: object }) {
  const factors = rows.filter(row => row.candidate).map(row => {
    const lines = factorCurves(row)
    const group = row.effective_groups ?? [...lines.keys()].map(Number).filter(Number.isInteger).sort((a, b) => b - a)[0]
    return { row, ...factorOrigin(row, drafts), mode: factorMode(row), lines, finalNav: lines.get(String(group))?.at(-1)?.value }
  })
  if (!factors.length) return null
  return <section className="grid gap-3" aria-label="因子表现概览">
    <div className="overflow-auto"><table className="w-full min-w-max text-left text-sm"><caption className="text-left font-semibold">因子与固定组合对照</caption><thead><tr>{['候选', '候选来源', '评价模式', '平均 Rank IC', '有效截面', '端到端覆盖', '最高有效分组 QD 期末净值'].map(title => <th scope="col" className="px-2" key={title}>{title}</th>)}</tr></thead><tbody>
      {factors.map(({row, name, origin, mode, finalNav}, i) => <tr key={i} className="border-t border-border"><th scope="row" className="px-2">{name}</th><td>{origin}</td><td>{mode}</td><td>{fmt(row.mean_rank_ic)}</td><td>{row.valid_rank_ic_sections ?? '—'}</td><td>{fmt(row.coverage?.end_to_end_coverage == null ? null : row.coverage.end_to_end_coverage * 100, '%')}</td><td>{fmt(finalNav)}</td></tr>)}
    </tbody></table></div>
    {factors.map(({name, mode, lines}, i) => <CompareChart key={i} title={`${name} · ${mode} · 分组 QD 扣费净值`} series={[...lines].map(([group, points]) => ({name: group === 'baseline' ? '等权基准' : `分组 ${group}`, points}))} />)}
  </section>
}

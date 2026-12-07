export type Evidence = {
  status: 'passed' | 'not_passed' | 'insufficient_evidence'
  metrics: Record<string, number | null> | null
  comparisons: { key: string; actual: number; minimum: number; passed: boolean }[]
}
export type ComparisonPlan = { id: string; job_id: string | null; status: string; versions: Record<string, string> }

const fields: Record<string, string> = {
  n_trades: '有效交易数', n_days: '有效退出日', avg_return: '平均交易收益', median_return: '中位数收益',
  win_rate: '胜率', profit_factor: '盈亏比', avg_duration: '平均持有天数',
}
const percent = new Set(['avg_return', 'median_return', 'win_rate'])
const conclusion = { passed: '研究达标', not_passed: '未达到保留条件', insufficient_evidence: '证据不足，无法判定' }
const taskStatus: Record<string, string> = {
  awaiting_confirmation: '待确认', queued: '排队中', running: '运行中', cancelling: '正在取消',
  failed: '失败', interrupted: '已中断', cancelled: '已取消', unavailable: '不可用',
}

export function formatMetric(key: string, value?: number | null) {
  if (value == null || !Number.isFinite(value)) return '—'
  return percent.has(key) ? `${(value * 100).toFixed(2)}%` : Number.isInteger(value) ? String(value) : value.toFixed(2)
}

export function ScreeningEvidence({ evidence, references = [] }: { evidence?: Evidence | null; references?: ComparisonPlan[] }) {
  return <div className="space-y-2 text-sm">
    {evidence && <p className="font-medium">{conclusion[evidence.status]} · 全量机会统计，不是账户净值</p>}
    {references.length > 0 && <ul className="space-y-1" aria-label="单信号对照">
      {references.map((ref, index) => <li key={ref.id}>对照 {index + 1}：{Object.entries(ref.versions).map(([signal, version]) => `${signal} #${version}`).join(' 且 ') || '—'} · {ref.status === 'succeeded' && ref.job_id
        ? <a className="text-accent underline" href={`/api/backtest-jobs/${encodeURIComponent(ref.job_id)}/result`}>查看对照报告（JSON）</a>
        : taskStatus[ref.status] ?? '暂无报告'}</li>)}
    </ul>}
    {!!evidence?.comparisons.length && <div className="overflow-x-auto">
      <table className="w-full text-left"><thead><tr><th scope="col">条件</th><th scope="col">实际值</th><th scope="col">门槛</th><th scope="col">结论</th></tr></thead>
        <tbody>{evidence.comparisons.map(check => {
          const [first, second] = check.key.split('.')
          const metric = second ?? first
          const prefix = second ? `对照 ${first.split('_')[1]} · ` : ''
          return <tr key={check.key}><th scope="row">{prefix}{fields[metric] ?? metric}</th>
            <td>{formatMetric(metric, check.actual)}</td><td>{formatMetric(metric, check.minimum)}</td><td>{check.passed ? '达标' : '未达标'}</td></tr>
        })}</tbody>
      </table>
    </div>}
  </div>
}

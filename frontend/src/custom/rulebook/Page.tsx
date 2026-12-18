import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Play, Plus, RefreshCw, RotateCcw, Settings2, Sparkles, Trash2, AlertTriangle } from 'lucide-react'
import { api } from '@/lib/api'
import type {
  RulebookCandidate, RulebookCondition, RulebookDaily, RulebookMetrics,
  RulebookPortfolio, RulebookRule, RulebookVersion, RulebookWeightRow,
} from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { PageHeader } from '@/components/PageHeader'
import { Modal } from '@/components/Modal'
import { Skeleton } from '@/components/data/Skeleton'
import { toast } from '@/components/Toast'

type Tab = 'daily' | 'rules' | 'candidates' | 'weights' | 'portfolio'

const TABS: { id: Tab; label: string }[] = [
  { id: 'daily', label: '每日清单' },
  { id: 'rules', label: '规则与信号库' },
  { id: 'candidates', label: '候选审核' },
  { id: 'weights', label: '权重历史' },
  { id: 'portfolio', label: '模拟组合' },
]

const TYPE_LABEL: Record<string, string> = {
  hard_rule: '硬规则', soft_rule: '软规则', buy_signal: '买入信号',
  sell_signal: '卖出信号', risk_sell: '风控卖出',
}
const STATUS_LABEL: Record<string, string> = {
  active: '生效中', candidate: '候选中', disabled: '已停用', pending_eval: '待评估',
  pending_confirm: '待确认', rejected: '未达标', rejected_by_user: '已拒绝',
  evaluating: '评估中',
}
const CATEGORY_LABEL: Record<string, string> = {
  hard_rule: '硬规则剔除', soft_threshold: '软规则分数不足', top_n: '排名未进前 N',
}
const SOURCE_LABEL: Record<string, string> = {
  面板录入: '面板录入', 对话转写: '对话转写', MCP: 'MCP', 种子规则: '种子规则',
}

function pct(v: unknown, digits = 2): string {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '—'
  return `${(Number(v) * 100).toFixed(digits)}%`
}
function num(v: unknown, digits = 3): string {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '—'
  return Number(v).toFixed(digits)
}
function int(v: unknown): string {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '—'
  return String(Math.round(Number(v)))
}
function Badge({ children, tone = 'muted' }: { children: React.ReactNode; tone?: 'accent' | 'warn' | 'muted' | 'danger' | 'ok' }) {
  const cls = {
    accent: 'bg-accent/10 text-accent border-accent/20',
    warn: 'bg-amber-400/10 text-amber-500 border-amber-400/20',
    danger: 'bg-red-500/10 text-red-400 border-red-500/20',
    ok: 'bg-emerald-500/10 text-emerald-500 border-emerald-500/20',
    muted: 'bg-muted/10 text-muted border-border',
  }[tone]
  return <span className={`inline-flex items-center rounded border px-1.5 py-0.5 text-[10px] font-medium whitespace-nowrap ${cls}`}>{children}</span>
}
function MetricBox({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="rounded-btn border border-border bg-surface px-3 py-2" title={hint}>
      <div className="text-[10px] text-muted">{label}</div>
      <div className="mt-0.5 font-mono text-sm font-semibold text-foreground">{value}</div>
    </div>
  )
}
function EmptyBox({ title, desc, action }: { title: string; desc?: string; action?: React.ReactNode }) {
  return (
    <div className="flex flex-col items-center justify-center gap-2 rounded-card border border-dashed border-border bg-surface/40 px-4 py-10 text-center">
      <div className="text-sm font-medium text-secondary">{title}</div>
      {desc && <div className="max-w-lg text-xs text-muted">{desc}</div>}
      {action}
    </div>
  )
}

export function Rulebook() {
  const qc = useQueryClient()
  const [tab, setTab] = useState<Tab>('daily')
  const [settingsOpen, setSettingsOpen] = useState(false)
  const overview = useQuery({
    queryKey: QK.rulebookOverview,
    queryFn: api.rulebookOverview,
    refetchInterval: 30000,
  })
  const prepare = useMutation({
    mutationFn: () => api.rulebookPrepareData(5),
    onSuccess: () => {
      toast('已开始回补 QAtdx 历史行情，约需 1 小时；可在此处查看进度', 'success')
      qc.invalidateQueries({ queryKey: QK.rulebookOverview })
    },
  })
  const rebuild = useMutation({
    mutationFn: () => api.rulebookRebuildDaily(),
    onSuccess: (d) => {
      toast(`已生成 ${d.date ?? ''} 每日清单`, 'success')
      qc.invalidateQueries({ queryKey: ['rulebook'] })
    },
    onError: (e: Error) => toast(e.message, 'error'),
  })

  const ds = overview.data?.data_status
  const job = ds?.prepare_job
  const noData = !!overview.data && ds?.symbols === 0

  const confirmPrepare = () => {
    if (!window.confirm('将把日线/复权/行业数据源路由到 QAtdx，并在后台回补沪深全市场约 5 年日线（约 1 小时，期间会写本地 data 目录）。确认开始？')) return
    prepare.mutate()
  }

  return (
    <div className="flex h-full flex-col">
      <PageHeader
        title="规则库"
        subtitle="全局选股规则 · 买卖信号 · 月度权重进化 · 模拟组合"
        right={
          <div className="flex items-center gap-1.5">
            <button type="button" onClick={() => { qc.invalidateQueries({ queryKey: ['rulebook'] }) }}
              className="inline-flex h-7 items-center gap-1 rounded-btn border border-border bg-surface px-2.5 text-[11px] text-secondary hover:text-foreground" title="刷新">
              <RefreshCw size={13} /> 刷新
            </button>
            <button type="button" onClick={() => rebuild.mutate()} disabled={rebuild.isPending || noData}
              className="inline-flex h-7 items-center gap-1 rounded-btn border border-accent/30 bg-accent/10 px-2.5 text-[11px] font-medium text-accent hover:bg-accent/20 disabled:opacity-40">
              <Play size={13} /> {rebuild.isPending ? '计算中…' : '重算今日清单'}
            </button>
            <button type="button" onClick={() => setSettingsOpen(true)}
              className="inline-flex h-7 items-center gap-1 rounded-btn border border-border bg-surface px-2.5 text-[11px] text-secondary hover:text-foreground">
              <Settings2 size={13} /> 参数设置
            </button>
          </div>
        }
      />
      <div className="flex items-center gap-1 border-b border-border px-5 py-1.5">
        {TABS.map(t => (
          <button key={t.id} type="button" onClick={() => setTab(t.id)}
            className={`rounded-btn px-3 py-1.5 text-xs transition-colors ${tab === t.id ? 'bg-accent/10 font-medium text-accent' : 'text-secondary hover:bg-elevated hover:text-foreground'}`}>
            {t.label}
            {t.id === 'candidates' && (overview.data?.candidate_counts?.pending_confirm ?? 0) > 0 && (
              <span className="ml-1.5 rounded-full bg-amber-500/20 px-1.5 text-[10px] text-amber-500">
                {overview.data?.candidate_counts?.pending_confirm}
              </span>
            )}
          </button>
        ))}
        <div className="ml-auto flex items-center gap-3 text-[10px] text-muted">
          {ds && (ds.symbols > 0
            ? <span>本地日线：{ds.symbols} 只 · {ds.trading_days} 个交易日 · {ds.first_date} ~ {ds.last_date}{ds.has_adj_factor ? ' · 含复权因子' : ' · 无复权因子'}</span>
            : <span className="text-amber-500">本地日线为空：请先回补 QAtdx 行情</span>)}
        </div>
      </div>

      {job?.status === 'running' && (
        <div className="mx-5 mt-3 rounded-btn border border-accent/25 bg-accent/5 px-3 py-2 text-xs text-accent">
          数据回补中：{job.stage} · {job.message}（已写入 {job.written_rows ?? 0} 行 / {job.symbols ?? 0} 只）
        </div>
      )}
      {job?.status === 'failed' && (
        <div className="mx-5 mt-3 rounded-btn border border-red-500/30 bg-red-500/5 px-3 py-2 text-xs text-red-400">
          数据回补失败：{job.message}
        </div>
      )}
      {noData && (
        <div className="mx-5 mt-3 flex items-center justify-between gap-3 rounded-card border border-amber-400/30 bg-amber-400/5 px-4 py-3 text-xs text-amber-500">
          <div className="flex items-start gap-2">
            <AlertTriangle size={15} className="mt-0.5 shrink-0" />
            <div>
              <div className="font-medium">本地还没有日线数据，规则评估、每日清单和模拟组合暂时没有数据基础</div>
              <div className="mt-0.5 text-amber-500/80">使用 QAtdx（无需 Key）回补沪深全市场约 5 年日线 + 复权因子 + 当前行业快照，预计约 1 小时。回补完成前不会改动现有策略和回测功能。</div>
            </div>
          </div>
          <button type="button" onClick={confirmPrepare} disabled={prepare.isPending || job?.status === 'running'}
            className="inline-flex h-7 shrink-0 items-center gap-1 rounded-btn border border-amber-400/40 bg-amber-400/10 px-3 text-xs font-medium text-amber-500 hover:bg-amber-400/20 disabled:opacity-40">
            {prepare.isPending || job?.status === 'running' ? '回补中…' : '回补 QAtdx 行情'}
          </button>
        </div>
      )}

      <div className="min-h-0 flex-1 overflow-y-auto px-5 py-4">
        <div className="mx-auto max-w-7xl">
          {overview.isLoading && <Skeleton h="h-24" />}
          {overview.isError && (
            <EmptyBox title="规则库加载失败" desc={(overview.error as Error)?.message}
              action={<button type="button" className="rounded-btn border border-border px-3 py-1 text-xs" onClick={() => overview.refetch()}>重试</button>} />
          )}
          {overview.data && (
            <>
              {tab === 'daily' && <DailyTab onRebuild={() => rebuild.mutate()} rebuilding={rebuild.isPending} />}
              {tab === 'rules' && <RulesTab onSubmitted={() => setTab('candidates')} />}
              {tab === 'candidates' && <CandidatesTab onChanged={() => qc.invalidateQueries({ queryKey: ['rulebook'] })} />}
              {tab === 'weights' && <WeightsTab />}
              {tab === 'portfolio' && <PortfolioTab />}
            </>
          )}
        </div>
      </div>
      {settingsOpen && overview.data && (
        <SettingsDrawer settings={overview.data.settings} onClose={() => setSettingsOpen(false)}
          onSaved={() => { qc.invalidateQueries({ queryKey: ['rulebook'] }); setSettingsOpen(false) }} />
      )}
    </div>
  )
}

// ══════════════ 每日清单 ══════════════
function DailyTab({ onRebuild, rebuilding }: { onRebuild: () => void; rebuilding: boolean }) {
  const [date, setDate] = useState<string>('')
  const [sortBy, setSortBy] = useState<string>('')
  const [reason, setReason] = useState<string>('')
  const daily = useQuery<RulebookDaily>({
    queryKey: QK.rulebookDaily(date, sortBy, reason),
    queryFn: () => api.rulebookDaily({ date: date || undefined, sort_by: sortBy || undefined, reason: reason || undefined }),
  })
  const d = daily.data
  const empty = daily.isLoading || !d || d.status === 'empty' || !d.date
  if (empty) {
    return (
      <EmptyBox
        title={daily.isLoading ? '加载中…' : '尚无每日清单'}
        desc={d?.message || '每个交易日收盘后会自动生成，也可以点击右上角「重算今日清单」立即生成。'}
        action={!daily.isLoading ? <button type="button" onClick={onRebuild} disabled={rebuilding}
          className="mt-1 inline-flex items-center gap-1 rounded-btn border border-accent/30 bg-accent/10 px-3 py-1.5 text-xs text-accent disabled:opacity-40"><Play size={12} />{rebuilding ? '计算中…' : '重算今日清单'}</button> : undefined}
      />
    )
  }
  const stats = d.not_in_pool_stats?.horizons ?? {}
  const horizons = ['1', '5', '10', '20']
  const pool = d.pool ?? []
  const signals = d.signals ?? []
  const notIn = d.not_in_pool ?? []
  return (
    <div className="space-y-4">
      <div className="grid grid-cols-2 gap-2 md:grid-cols-5">
        <MetricBox label="清单日期" value={d.date ?? '—'} hint={d.generated_at} />
        <MetricBox label="入池标的" value={String(pool.length)} />
        <MetricBox label="未入池标的" value={String(notIn.length)} />
        <MetricBox label="池内出信号" value={String(signals.filter(s => s.triggered).length)} />
        <MetricBox label="买入信号总数" value={String(signals.reduce((a, s) => a + (s.fired?.length ?? 0), 0))} />
      </div>
      {d.data_note && (
        <div className="rounded-btn border border-border bg-surface/60 px-3 py-2 text-[11px] leading-relaxed text-muted">
          数据口径：{d.data_note}
        </div>
      )}

      <section>
        <div className="mb-2 flex items-center justify-between">
          <h2 className="text-sm font-semibold">当日标的池（硬规则过滤 → 软规则加权 → 分数线 → 前 N）</h2>
          <span className="text-[11px] text-muted">清单 {d.date}</span>
        </div>
        {pool.length === 0 ? <EmptyBox title="当日无标的入池" desc="可能是硬规则全部剔除，或软规则分数未达分数线；可展开下方未入池原因查看。" /> : (
          <div className="overflow-x-auto rounded-card border border-border">
            <table className="w-full text-left text-xs">
              <thead className="bg-surface text-[11px] text-muted">
                <tr><th className="px-3 py-2">股票</th><th className="px-3 py-2">收盘</th><th className="px-3 py-2">加权得分</th><th className="px-3 py-2">命中软规则</th><th className="px-3 py-2 text-right">后续 5 日</th></tr>
              </thead>
              <tbody>
                {pool.map(p => (
                  <tr key={p.symbol} className="border-t border-border/60">
                    <td className="px-3 py-1.5"><span className="font-mono">{p.symbol}</span> <span className="text-muted">{p.name}</span></td>
                    <td className="px-3 py-1.5 font-mono">{p.close ?? '—'}</td>
                    <td className="px-3 py-1.5 font-mono">{num(p.score, 2)}</td>
                    <td className="px-3 py-1.5">
                      <div className="flex flex-wrap gap-1">
                        {(p.soft_details ?? []).map((x: any) => (
                          <Badge key={x.rule_id} tone="accent">{x.name} +{x.contribution}</Badge>
                        ))}
                        {(p.soft_details ?? []).length === 0 && <span className="text-muted">—</span>}
                      </div>
                    </td>
                    <td className="px-3 py-1.5 text-right font-mono">{p.fwd_5 === null || p.fwd_5 === undefined ? '待定' : pct(p.fwd_5)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <section>
        <h2 className="mb-2 text-sm font-semibold">池内买入信号与建议仓位</h2>
        {signals.length === 0 ? <EmptyBox title="标的池内没有触发任何买入信号" /> : (
          <div className="overflow-x-auto rounded-card border border-border">
            <table className="w-full text-left text-xs">
              <thead className="bg-surface text-[11px] text-muted">
                <tr><th className="px-3 py-2">股票</th><th className="px-3 py-2">命中信号（权重）</th><th className="px-3 py-2">加权分 / 门槛</th><th className="px-3 py-2">是否触发</th><th className="px-3 py-2 text-right">建议仓位</th><th className="px-3 py-2">约束/说明</th></tr>
              </thead>
              <tbody>
                {signals.map(s => (
                  <tr key={s.symbol} className="border-t border-border/60">
                    <td className="px-3 py-1.5"><span className="font-mono">{s.symbol}</span> <span className="text-muted">{s.name}</span></td>
                    <td className="px-3 py-1.5">
                      {(s.fired ?? []).length === 0 ? <span className="text-muted">—</span> : (s.fired ?? []).map((f: any) => (
                        <Badge key={f.rule_id} tone="accent">{f.name} ×{f.weight}</Badge>
                      ))}
                    </td>
                    <td className="px-3 py-1.5 font-mono">{s.total_score} / {d.thresholds?.buy_threshold ?? '—'}</td>
                    <td className="px-3 py-1.5">{s.triggered ? <Badge tone="ok">触发</Badge> : <span className="text-muted">未触发</span>}</td>
                    <td className="px-3 py-1.5 text-right font-mono">{s.triggered ? pct(s.after_constraints_weight ?? s.suggested_weight, 1) : '—'}</td>
                    <td className="px-3 py-1.5 text-[11px] text-muted">{s.skip_reason || '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <section>
        <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="text-sm font-semibold">未入池股票后续表现</h2>
            <div className="text-[11px] text-muted">只看绝对收益（T+1 开盘买入、持有至 T+N 收盘）；最新交易日尚未走完的样本显示“待定”。</div>
          </div>
          <div className="flex flex-wrap items-center gap-1.5 text-[11px]">
            <select value={date} onChange={e => setDate(e.target.value)} className="h-7 rounded-btn border border-border bg-surface px-2">
              <option value="">最新清单</option>
              {(d.available_days ?? []).map(x => <option key={x} value={x}>{x}</option>)}
            </select>
            <select value={reason} onChange={e => setReason(e.target.value)} className="h-7 rounded-btn border border-border bg-surface px-2">
              <option value="">全部原因</option>
              <option value="hard_rule">硬规则剔除</option>
              <option value="soft_threshold">软规则分数不足</option>
              <option value="top_n">排名未进前 N</option>
            </select>
            <select value={sortBy} onChange={e => setSortBy(e.target.value)} className="h-7 rounded-btn border border-border bg-surface px-2">
              <option value="">默认排序</option>
              <option value="fwd_1">按 1 日收益降序</option>
              <option value="fwd_5">按 5 日收益降序</option>
              <option value="fwd_10">按 10 日收益降序</option>
              <option value="fwd_20">按 20 日收益降序</option>
            </select>
          </div>
        </div>
        <div className="mb-2 overflow-x-auto rounded-card border border-border">
          <table className="w-full text-left text-xs">
            <thead className="bg-surface text-[11px] text-muted">
              <tr>
                <th className="px-3 py-2">未入池整体</th>
                {horizons.map(h => <th key={h} className="px-3 py-2 text-right">{h} 日平均</th>)}
                {horizons.map(h => <th key={h} className="px-3 py-2 text-right">{h} 日中位</th>)}
                {horizons.map(h => <th key={h} className="px-3 py-2 text-right">{h} 日胜率</th>)}
              </tr>
            </thead>
            <tbody>
              <tr>
                <td className="px-3 py-2 text-muted">共 {stats['5']?.matured ?? 0} 条已成熟 / {stats['5']?.pending ?? 0} 条待定</td>
                {horizons.map(h => <td key={h} className="px-3 py-2 text-right font-mono">{pct(stats[h]?.mean)}</td>)}
                {horizons.map(h => <td key={h} className="px-3 py-2 text-right font-mono">{pct(stats[h]?.median)}</td>)}
                {horizons.map(h => <td key={h} className="px-3 py-2 text-right font-mono">{pct(stats[h]?.win_rate, 1)}</td>)}
              </tr>
            </tbody>
          </table>
        </div>
        {notIn.length === 0 ? <EmptyBox title="当前筛选下没有未入池股票" /> : (
          <div className="overflow-x-auto rounded-card border border-border">
            <table className="w-full text-left text-xs">
              <thead className="bg-surface text-[11px] text-muted">
                <tr><th className="px-3 py-2">股票</th><th className="px-3 py-2">收盘</th><th className="px-3 py-2">得分</th><th className="px-3 py-2">未入池原因</th><th className="px-3 py-2 text-right">1 日</th><th className="px-3 py-2 text-right">5 日</th><th className="px-3 py-2 text-right">10 日</th><th className="px-3 py-2 text-right">20 日</th></tr>
              </thead>
              <tbody>
                {notIn.map((x: any) => (
                  <tr key={x.symbol} className="border-t border-border/60">
                    <td className="px-3 py-1.5"><span className="font-mono">{x.symbol}</span> <span className="text-muted">{x.name}</span></td>
                    <td className="px-3 py-1.5 font-mono">{x.close ?? '—'}</td>
                    <td className="px-3 py-1.5 font-mono">{num(x.score, 2)}</td>
                    <td className="px-3 py-1.5">
                      <div className="flex flex-wrap items-center gap-1">
                        <Badge tone={x.reason_category === 'hard_rule' ? 'danger' : x.reason_category === 'soft_threshold' ? 'warn' : 'muted'}>{CATEGORY_LABEL[x.reason_category] ?? x.reason_category}</Badge>
                        <span className="text-[11px] text-muted">{(x.reasons ?? []).join('；')}</span>
                      </div>
                    </td>
                    {[1, 5, 10, 20].map(h => {
                      const v = x[`fwd_${h}`]
                      return <td key={h} className={`px-3 py-1.5 text-right font-mono ${v === null || v === undefined ? 'text-muted' : v >= 0 ? 'text-emerald-500' : 'text-red-400'}`}>{v === null || v === undefined ? '待定' : pct(v)}</td>
                    })}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  )
}

// ══════════════ 规则与信号库 ══════════════
function RuleSummary({ r }: { r: RulebookRule }) {
  if (r.type === 'risk_sell') {
    const p = r.params ?? {}
    return <span className="text-[11px] text-muted">止损 {pct(p.stop_loss_pct, 1)} · 止盈 {pct(p.take_profit_pct, 1)} · 最长 {p.max_hold_days} 日</span>
  }
  return (
    <div className="flex flex-wrap gap-1">
      {(r.conditions ?? []).map((c, i) => (
        <span key={i} className="rounded bg-elevated px-1.5 py-0.5 font-mono text-[10px] text-secondary">
          {c.left}{c.leftDays ? `(前${c.leftDays})` : ''} {c.op} {c.right}{c.weight !== undefined && r.type === 'soft_rule' ? ` ×${c.weight}` : ''}
        </span>
      ))}
      {r.type === 'soft_rule' && <span className="text-[10px] text-muted">阈值 {r.threshold}</span>}
      {r.type === 'hard_rule' && r.hard_exclude && <Badge tone="danger">命中即剔除</Badge>}
    </div>
  )
}

function RulesTab({ onSubmitted }: { onSubmitted: () => void }) {
  const qc = useQueryClient()
  const [status, setStatus] = useState('')
  const [type, setType] = useState('')
  const [showCreate, setShowCreate] = useState(false)
  const [showIntake, setShowIntake] = useState(false)
  const list = useQuery({ queryKey: QK.rulebookRules(status, type), queryFn: () => api.rulebookRules({ status: status || undefined, type: type || undefined }) })
  const patch = useMutation({
    mutationFn: ({ id, p }: { id: string; p: { weight?: number; locked?: boolean; status?: string } }) => api.rulebookPatchRule(id, p),
    onSuccess: () => { toast('已更新规则', 'success'); qc.invalidateQueries({ queryKey: ['rulebook'] }) },
    onError: (e: Error) => toast(e.message, 'error'),
  })
  const rules = list.data?.rules ?? []
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <select value={status} onChange={e => setStatus(e.target.value)} className="h-7 rounded-btn border border-border bg-surface px-2 text-xs">
          <option value="">全部状态</option><option value="active">生效中</option><option value="disabled">已停用</option>
        </select>
        <select value={type} onChange={e => setType(e.target.value)} className="h-7 rounded-btn border border-border bg-surface px-2 text-xs">
          <option value="">全部类型</option>
          {Object.entries(TYPE_LABEL).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
        </select>
        <button type="button" onClick={() => setShowIntake(true)}
          className="ml-auto inline-flex h-7 items-center gap-1 rounded-btn border border-accent/30 bg-accent/10 px-3 text-xs font-medium text-accent hover:bg-accent/20">
          <Sparkles size={13} /> 文字转写策略
        </button>
        <button type="button" onClick={() => setShowCreate(true)}
          className="inline-flex h-7 items-center gap-1 rounded-btn border border-border bg-surface px-3 text-xs text-secondary hover:text-foreground">
          <Plus size={13} /> 新建候选规则 / 信号
        </button>
      </div>
      <div className="rounded-btn border border-border bg-surface/60 px-3 py-2 text-[11px] text-muted">
        规则生命周期：种子规则冷启动直接生效；新建、对话转写、MCP 提交均先进入候选区 → 静态检查 → 单规则统计 → 组合复核 → 留出样本外验证 → 人工确认后才生效。硬规则不参与权重；软规则和买卖信号初始权重 1.0，月末评估自动调整。
      </div>
      {list.isLoading && <Skeleton h="h-32" />}
      {!list.isLoading && rules.length === 0 && <EmptyBox title="没有匹配的规则或信号" />}
      <div className="overflow-x-auto rounded-card border border-border">
        <table className="w-full text-left text-xs">
          <thead className="bg-surface text-[11px] text-muted">
            <tr><th className="px-3 py-2">规则 / 信号</th><th className="px-3 py-2">类型</th><th className="px-3 py-2">状态</th><th className="px-3 py-2">权重</th><th className="px-3 py-2">来源</th><th className="px-3 py-2">定义</th><th className="px-3 py-2 text-right">操作</th></tr>
          </thead>
          <tbody>
            {rules.map(r => (
              <tr key={r.id} className="border-t border-border/60 align-top">
                <td className="px-3 py-2">
                  <div className="font-medium">{r.name}</div>
                  <div className="font-mono text-[10px] text-muted">{r.id}</div>
                  {r.description && <div className="mt-0.5 max-w-xs text-[11px] text-muted">{r.description}</div>}
                </td>
                <td className="px-3 py-2"><Badge>{TYPE_LABEL[r.type] ?? r.type}</Badge></td>
                <td className="px-3 py-2">
                  <Badge tone={r.status === 'active' ? 'ok' : r.status === 'disabled' ? 'danger' : 'warn'}>{STATUS_LABEL[r.status] ?? r.status}</Badge>
                  {r.locked && <span className="ml-1 text-[10px] text-muted" title="锁定：自动评估不会停用它">🔒</span>}
                  {r.disabled_reason && <div className="mt-0.5 max-w-[160px] text-[10px] text-muted">{r.disabled_reason}</div>}
                </td>
                <td className="px-3 py-2">
                  {r.type === 'hard_rule' ? <span className="text-muted">不参与</span> : (
                    <input type="number" step={0.2} min={0.2} max={2} defaultValue={r.weight}
                      onBlur={e => { const v = Number(e.target.value); if (v !== r.weight && v >= 0.2 && v <= 2) patch.mutate({ id: r.id, p: { weight: v } }) }}
                      className="h-6 w-16 rounded border border-border bg-surface px-1.5 font-mono text-xs" />
                  )}
                </td>
                <td className="px-3 py-2 text-[11px] text-muted">{r.source}</td>
                <td className="px-3 py-2"><RuleSummary r={r} /></td>
                <td className="px-3 py-2 text-right">
                  <div className="flex justify-end gap-1">
                    {r.status === 'active' ? (
                      <button type="button" onClick={() => patch.mutate({ id: r.id, p: { status: 'disabled' } })} className="rounded border border-border px-1.5 py-0.5 text-[10px] hover:bg-elevated">停用</button>
                    ) : (
                      <button type="button" onClick={() => patch.mutate({ id: r.id, p: { status: 'active' } })} className="rounded border border-accent/30 px-1.5 py-0.5 text-[10px] text-accent hover:bg-accent/10">启用</button>
                    )}
                    <button type="button" onClick={() => patch.mutate({ id: r.id, p: { locked: !r.locked } })} className="rounded border border-border px-1.5 py-0.5 text-[10px] hover:bg-elevated">{r.locked ? '解锁' : '锁定'}</button>
                  </div>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {showCreate && <CreateRuleModal onClose={() => setShowCreate(false)} onDone={() => { setShowCreate(false); qc.invalidateQueries({ queryKey: ['rulebook'] }); onSubmitted() }} />}
      {showIntake && <IntakeModal onClose={() => setShowIntake(false)} onDone={() => { setShowIntake(false); qc.invalidateQueries({ queryKey: ['rulebook'] }); onSubmitted() }} />}
    </div>
  )
}

const EMPTY_COND: RulebookCondition = { left: 'close', op: '>', right: 'field:ma20', leftDays: 0, rightDays: 0, weight: 1 }

function CreateRuleModal({ onClose, onDone }: { onClose: () => void; onDone: () => void }) {
  const fields = useQuery({ queryKey: QK.rulebookFields, queryFn: api.rulebookFields })
  const [type, setType] = useState('soft_rule')
  const [source, setSource] = useState('面板录入')
  const [id, setId] = useState(`custom_${Date.now().toString(36).slice(-5)}`)
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [threshold, setThreshold] = useState('1.0')
  const [hardExclude, setHardExclude] = useState(true)
  const [conds, setConds] = useState<RulebookCondition[]>([{ ...EMPTY_COND }])
  const [risk, setRisk] = useState({ stop_loss_pct: '0.05', take_profit_pct: '0.10', max_hold_days: '10' })
  const submit = useMutation({
    mutationFn: () => {
      const rule: Record<string, unknown> = { id: id.trim(), name: name.trim() || id.trim(), type, description, source }
      if (type === 'risk_sell') {
        rule.params = { stop_loss_pct: Number(risk.stop_loss_pct), take_profit_pct: Number(risk.take_profit_pct), max_hold_days: Number(risk.max_hold_days) }
      } else {
        rule.conditions = conds.map(c => ({
          left: c.left, op: c.op, right: String(c.right).trim(),
          leftDays: Number(c.leftDays ?? 0), rightDays: Number(c.rightDays ?? 0),
          ...(type === 'soft_rule' ? { weight: Number(c.weight ?? 1) } : {}),
        }))
        if (type === 'soft_rule') rule.threshold = Number(threshold)
        if (type === 'hard_rule') rule.hard_exclude = hardExclude
      }
      return api.rulebookSubmitCandidate(rule, source)
    },
    onSuccess: (c) => {
      if (c.status === 'pending_confirm') toast('候选评估达标，已进入「待确认」，请在候选审核中确认后生效', 'success')
      else if (c.status === 'rejected') toast(`候选未通过评估：${(c.reasons ?? []).slice(0, 2).join('；')}`)
      else toast('候选已提交评估', 'success')
      onDone()
    },
    onError: (e: Error) => toast(e.message, 'error'),
  })
  const fieldList = fields.data?.fields ?? ['close', 'ma20', 'ma60', 'volume', 'amount', 'change_pct', 'limit_up_5d', 'vol_ratio_5d']
  const ops = fields.data?.ops ?? ['>', '>=', '<', '<=', '==', '!=']
  return (
    <Modal onClose={onClose} ariaLabel="新建候选规则或信号" panelClassName="w-[94vw] max-w-3xl max-h-[88vh] overflow-y-auto bg-surface border border-border rounded-card shadow-xl p-4">
      <div className="mb-3 flex items-center justify-between">
        <h2 className="text-sm font-semibold">新建候选规则 / 信号</h2>
        <span className="text-[11px] text-muted">提交后自动走单规则统计、留出验证与多重检验；人工确认后生效</span>
      </div>
      <div className="grid grid-cols-2 gap-3 text-xs">
        <label className="flex flex-col gap-1"><span className="text-muted">ID（小写字母数字下划线）</span>
          <input value={id} onChange={e => setId(e.target.value)} className="h-8 rounded-btn border border-border bg-surface px-2 font-mono" /></label>
        <label className="flex flex-col gap-1"><span className="text-muted">名称</span>
          <input value={name} onChange={e => setName(e.target.value)} placeholder="如：20日线上方加分" className="h-8 rounded-btn border border-border bg-surface px-2" /></label>
        <label className="flex flex-col gap-1"><span className="text-muted">类型</span>
          <select value={type} onChange={e => setType(e.target.value)} className="h-8 rounded-btn border border-border bg-surface px-2">
            {Object.entries(TYPE_LABEL).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
          </select></label>
        <label className="flex flex-col gap-1"><span className="text-muted">来源标签</span>
          <select value={source} onChange={e => setSource(e.target.value)} className="h-8 rounded-btn border border-border bg-surface px-2">
            {(fields.data?.sources ?? ['面板录入', '对话转写', 'MCP', '种子规则']).map(s => <option key={s} value={s}>{s}</option>)}
          </select></label>
        <label className="col-span-2 flex flex-col gap-1"><span className="text-muted">说明（可选）</span>
          <input value={description} onChange={e => setDescription(e.target.value)} className="h-8 rounded-btn border border-border bg-surface px-2" /></label>
      </div>
      {type === 'risk_sell' ? (
        <div className="mt-4 grid grid-cols-3 gap-3 text-xs">
          <label className="flex flex-col gap-1"><span className="text-muted">止损比例</span><input value={risk.stop_loss_pct} onChange={e => setRisk({ ...risk, stop_loss_pct: e.target.value })} className="h-8 rounded-btn border border-border bg-surface px-2" /></label>
          <label className="flex flex-col gap-1"><span className="text-muted">止盈比例</span><input value={risk.take_profit_pct} onChange={e => setRisk({ ...risk, take_profit_pct: e.target.value })} className="h-8 rounded-btn border border-border bg-surface px-2" /></label>
          <label className="flex flex-col gap-1"><span className="text-muted">最长持有（交易日）</span><input value={risk.max_hold_days} onChange={e => setRisk({ ...risk, max_hold_days: e.target.value })} className="h-8 rounded-btn border border-border bg-surface px-2" /></label>
        </div>
      ) : (
        <div className="mt-4">
          <div className="mb-1.5 flex items-center justify-between text-xs">
            <span className="font-medium">条件列表 <span className="font-normal text-muted">{type === 'soft_rule' ? '（各条件独立命中并按权重累加，得分 ≥ 阈值视为命中）' : '（所有条件同时满足 AND）'}</span></span>
            <button type="button" onClick={() => setConds([...conds, { ...EMPTY_COND }])} className="inline-flex items-center gap-1 rounded border border-border px-2 py-0.5 text-[11px] hover:bg-elevated"><Plus size={11} /> 加条件</button>
          </div>
          <div className="space-y-1.5">
            {conds.map((c, i) => (
              <div key={i} className="flex flex-wrap items-center gap-1.5 rounded-btn border border-border bg-surface/60 p-1.5 text-[11px]">
                <select value={c.left} onChange={e => setConds(conds.map((x, j) => j === i ? { ...x, left: e.target.value } : x))} className="h-7 w-32 rounded border border-border bg-surface px-1 font-mono">
                  {[...new Set([c.left, ...fieldList])].map(f => <option key={f} value={f}>{f}</option>)}
                </select>
                <select value={c.op} onChange={e => setConds(conds.map((x, j) => j === i ? { ...x, op: e.target.value } : x))} className="h-7 w-14 rounded border border-border bg-surface px-1 font-mono">
                  {ops.map(o => <option key={o} value={o}>{o}</option>)}
                </select>
                <input value={c.right} onChange={e => setConds(conds.map((x, j) => j === i ? { ...x, right: e.target.value } : x))} placeholder="数字 或 field:字段名" className="h-7 w-40 rounded border border-border bg-surface px-1 font-mono" />
                <span className="text-muted">前</span>
                <input type="number" min={0} max={60} value={c.leftDays ?? 0} onChange={e => setConds(conds.map((x, j) => j === i ? { ...x, leftDays: Number(e.target.value) } : x))} className="h-7 w-14 rounded border border-border bg-surface px-1" title="左字段回看交易日数（0~60，不允许负偏移）" />
                <span className="text-muted">日</span>
                {type === 'soft_rule' && <>
                  <span className="text-muted">权重</span>
                  <input type="number" step={0.5} min={0} value={c.weight ?? 1} onChange={e => setConds(conds.map((x, j) => j === i ? { ...x, weight: Number(e.target.value) } : x))} className="h-7 w-14 rounded border border-border bg-surface px-1" />
                </>}
                {conds.length > 1 && <button type="button" onClick={() => setConds(conds.filter((_, j) => j !== i))} className="ml-auto text-muted hover:text-red-400"><Trash2 size={13} /></button>}
              </div>
            ))}
          </div>
          <div className="mt-2 flex flex-wrap items-center gap-3 text-xs">
            {type === 'soft_rule' && <label className="flex items-center gap-1"><span className="text-muted">命中分数线</span>
              <input value={threshold} onChange={e => setThreshold(e.target.value)} className="h-7 w-20 rounded border border-border bg-surface px-2" /></label>}
            {type === 'hard_rule' && <label className="flex items-center gap-1"><input type="checkbox" checked={hardExclude} onChange={e => setHardExclude(e.target.checked)} />
              <span>命中条件即剔除（不勾选则命中才保留）</span></label>}
          </div>
        </div>
      )}
      <div className="mt-4 rounded-btn border border-border bg-surface/50 p-2 text-[11px] text-muted">
        仅允许白名单时点可得日线字段（不支持换手率/历史 ST 等不可得数据）；价格类字段与数字阈值比较按不复权原始价判定，字段之间比较（如 close 与 ma60）按复权价判定；偏移只能向前回看 0~60 个交易日，负偏移与未支持字段会被静态检查拒绝。
        {fields.data?.unsupported && Object.keys(fields.data.unsupported).length > 0 && <span> 不支持字段：{Object.keys(fields.data.unsupported).join('、')}。</span>}
      </div>
      <div className="mt-4 flex justify-end gap-2">
        <button type="button" onClick={onClose} className="h-8 rounded-btn border border-border px-3 text-xs text-secondary hover:bg-elevated">取消</button>
        <button type="button" disabled={submit.isPending || !id.trim()} onClick={() => submit.mutate()}
          className="inline-flex h-8 items-center gap-1 rounded-btn bg-accent px-4 text-xs font-medium text-white hover:opacity-90 disabled:opacity-40">
          {submit.isPending ? '评估中…' : '提交候选并评估'}
        </button>
      </div>
    </Modal>
  )
}


function IntakeModal({ onClose, onDone }: { onClose: () => void; onDone: () => void }) {
  const [text, setText] = useState('')
  const [source, setSource] = useState('对话转写')
  const [draft, setDraft] = useState<Record<string, any> | null>(null)
  const draftMut = useMutation({
    mutationFn: () => api.rulebookAiDraft(text.trim(), source),
    onSuccess: (d) => { setDraft(d.rule) },
    onError: (e: Error) => toast(e.message, 'error'),
  })
  const submitMut = useMutation({
    mutationFn: () => api.rulebookSubmitCandidate(draft ?? {}, source),
    onSuccess: (c) => {
      if (c.status === 'pending_confirm') toast('评估达标，已进入「待确认」', 'success')
      else if (c.status === 'rejected') toast(`已提交评估但未达标：${(c.reasons ?? []).slice(0, 2).join('；')}`)
      else toast('候选已提交评估', 'success')
      onDone()
    },
    onError: (e: Error) => toast(e.message, 'error'),
  })
  return (
    <Modal onClose={onClose} ariaLabel="文字转写策略" panelClassName="w-[94vw] max-w-2xl max-h-[88vh] overflow-y-auto bg-surface border border-border rounded-card shadow-xl p-4">
      <div className="mb-2 flex items-center justify-between">
        <h2 className="text-sm font-semibold">文字转写策略为候选规则 / 信号</h2>
        <span className="text-[11px] text-muted">AI 只负责转写；是否达标由统一评估决定，生效需人工确认</span>
      </div>
      <textarea value={text} onChange={e => { setText(e.target.value); setDraft(null) }} rows={6}
        placeholder="把看到的策略描述、帖子或笔记粘贴到这里，例如：60日线以下的票不看；近期涨停过、放量的票加分；涨停后回调到20日线附近且缩量时买入……"
        className="w-full rounded-btn border border-border bg-surface p-2.5 text-xs leading-relaxed outline-none focus:border-accent/50" />
      <div className="mt-2 flex flex-wrap items-center gap-3 text-xs">
        <label className="flex items-center gap-1.5"><span className="text-muted">来源标签</span>
          <select value={source} onChange={e => setSource(e.target.value)} className="h-7 rounded-btn border border-border bg-surface px-2">
            <option value="对话转写">对话转写</option>
            <option value="面板录入">面板录入</option>
          </select>
        </label>
        <span className="text-[11px] text-muted">不能识别历史 ST/退市/次新/行业切换，这类条件会被忽略或近似</span>
        <button type="button" onClick={() => draftMut.mutate()} disabled={!text.trim() || draftMut.isPending || submitMut.isPending}
          className="ml-auto inline-flex h-7 items-center gap-1 rounded-btn border border-accent/30 bg-accent/10 px-3 text-xs font-medium text-accent hover:bg-accent/20 disabled:opacity-40">
          <Sparkles size={12} /> {draftMut.isPending ? '转写中…' : '转写并预览'}
        </button>
      </div>
      {draft && (
        <div className="mt-3 rounded-btn border border-border bg-surface/60 p-3">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-xs font-semibold">{draft.name}</span>
            <Badge>{TYPE_LABEL[draft.type] ?? draft.type}</Badge>
            <span className="font-mono text-[10px] text-muted">{draft.id}</span>
            {draft.description && <span className="text-[11px] text-muted">· {draft.description}</span>}
          </div>
          <div className="mt-2"><RuleSummary r={draft as RulebookRule} /></div>
          <pre className="mt-2 max-h-40 overflow-auto rounded bg-elevated p-2 font-mono text-[10px] text-secondary">{JSON.stringify(draft, null, 2)}</pre>
          <div className="mt-3 flex justify-end gap-2">
            <button type="button" onClick={() => setDraft(null)} disabled={submitMut.isPending} className="h-7 rounded-btn border border-border px-3 text-xs text-secondary hover:bg-elevated">重新转写</button>
            <button type="button" onClick={() => submitMut.mutate()} disabled={submitMut.isPending}
              className="h-7 rounded-btn bg-accent px-3 text-xs font-medium text-white disabled:opacity-40">
              {submitMut.isPending ? '评估中…' : '提交候选并评估'}
            </button>
          </div>
        </div>
      )}
    </Modal>
  )
}

// ══════════════ 候选审核 ══════════════
function CandidateMetrics({ c }: { c: RulebookCandidate }) {
  const m: RulebookMetrics = c.metrics ?? {}
  const h: RulebookMetrics = c.holdout_metrics ?? {}
  const isSignal = c.rule.type === 'buy_signal' || c.rule.type === 'sell_signal'
  return (
    <div className="mt-2 grid grid-cols-2 gap-1.5 sm:grid-cols-4 lg:grid-cols-5">
      <MetricBox label="开发窗样本" value={int(m.sample_count)} />
      {isSignal ? <MetricBox label="主指标（触发后 5 日）" value={pct(m.primary_return)} hint="卖出信号取触发后收益的相反数" />
        : <MetricBox label="区分度（高组-低组）" value={pct(m.discrimination)} />}
      <MetricBox label="RankIC" value={num(m.rank_ic, 2)} />
      <MetricBox label="分层单调性" value={num(m.monotonicity, 2)} />
      <MetricBox label="换手率" value={pct(m.turnover, 1)} />
      <MetricBox label="扣费后收益" value={pct(m.net_return)} />
      <MetricBox label="胜率" value={pct(m.win_rate, 1)} />
      <MetricBox label="t 统计量" value={num(m.t_stat, 2)} hint={`显著性门槛随累计尝试次数收紧；当前要求 ≥ ${c.thresholds?.required_t ?? '—'}（累计尝试 ${c.thresholds?.total_attempts ?? '—'} 次）`} />
      <MetricBox label="留出窗达标指标" value={isSignal ? pct(h.primary_return) : num(h.discrimination, 4)} hint="最近 6 个月留出窗口，不参与候选筛选" />
      <MetricBox label="流动/可成交占比" value={pct(m.feasible_ratio, 0)} />
    </div>
  )
}

function CandidatesTab({ onChanged }: { onChanged: () => void }) {
  const qc = useQueryClient()
  const [source, setSource] = useState('')
  const [status, setStatus] = useState('')
  const list = useQuery({ queryKey: QK.rulebookCandidates(status, source), queryFn: () => api.rulebookCandidates({ status: status || undefined, source: source || undefined }) })
  const rerun = useMutation({
    mutationFn: (id: string) => api.rulebookEvaluateCandidate(id),
    onSuccess: (c) => { toast(c.status === 'pending_confirm' ? '重新评估达标，待确认' : '重新评估完成', 'success'); qc.invalidateQueries({ queryKey: ['rulebook'] }) },
    onError: (e: Error) => toast(e.message, 'error'),
  })
  const confirm = useMutation({
    mutationFn: (id: string) => api.rulebookConfirmCandidate(id),
    onSuccess: () => { toast('已确认生效，初始权重 1.0', 'success'); qc.invalidateQueries({ queryKey: ['rulebook'] }); onChanged() },
    onError: (e: Error) => toast(e.message, 'error'),
  })
  const reject = useMutation({
    mutationFn: (id: string) => api.rulebookRejectCandidate(id),
    onSuccess: () => { toast('已拒绝该候选', 'success'); qc.invalidateQueries({ queryKey: ['rulebook'] }) },
    onError: (e: Error) => toast(e.message, 'error'),
  })
  const candidates = list.data?.candidates ?? []
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <div className="flex items-center gap-1">
          {['', '面板录入', '对话转写', 'MCP', '种子规则'].map(s => (
            <button key={s || 'all'} type="button" onClick={() => setSource(s)}
              className={`rounded-btn border px-2.5 py-1 text-[11px] ${source === s ? 'border-accent/40 bg-accent/10 text-accent' : 'border-border text-secondary hover:bg-elevated'}`}>
              {s || '全部来源'}
            </button>
          ))}
        </div>
        <select value={status} onChange={e => setStatus(e.target.value)} className="ml-auto h-7 rounded-btn border border-border bg-surface px-2 text-xs">
          <option value="">全部状态</option><option value="pending_confirm">待确认</option><option value="rejected">未达标</option>
          <option value="active">已生效</option><option value="rejected_by_user">已拒绝</option>
        </select>
      </div>
      <div className="rounded-btn border border-border bg-surface/60 px-3 py-2 text-[11px] text-muted">
        准入流程：候选提交 → 未来函数/数据范围静态检查 → 单规则独立统计（开发窗）→ 组合体系复核 → 最近 6 个月留出样本外验证 → 人工确认生效。累计尝试次数越多，显著性门槛越严；未确认候选不参与每日选股与模拟交易。
      </div>
      {list.isLoading && <Skeleton h="h-32" />}
      {!list.isLoading && candidates.length === 0 && <EmptyBox title="没有候选规则或信号" desc="可点击上方「新建候选规则 / 信号」手动提交，或点击「文字转写策略」粘贴描述生成候选；Claude Code / Codex 可通过 MCP 的 rulebook_submit_candidate 提交候选。" />}
      <div className="space-y-2.5">
        {candidates.map(c => (
          <div key={c.candidate_id} className="rounded-card border border-border bg-surface/70 p-3">
            <div className="flex flex-wrap items-start justify-between gap-2">
              <div>
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-sm font-semibold">{c.rule.name}</span>
                  <span className="font-mono text-[10px] text-muted">{c.rule.id}</span>
                  <Badge>{TYPE_LABEL[c.rule.type] ?? c.rule.type}</Badge>
                  <Badge tone="muted">{SOURCE_LABEL[c.source] ?? c.source}</Badge>
                  <Badge tone={c.status === 'pending_confirm' ? 'warn' : c.status === 'active' ? 'ok' : c.status === 'rejected' || c.status === 'rejected_by_user' ? 'danger' : 'muted'}>{STATUS_LABEL[c.status] ?? c.status}</Badge>
                </div>
                <div className="mt-1"><RuleSummary r={c.rule} /></div>
              </div>
              <div className="flex shrink-0 items-center gap-1.5">
                {c.status === 'pending_confirm' && (
                  <button type="button" onClick={() => confirm.mutate(c.candidate_id)} className="rounded-btn border border-emerald-500/40 bg-emerald-500/10 px-2.5 py-1 text-[11px] font-medium text-emerald-500 hover:bg-emerald-500/20">确认生效</button>
                )}
                {['pending_confirm', 'rejected'].includes(c.status) && (
                  <button type="button" onClick={() => rerun.mutate(c.candidate_id)} className="rounded-btn border border-border px-2.5 py-1 text-[11px] text-secondary hover:bg-elevated">重新评估</button>
                )}
                {['pending_confirm', 'rejected'].includes(c.status) && (
                  <button type="button" onClick={() => reject.mutate(c.candidate_id)} className="rounded-btn border border-border px-2.5 py-1 text-[11px] text-secondary hover:text-red-400">拒绝</button>
                )}
              </div>
            </div>
            {c.metrics && <CandidateMetrics c={c} />}
            {c.portfolio_review && (
              <div className="mt-2 rounded-btn border border-border/60 bg-base px-2.5 py-2 text-[10px] text-muted">
                <span className="font-medium text-secondary">组合回测复核：</span>
                {c.portfolio_review.status === 'ok' ? (
                  <>
                    {c.portfolio_review.window?.start} ~ {c.portfolio_review.window?.end} ｜
                    绝对收益 {pct(c.portfolio_review.metrics?.total_return)} ｜
                    年化 {pct(c.portfolio_review.metrics?.annualized_return)} ｜
                    最大回撤 {pct(c.portfolio_review.metrics?.max_drawdown)} ｜
                    夏普 {num(c.portfolio_review.metrics?.sharpe, 2)} ｜
                    成交 {c.portfolio_review.metrics?.trades ?? 0} 次 ｜
                    胜率 {pct(c.portfolio_review.metrics?.win_rate, 1)}
                  </>
                ) : (
                  <span className="text-amber-600">未执行：{c.portfolio_review.reason || '原因未知'}</span>
                )}
              </div>
            )}
            {c.eval_window && (
              <div className="mt-2 text-[10px] text-muted">
                评估窗口：开发期 {String(c.eval_window.start)} ~ {String(c.eval_window.dev_end)} ｜ 留出期 {String(c.eval_window.holdout_start)} ~ {String(c.eval_window.end)} ｜ 数据成熟偏移 {c.eval_window.mature_offset} 日 ｜ 数据截至 {String(c.eval_window.data_end)}
                {c.data_version?.digest && <> ｜ 数据版本 {c.data_version.digest}（{c.data_version.symbols} 只 / {c.data_version.rows} 行 / 复权因子 {c.data_version.adj_factor_rows} 条）</>}
              </div>
            )}
            {c.reasons && c.reasons.length > 0 && (
              <div className="mt-2 rounded-btn border border-amber-400/25 bg-amber-400/5 px-2.5 py-1.5 text-[11px] text-amber-600">
                未达标原因：{c.reasons.join('；')}
              </div>
            )}
            {c.correlation?.with_rule && (
              <div className="mt-1 text-[10px] text-muted">与生效规则 {c.correlation.with_rule} 最高命中相关 {num(c.correlation.max_corr, 2)}</div>
            )}
          </div>
        ))}
      </div>
    </div>
  )
}

// ══════════════ 权重历史 ══════════════
function WeightsTab() {
  const qc = useQueryClient()
  const versions = useQuery({ queryKey: QK.rulebookVersions, queryFn: api.rulebookVersions })
  const [selected, setSelected] = useState<string>('')
  const run = useMutation({
    mutationFn: () => api.rulebookRunEvolution(),
    onSuccess: (r) => { toast(`已生成权重版本 ${r.version.id}`, 'success'); qc.invalidateQueries({ queryKey: ['rulebook'] }); setSelected(r.version.id) },
    onError: (e: Error) => toast(e.message, 'error'),
  })
  const rollback = useMutation({
    mutationFn: (id: string) => api.rulebookRollback(id),
    onSuccess: () => { toast('已回滚并生成新的变更记录', 'success'); qc.invalidateQueries({ queryKey: ['rulebook'] }) },
    onError: (e: Error) => toast(e.message, 'error'),
  })
  const list = versions.data?.versions ?? []
  const current: RulebookVersion | undefined = list.find(v => v.id === selected) ?? list[0]
  const actionLabel: Record<string, string> = { up: '升权', down: '降权', hold: '不变', disabled: '停用', low_sample: '样本不足' }
  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between gap-2">
        <div className="text-[11px] text-muted">
          每月最后一个交易日收盘后自动评估（主窗 60 日 + 辅窗 20 日，整体前移 5 日保证成熟）：单条独立按绝对收益排名；同一组内前 30% 且为正升 0.2、后 30% 且为负降 0.2，连续 2 个月同向确认；连续 2 月末位或单月极端亏损自动停用（硬规则可锁定保护）。评估结果自动生效并生成版本。
        </div>
        <button type="button" onClick={() => { if (window.confirm('立即以当前数据执行一次权重评估并生效？')) run.mutate() }} disabled={run.isPending}
          className="inline-flex h-7 shrink-0 items-center gap-1 rounded-btn border border-accent/30 bg-accent/10 px-2.5 text-xs font-medium text-accent hover:bg-accent/20 disabled:opacity-40">
          <Play size={12} /> {run.isPending ? '评估中…' : '立即评估调权'}
        </button>
      </div>
      {versions.isLoading && <Skeleton h="h-32" />}
      {!versions.isLoading && list.length === 0 && <EmptyBox title="还没有权重版本" desc="首次初始化会生成初始版本；每月末评估或手动点击“立即评估调权”后会产生新版本。" />}
      {list.length > 0 && (
        <div className="grid gap-3 lg:grid-cols-[260px_1fr]">
          <div className="max-h-[70vh] space-y-1.5 overflow-y-auto pr-1">
            {list.map(v => (
              <button key={v.id} type="button" onClick={() => setSelected(v.id)}
                className={`w-full rounded-btn border px-2.5 py-2 text-left text-xs ${current?.id === v.id ? 'border-accent/40 bg-accent/5' : 'border-border bg-surface hover:bg-elevated'}`}>
                <div className="flex items-center justify-between gap-1">
                  <span className="font-mono text-[11px]">{v.id}</span>
                  <Badge tone={v.reason.startsWith('rollback') ? 'warn' : v.reason === 'initial' ? 'muted' : 'accent'}>{v.reason.split(':')[0]}</Badge>
                </div>
                <div className="mt-1 text-[10px] text-muted">{v.created_at?.replace('T', ' ')}</div>
                <div className="text-[10px] text-muted">{v.rows?.length ?? 0} 条调整记录</div>
              </button>
            ))}
          </div>
          {current && (
            <div className="rounded-card border border-border bg-surface/60 p-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <div className="text-sm font-semibold">版本 {current.id}</div>
                  <div className="text-[11px] text-muted">{current.reason} · {current.created_at?.replace('T', ' ')}</div>
                  {current.window && <div className="mt-1 text-[10px] text-muted">窗口：主窗 {String(current.window.main_start)} ~ {String(current.window.end)} ｜ 辅窗 {String(current.window.aux_start)} ~ {String(current.window.end)} ｜ 数据截至 {String(current.window.data_end)}</div>}
                </div>
                {current.reason !== 'initial' && (
                  <button type="button" onClick={() => { if (window.confirm(`确认把整个规则库权重/状态回滚到版本 ${current.id}？`)) rollback.mutate(current.id) }}
                    className="inline-flex items-center gap-1 rounded-btn border border-border px-2.5 py-1 text-[11px] text-secondary hover:bg-elevated"><RotateCcw size={12} /> 回滚到此版本</button>
                )}
              </div>
              {(!current.rows || current.rows.length === 0) ? (
                <div className="mt-3 text-xs text-muted">该版本没有调整明细（初始化快照或全量不变）。</div>
              ) : (
                <div className="mt-3 overflow-x-auto rounded-btn border border-border">
                  <table className="w-full text-left text-xs">
                    <thead className="bg-surface text-[11px] text-muted">
                      <tr><th className="px-2.5 py-2">规则/信号</th><th className="px-2.5 py-2">类型</th><th className="px-2.5 py-2">主指标</th><th className="px-2.5 py-2">辅助窗</th><th className="px-2.5 py-2">排名</th><th className="px-2.5 py-2">样本</th><th className="px-2.5 py-2">权重变化</th><th className="px-2.5 py-2">动作</th><th className="px-2.5 py-2">说明</th></tr>
                    </thead>
                    <tbody>
                      {(current.rows as RulebookWeightRow[]).map((row, i) => (
                        <tr key={`${row.rule_id}-${i}`} className="border-t border-border/60">
                          <td className="px-2.5 py-1.5"><span className="font-medium">{row.name ?? row.rule_id}</span><div className="font-mono text-[10px] text-muted">{row.rule_id}</div></td>
                          <td className="px-2.5 py-1.5 text-[11px] text-muted">{TYPE_LABEL[row.type ?? ''] ?? row.type}</td>
                          <td className="px-2.5 py-1.5 font-mono">{pct(row.primary)}</td>
                          <td className="px-2.5 py-1.5 font-mono">{pct(row.aux_primary)}</td>
                          <td className="px-2.5 py-1.5 font-mono">{row.rank ? `${row.rank}/${row.rank_total}` : '—'}</td>
                          <td className="px-2.5 py-1.5 font-mono">{row.samples ?? '—'}</td>
                          <td className="px-2.5 py-1.5 font-mono">{row.weight_before} → {row.weight_after}</td>
                          <td className="px-2.5 py-1.5"><Badge tone={row.action === 'up' ? 'ok' : row.action === 'down' || row.action === 'disabled' ? 'danger' : row.action === 'low_sample' ? 'warn' : 'muted'}>{actionLabel[row.action] ?? row.action}</Badge></td>
                          <td className="px-2.5 py-1.5 text-[11px] text-muted">{row.reason || '—'}{row.direction === 'up' || row.direction === 'down' ? `（连续${row.streak_count ?? 0}月确认中）` : ''}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  )
}

// ══════════════ 模拟组合 ══════════════
function NavSpark({ nav }: { nav: RulebookPortfolio['nav'] }) {
  if (!nav || nav.length < 2) return <div className="flex h-32 items-center justify-center text-xs text-muted">净值记录不足，至少运行两日后显示曲线</div>
  const vals = nav.map(x => x.nav)
  const min = Math.min(...vals)
  const max = Math.max(...vals)
  const w = 640, h = 120, pad = 6
  const points = nav.map((x, i) => {
    const px = pad + (i / (nav.length - 1)) * (w - pad * 2)
    const py = h - pad - ((x.nav - min) / Math.max(max - min, 1e-9)) * (h - pad * 2)
    return `${px.toFixed(1)},${py.toFixed(1)}`
  }).join(' ')
  return (
    <div className="rounded-btn border border-border bg-surface p-2">
      <svg viewBox={`0 0 ${w} ${h}`} className="h-32 w-full" preserveAspectRatio="none">
        <polyline points={points} fill="none" stroke="currentColor" strokeWidth="1.5" className="text-accent" />
      </svg>
      <div className="flex justify-between px-1 text-[10px] text-muted"><span>{nav[0].date}</span><span>净值 {min.toFixed(0)} ~ {max.toFixed(0)}</span><span>{nav[nav.length - 1].date}</span></div>
    </div>
  )
}

function PortfolioTab() {
  const q = useQuery({ queryKey: QK.rulebookPortfolio, queryFn: api.rulebookPortfolio })
  if (q.isLoading) return <Skeleton h="h-40" />
  if (q.isError) return <EmptyBox title="模拟组合加载失败" desc={(q.error as Error)?.message} />
  const p = q.data
  if (!p) return <EmptyBox title="暂无模拟组合数据" />
  const m = p.metrics ?? {}
  const positions = Object.entries(p.positions ?? {})
  const trades = p.trades ?? []
  return (
    <div className="space-y-4">
      <div className="rounded-btn border border-border bg-surface/60 px-3 py-2 text-[11px] text-muted">{p.note}</div>
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-4 lg:grid-cols-5">
        <MetricBox label="初始资金 / 当前现金" value={`${Number(p.initial_cash).toLocaleString()} / ${Number(p.cash ?? 0).toLocaleString()}`} />
        <MetricBox label="累计绝对收益" value={pct(m.total_return)} />
        <MetricBox label="最大回撤" value={pct(m.max_drawdown)} />
        <MetricBox label="年化波动率" value={pct(m.annualized_volatility)} />
        <MetricBox label="夏普（无风险 0）" value={num(m.sharpe, 2)} />
        <MetricBox label="平仓胜率" value={pct(m.win_rate, 1)} />
        <MetricBox label="盈亏比" value={num(m.profit_loss_ratio, 2)} />
        <MetricBox label="换手（成交额/均值净值）" value={num(m.turnover, 2)} />
        <MetricBox label="累计费用" value={num(m.total_fee, 2)} />
        <MetricBox label="额外 10bp 成本敏感性" value={pct(m.cost_sensitivity_extra_10bp)} hint="在现有收益基础上粗扣 (换手 × 0.1%) 的敏感性估算，非精确回测" />
      </div>
      <section>
        <h2 className="mb-2 text-sm font-semibold">净值曲线</h2>
        <NavSpark nav={p.nav} />
      </section>
      <div className="grid gap-4 lg:grid-cols-2">
        <section>
          <h2 className="mb-2 text-sm font-semibold">当前持仓（{positions.length}）</h2>
          {positions.length === 0 ? <EmptyBox title="暂无持仓" desc="每日清单产生买入信号后，会按次日开盘价在满足 T+1/涨跌停/流动性等约束下成交。" /> : (
            <div className="overflow-x-auto rounded-card border border-border">
              <table className="w-full text-left text-xs">
                <thead className="bg-surface text-[11px] text-muted"><tr><th className="px-2.5 py-2">股票</th><th className="px-2.5 py-2">数量</th><th className="px-2.5 py-2">成本</th><th className="px-2.5 py-2">买入日</th><th className="px-2.5 py-2 text-right">最新价</th></tr></thead>
                <tbody>{positions.map(([sym, pos]) => (
                  <tr key={sym} className="border-t border-border/60"><td className="px-2.5 py-1.5"><span className="font-mono">{sym}</span> <span className="text-muted">{pos.name}</span></td><td className="px-2.5 py-1.5 font-mono">{pos.qty}</td><td className="px-2.5 py-1.5 font-mono">{num(pos.avg_cost, 3)}</td><td className="px-2.5 py-1.5 font-mono">{pos.buy_date}</td><td className="px-2.5 py-1.5 text-right font-mono">{num(pos.last_price ?? pos.avg_cost, 2)}</td></tr>
                ))}</tbody>
              </table>
            </div>
          )}
          {(p.pending_buys?.length ?? 0) + (p.pending_sells?.length ?? 0) > 0 && (
            <div className="mt-2 rounded-btn border border-border bg-surface/60 p-2 text-[11px] text-muted">
              次日挂单：{p.pending_buys?.length ?? 0} 笔买入（{(p.pending_buys ?? []).map((x: any) => `${x.symbol} ${pct(x.suggested_weight, 1)}`).join('、') || '无'}）
              ｜ {p.pending_sells?.length ?? 0} 笔卖出（{(p.pending_sells ?? []).map((x: any) => `${x.symbol}：${x.reason}`).join('、') || '无'}）
            </div>
          )}
        </section>
        <section>
          <h2 className="mb-2 text-sm font-semibold">按月收益切片</h2>
          {p.monthly.length === 0 ? <EmptyBox title="暂无月度数据" /> : (
            <div className="overflow-x-auto rounded-card border border-border">
              <table className="w-full text-left text-xs">
                <thead className="bg-surface text-[11px] text-muted"><tr><th className="px-2.5 py-2">月份</th><th className="px-2.5 py-2 text-right">月初净值</th><th className="px-2.5 py-2 text-right">月末净值</th><th className="px-2.5 py-2 text-right">当月收益</th></tr></thead>
                <tbody>{p.monthly.map(x => (
                  <tr key={x.month} className="border-t border-border/60"><td className="px-2.5 py-1.5 font-mono">{x.month}</td><td className="px-2.5 py-1.5 text-right font-mono">{x.start_nav}</td><td className="px-2.5 py-1.5 text-right font-mono">{x.end_nav}</td><td className={`px-2.5 py-1.5 text-right font-mono ${(x.return ?? 0) >= 0 ? 'text-emerald-500' : 'text-red-400'}`}>{pct(x.return)}</td></tr>
                ))}</tbody>
              </table>
            </div>
          )}
        </section>
      </div>
      <section>
        <h2 className="mb-2 text-sm font-semibold">成交记录（最近 {trades.length} 条）</h2>
        {trades.length === 0 ? <EmptyBox title="暂无成交记录" /> : (
          <div className="max-h-72 overflow-auto rounded-card border border-border">
            <table className="w-full text-left text-xs">
              <thead className="sticky top-0 bg-surface text-[11px] text-muted"><tr><th className="px-2.5 py-2">日期</th><th className="px-2.5 py-2">股票</th><th className="px-2.5 py-2">方向</th><th className="px-2.5 py-2 text-right">数量</th><th className="px-2.5 py-2 text-right">价格</th><th className="px-2.5 py-2 text-right">费用</th><th className="px-2.5 py-2 text-right">盈亏</th><th className="px-2.5 py-2">状态/原因</th></tr></thead>
              <tbody>{[...trades].reverse().map((t, i) => (
                <tr key={i} className="border-t border-border/60"><td className="px-2.5 py-1.5 font-mono">{t.date}</td><td className="px-2.5 py-1.5 font-mono">{t.symbol}</td><td className="px-2.5 py-1.5">{t.side === 'buy' ? '买入' : '卖出'}</td><td className="px-2.5 py-1.5 text-right font-mono">{t.qty}</td><td className="px-2.5 py-1.5 text-right font-mono">{t.price ?? '—'}</td><td className="px-2.5 py-1.5 text-right font-mono">{t.fee ?? 0}</td><td className={`px-2.5 py-1.5 text-right font-mono ${(t.pnl ?? 0) >= 0 ? 'text-emerald-500' : 'text-red-400'}`}>{t.pnl === null || t.pnl === undefined ? '—' : num(t.pnl, 2)}</td><td className="px-2.5 py-1.5 text-[11px] text-muted">{t.status === 'unfilled' ? '未成交：' : ''}{t.reason}</td></tr>
              ))}</tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  )
}

// ══════════════ 参数设置抽屉 ══════════════
const SETTING_FIELDS: { key: string; label: string; group: string }[] = [
  { key: 'pool_threshold', label: '软规则入池分数线', group: '选池与仓位' },
  { key: 'top_n', label: '入池数量上限 N（0=不限）', group: '选池与仓位' },
  { key: 'buy_threshold', label: '买入信号加权门槛', group: '选池与仓位' },
  { key: 'sell_threshold', label: '普通卖出信号加权门槛', group: '选池与仓位' },
  { key: 'max_positions', label: '最大持仓数', group: '选池与仓位' },
  { key: 'single_position_cap', label: '单票上限（比例）', group: '选池与仓位' },
  { key: 'max_exposure', label: '总仓上限（比例）', group: '选池与仓位' },
  { key: 'industry_cap', label: '行业集中度上限（当前快照）', group: '选池与仓位' },
  { key: 'cash_floor', label: '现金底仓（比例）', group: '选池与仓位' },
  { key: 'drawdown_brake', label: '回撤制动阈值', group: '选池与仓位' },
  { key: 'vol_target', label: '波动率反向缩放目标（年化）', group: '选池与仓位' },
  { key: 'liquidity_min_amount', label: '日均成交额流动性门槛（元）', group: '成交与费用' },
  { key: 'amount_participation', label: '单票买入 ≤ 当日成交额比例', group: '成交与费用' },
  { key: 'commission_pct', label: '佣金率（双边）', group: '成交与费用' },
  { key: 'min_commission', label: '最低佣金（元）', group: '成交与费用' },
  { key: 'stamp_tax_pct', label: '卖出印花税率', group: '成交与费用' },
  { key: 'slippage_pct', label: '滑点比例', group: '成交与费用' },
  { key: 'initial_cash', label: '模拟组合初始资金', group: '成交与费用' },
  { key: 'risk_stop_loss_pct', label: '默认止损比例', group: '成交与费用' },
  { key: 'risk_take_profit_pct', label: '默认止盈比例', group: '成交与费用' },
  { key: 'risk_max_hold_days', label: '默认最长持有（交易日）', group: '成交与费用' },
  { key: 'eval_years', label: '评估年数（默认 5，最短 3）', group: '评估与进化' },
  { key: 'mature_offset', label: '持有期成熟偏移（交易日）', group: '评估与进化' },
  { key: 'main_window', label: '月末主评估窗口（交易日）', group: '评估与进化' },
  { key: 'aux_window', label: '月末辅助窗口（交易日）', group: '评估与进化' },
  { key: 'holdout_months', label: '候选留出窗口（自然月，6~12）', group: '评估与进化' },
  { key: 'min_eval_samples', label: '准入最小样本量', group: '评估与进化' },
  { key: 'min_signal_samples', label: '信号最小样本门槛', group: '评估与进化' },
  { key: 'min_discrimination', label: '最小区分度', group: '评估与进化' },
  { key: 'min_rank_ic', label: '最小 RankIC', group: '评估与进化' },
  { key: 'min_monotonicity', label: '最小分层单调性', group: '评估与进化' },
  { key: 'min_win_rate', label: '最小胜率', group: '评估与进化' },
  { key: 'min_net_return', label: '最小扣费后收益', group: '评估与进化' },
  { key: 'min_t_stat', label: '最小 t 统计量（基础）', group: '评估与进化' },
  { key: 'min_portfolio_return', label: '组合复核最小绝对收益', group: '评估与进化' },
  { key: 'min_portfolio_sharpe', label: '组合复核最小夏普', group: '评估与进化' },
  { key: 'multiple_testing_base_t', label: '多重检验基础 t 门槛', group: '评估与进化' },
  { key: 'correlation_threshold', label: '规则相关性阈值', group: '评估与进化' },
  { key: 'top_pct', label: '调权前比例（默认 0.30）', group: '评估与进化' },
  { key: 'bottom_pct', label: '调权后比例（默认 0.30）', group: '评估与进化' },
  { key: 'confirm_months', label: '连续同向确认月数', group: '评估与进化' },
  { key: 'disable_tail_months', label: '连续末位停用月数', group: '评估与进化' },
  { key: 'extreme_drop_pct', label: '单月极端亏损停用阈值', group: '评估与进化' },
  { key: 'feishu_push_enabled', label: '飞书推送（0 关闭 / 1 开启）', group: '通知' },
]

function SettingsDrawer({ settings, onClose, onSaved }: { settings: Record<string, any>; onClose: () => void; onSaved: () => void }) {
  const [vals, setVals] = useState<Record<string, string>>({})
  useEffect(() => {
    const init: Record<string, string> = {}
    for (const f of SETTING_FIELDS) init[f.key] = String(settings[f.key] ?? '')
    setVals(init)
  }, [settings])
  const save = useMutation({
    mutationFn: () => {
      const updates: Record<string, number> = {}
      for (const f of SETTING_FIELDS) {
        const raw = vals[f.key]
        if (raw !== undefined && raw !== '' && !Number.isNaN(Number(raw))) updates[f.key] = Number(raw)
      }
      return api.rulebookUpdateSettings(updates)
    },
    onSuccess: () => { toast('参数已保存，后续评估/调权/选池使用新参数', 'success'); onSaved() },
    onError: (e: Error) => toast(e.message, 'error'),
  })
  const groups = [...new Set(SETTING_FIELDS.map(f => f.group))]
  return (
    <div className="fixed inset-0 z-40 flex justify-end bg-black/40 backdrop-blur-sm" onMouseDown={e => { if (e.target === e.currentTarget) onClose() }}>
      <div className="flex h-full w-[94vw] max-w-md flex-col border-l border-border bg-surface shadow-xl">
        <div className="flex items-center justify-between border-b border-border px-4 py-3">
          <div><div className="text-sm font-semibold">参数设置</div><div className="text-[10px] text-muted">改动保存后立即用于后续选池、评估与调权</div></div>
          <button type="button" onClick={onClose} className="rounded p-1 text-muted hover:bg-elevated">✕</button>
        </div>
        <div className="min-h-0 flex-1 space-y-4 overflow-y-auto p-4">
          {groups.map(g => (
            <div key={g}>
              <div className="mb-2 text-xs font-semibold text-secondary">{g}</div>
              <div className="space-y-1.5">
                {SETTING_FIELDS.filter(f => f.group === g).map(f => (
                  <label key={f.key} className="flex items-center justify-between gap-3 text-[11px]">
                    <span className="text-muted">{f.label}</span>
                    <input value={vals[f.key] ?? ''} onChange={e => setVals({ ...vals, [f.key]: e.target.value })}
                      className="h-7 w-32 rounded border border-border bg-surface px-2 text-right font-mono text-xs" />
                  </label>
                ))}
              </div>
            </div>
          ))}
        </div>
        <div className="flex justify-end gap-2 border-t border-border px-4 py-3">
          <button type="button" onClick={onClose} className="h-8 rounded-btn border border-border px-3 text-xs text-secondary hover:bg-elevated">取消</button>
          <button type="button" onClick={() => save.mutate()} disabled={save.isPending} className="h-8 rounded-btn bg-accent px-4 text-xs font-medium text-white disabled:opacity-40">{save.isPending ? '保存中…' : '保存'}</button>
        </div>
      </div>
    </div>
  )
}

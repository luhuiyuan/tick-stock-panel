import { useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  AlertTriangle, Ban, Check, Eye, Loader2, Play, Plus, RefreshCw, RotateCcw,
  Settings2, Trash2, X,
} from 'lucide-react'
import { api } from '@/lib/api'
import type {
  RulebookDaily, RulebookRule, RulebookValidation, RulebookWindowReport,
} from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { PageHeader } from '@/components/PageHeader'
import { Modal } from '@/components/Modal'
import { Skeleton } from '@/components/data/Skeleton'
import { toast } from '@/components/Toast'

type Tab = 'pool' | 'rules'

const STATUS_META: Record<string, { label: string; cls: string }> = {
  active: { label: '生效中', cls: 'bg-emerald-500/10 text-emerald-500 border-emerald-500/20' },
  candidate: { label: '待确认', cls: 'bg-amber-400/10 text-amber-500 border-amber-400/20' },
  disabled: { label: '已停用', cls: 'bg-muted/10 text-muted border-border' },
  rejected: { label: '未达标', cls: 'bg-red-500/10 text-red-400 border-red-500/20' },
}
const EVAL_STATUS_LABEL: Record<string, string> = {
  pending: '待评估', evaluating: '评估中', done: '已评估', failed: '评估失败',
}
const SOURCE_LABEL: Record<string, string> = { 面板录入: '面板录入', MCP: 'MCP' }

function pct(v: unknown, digits = 2): string {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '—'
  return `${(Number(v) * 100).toFixed(digits)}%`
}
function num(v: unknown, digits = 4): string {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '—'
  return Number(v).toFixed(digits)
}
function int(v: unknown): string {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '—'
  return String(Math.round(Number(v)))
}
function shortHash(h?: string | null): string {
  return h ? h.slice(0, 8) : '—'
}
function Badge({ children, tone = 'muted', title }: { children: React.ReactNode; tone?: 'accent' | 'warn' | 'muted' | 'danger' | 'ok'; title?: string }) {
  const cls = {
    accent: 'bg-accent/10 text-accent border-accent/20',
    warn: 'bg-amber-400/10 text-amber-500 border-amber-400/20',
    danger: 'bg-red-500/10 text-red-400 border-red-500/20',
    ok: 'bg-emerald-500/10 text-emerald-500 border-emerald-500/20',
    muted: 'bg-muted/10 text-muted border-border',
  }[tone]
  return <span title={title} className={`inline-flex items-center rounded border px-1.5 py-0.5 text-[10px] font-medium whitespace-nowrap ${cls}`}>{children}</span>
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
      {desc && <div className="max-w-xl text-xs leading-5 text-muted">{desc}</div>}
      {action}
    </div>
  )
}
function SectionTitle({ children, right }: { children: React.ReactNode; right?: React.ReactNode }) {
  return (
    <div className="mb-2 flex items-center justify-between gap-2">
      <h3 className="text-xs font-semibold text-secondary">{children}</h3>
      {right}
    </div>
  )
}

function PoolTrendChart({ points }: { points: Array<{ date: string; pool_count: number | null; rejected_count: number | null }> }) {
  if (points.length < 2) return <div className="py-6 text-center text-xs text-muted">积累 2 个交易日以上即可查看规模趋势</div>
  const vals = points.map(p => p.pool_count ?? 0)
  const max = Math.max(...vals, 1)
  const min = Math.min(...vals, 0)
  const span = Math.max(max - min, 1)
  const W = 760
  const H = 90
  const coords = points.map((p, i) => {
    const x = (i / Math.max(points.length - 1, 1)) * W
    const y = H - 10 - (((p.pool_count ?? 0) - min) / span) * (H - 20)
    return { x, y, p }
  })
  const path = coords.map(c => `${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(' ')
  const last = points[points.length - 1]
  const first = points[0]
  return (
    <div>
      <svg viewBox={`0 0 ${W} ${H}`} className="h-24 w-full overflow-visible" preserveAspectRatio="none" role="img" aria-label="池子规模趋势">
        <polyline points={path} fill="none" stroke="currentColor" strokeWidth="2" className="text-accent" vectorEffect="non-scaling-stroke" />
        {coords.map((c, i) => (
          <circle key={i} cx={c.x} cy={c.y} r="2.5" className="fill-accent">
            <title>{`${c.p.date} · 池子 ${c.p.pool_count ?? '—'} / 剔除 ${c.p.rejected_count ?? '—'}`}</title>
          </circle>
        ))}
      </svg>
      <div className="mt-1 flex justify-between text-[10px] text-muted">
        <span>{first.date} · 池子 {first.pool_count ?? '—'}</span>
        <span>{last.date} · 池子 {last.pool_count ?? '—'}（高 {max} / 低 {min}）</span>
      </div>
    </div>
  )
}

function WindowReport({ title, w }: { title: string; w?: RulebookWindowReport | null }) {
  if (!w) return null
  const main = w.main || {}
  const removal = w.removal || {}
  const fk = w.false_kill || {}
  const monthly = w.monthly || { months: [], negative_months: 0, month_count: 0, negative_month_ratio: null }
  const pool = w.pool || {}
  const red = w.redundancy || {}
  return (
    <section className="rounded-card border border-border bg-base p-3">
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
        <div className="text-sm font-semibold text-foreground">{title}</div>
        <div className="font-mono text-[10px] text-muted">{w.window_start ?? '—'} ~ {w.window_end ?? '—'}</div>
      </div>
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
        <MetricBox label="主窗口区分度" value={num(main.discrimination)} hint="保留组后续收益均值 − 剔除组后续收益均值；必须为正" />
        <MetricBox label="保留组均值" value={pct(main.kept_mean)} />
        <MetricBox label="剔除组均值" value={pct(main.removed_mean)} />
        <MetricBox label="有效剔除样本" value={int(main.removed_samples)} />
        <MetricBox label="日均剔除比例" value={pct(removal.avg_removal_ratio)} />
        <MetricBox label="最大日剔除比例" value={pct(removal.max_removal_ratio)} />
        <MetricBox label="日均池子规模" value={num(pool.combined_avg_pool_size, 1)} hint="叠加其余已启用规则后的可操作池规模" />
        <MetricBox label="日度 t 统计" value={num(w.t_stat, 2)} />
      </div>
      <div className="mt-3 grid grid-cols-1 gap-3 lg:grid-cols-2">
        <div>
          <div className="mb-1 text-[11px] font-medium text-secondary">多窗口对照</div>
          <div className="overflow-hidden rounded border border-border">
            <table className="w-full text-left text-[11px]">
              <thead className="bg-elevated/60 text-muted">
                <tr><th className="px-2 py-1.5">窗口</th><th className="px-2 py-1.5 text-right">剔除组</th><th className="px-2 py-1.5 text-right">保留组</th><th className="px-2 py-1.5 text-right">区分度</th><th className="px-2 py-1.5 text-right">剔除样本</th></tr>
              </thead>
              <tbody>
                {Object.values(w.horizons || {}).map(h => (
                  <tr key={h.horizon} className="border-t border-border/60">
                    <td className="px-2 py-1 text-secondary">{h.horizon} 日</td>
                    <td className="px-2 py-1 text-right font-mono">{pct(h.removed_mean)}</td>
                    <td className="px-2 py-1 text-right font-mono">{pct(h.kept_mean)}</td>
                    <td className={`px-2 py-1 text-right font-mono ${(h.discrimination ?? 0) > 0 ? 'text-emerald-500' : 'text-red-400'}`}>{num(h.discrimination)}</td>
                    <td className="px-2 py-1 text-right font-mono text-muted">{int(h.removed_samples)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
        <div className="space-y-1.5 text-[11px] text-secondary">
          <div><span className="text-muted">误杀机会成本：</span>剔除组内后续涨幅前 {pct((fk.top_pct ?? 0.1) * 100, 0)} 样本均值 <span className="font-mono text-foreground">{pct(fk.top_decile_mean_return)}</span>；显著大涨（≥{pct((fk.strong_gain_threshold ?? 0.1) * 100, 0)}）占比 <span className="font-mono text-foreground">{pct(fk.strong_gain_ratio)}</span></div>
          <div><span className="text-muted">按月稳定性：</span>{monthly.month_count ?? 0} 个月中负区分度 {monthly.negative_months ?? 0} 个（<span className="font-mono text-foreground">{pct(monthly.negative_month_ratio)}</span>）</div>
          <div><span className="text-muted">叠加后池子：</span>均值 {num(pool.combined_avg_pool_size, 1)}（{pct(pool.combined_avg_pool_ratio)} 全市场），区间 {int(pool.combined_min_pool_size)} ~ {int(pool.combined_max_pool_size)}；启用前均值 {num(pool.active_avg_pool_size, 1)}</div>
          <div><span className="text-muted">冗余/边际：</span>最高命中重叠 <span className="font-mono text-foreground">{pct(red.max_overlap)}</span>{red.max_overlap_rule ? `（${red.max_overlap_rule}）` : ''}；边际区分度 <span className="font-mono text-foreground">{num(red.marginal_discrimination)}</span>；边际池子变化 <span className="font-mono text-foreground">{num(red.marginal_pool_delta, 1)}</span></div>
        </div>
      </div>
    </section>
  )
}

function ValidationView({ val, evalWindow }: { val?: RulebookValidation | null; evalWindow?: Record<string, unknown> | null }) {
  if (!val) return <div className="text-xs text-muted">尚无评估结果</div>
  if (val.error) return <div className="rounded border border-red-500/30 bg-red-500/5 p-3 text-xs text-red-400">评估异常：{val.error}</div>
  const checks = val.checks || {}
  const win = val.eval_window || evalWindow || {}
  return (
    <div className="space-y-3">
      <div className={`rounded-card border p-3 ${val.passed ? 'border-emerald-500/30 bg-emerald-500/5' : 'border-red-500/30 bg-red-500/5'}`}>
        <div className="flex flex-wrap items-center gap-2">
          {val.passed ? <Badge tone="ok">评估通过</Badge> : <Badge tone="danger">评估未通过</Badge>}
          <span className="text-xs text-muted">评估时间 {val.evaluated_at?.replace('T', ' ') ?? '—'}</span>
          <span className="font-mono text-[10px] text-muted">快照版本 {shortHash(val.signal_version)}</span>
        </div>
        <div className="mt-2 font-mono text-[10px] text-muted">
          开发窗 {String(win.start ?? '—')} ~ {String(win.dev_end ?? '—')} · 留出窗 {String(win.holdout_start ?? '—')} ~ {String(win.end ?? '—')}
        </div>
        {(val.reasons || []).length > 0 && (
          <ul className="mt-2 space-y-1 text-xs text-red-400">
            {(val.reasons ?? []).map((r, i) => <li key={i}>• {r}</li>)}
          </ul>
        )}
        {(val.warnings || checks.warnings || []).length > 0 && (
          <ul className="mt-2 space-y-1 text-xs text-amber-500">
            {(val.warnings || checks.warnings || []).map((r, i) => <li key={i}>⚠ {r}</li>)}
          </ul>
        )}
      </div>
      <WindowReport title="开发窗口（全部可得历史减去最近 6 个月）" w={val.dev} />
      <WindowReport title="留出窗口（最近 6 个月）" w={val.holdout} />
      <div className="rounded-card border border-border bg-base p-3 text-[11px] text-muted">
        <span className="font-medium text-secondary">数据口径限制：</span>
        {val.dev?.data_note || (val.dev?.data_limits?.adjustment as string) || '数据源不提供历史 ST、停牌、退市、新股状态，历史评估结果存在偏乐观可能；复权价用于指标与收益，绝对价格阈值使用不复权原始价。'}
      </div>
    </div>
  )
}

export function Rulebook() {
  const qc = useQueryClient()
  const [tab, setTab] = useState<Tab>('pool')
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [registerOpen, setRegisterOpen] = useState(false)
  const [detailRule, setDetailRule] = useState<RulebookRule | null>(null)
  const [showLegacy, setShowLegacy] = useState(false)

  const overview = useQuery({ queryKey: QK.rulebookOverview, queryFn: api.rulebookOverview, refetchInterval: 20000 })
  const rules = useQuery({
    queryKey: QK.rulebookRules(showLegacy),
    queryFn: () => api.rulebookRules({ include_legacy: showLegacy }),
    refetchInterval: query => {
      const list = query.state.data?.rules ?? []
      return list.some(r => r.evaluation_status === 'evaluating' || r.evaluation_status === 'pending') ? 2500 : false
    },
  })

  const invalidateAll = () => {
    void qc.invalidateQueries({ queryKey: ['rulebook'] })
  }

  const rebuild = useMutation({
    mutationFn: () => api.rulebookRebuildDaily(),
    onSuccess: (d) => {
      toast(d.status === 'unchanged' ? (d.message || '已保留既有结果') : `已生成 ${d.date ?? ''} 可操作池`, d.status === 'unchanged' ? 'success' : 'success')
      invalidateAll()
    },
    onError: (e: Error) => toast(e.message, 'error'),
  })

  const counts = overview.data?.rule_counts
  const ds = overview.data?.data_status
  const tabs: Array<{ id: Tab; label: string; badge?: number }> = [
    { id: 'pool', label: '可操作池', badge: overview.data?.daily_summary?.pool_count },
    { id: 'rules', label: '过滤规则', badge: counts?.active },
  ]

  return (
    <div className="flex h-full flex-col">
      <PageHeader
        title="全局过滤规则"
        subtitle="信号库定义命中条件 · 命中即剔除 · 可操作池 = 全市场 − 全部启用规则命中并集"
        right={
          <div className="flex items-center gap-1.5">
            <button type="button" onClick={invalidateAll}
              className="inline-flex h-7 items-center gap-1 rounded-btn border border-border bg-surface px-2.5 text-[11px] text-secondary hover:text-foreground" title="刷新">
              <RefreshCw size={13} /> 刷新
            </button>
            <button type="button" onClick={() => rebuild.mutate()} disabled={rebuild.isPending}
              className="inline-flex h-7 items-center gap-1 rounded-btn border border-accent/30 bg-accent/10 px-2.5 text-[11px] font-medium text-accent hover:bg-accent/20 disabled:opacity-40">
              <Play size={13} /> {rebuild.isPending ? '计算中…' : '重算最新交易日'}
            </button>
            <button type="button" onClick={() => setSettingsOpen(true)}
              className="inline-flex h-7 items-center gap-1 rounded-btn border border-border bg-surface px-2.5 text-[11px] text-secondary hover:text-foreground">
              <Settings2 size={13} /> 评估参数
            </button>
          </div>
        }
      />
      <div className="flex flex-wrap items-center gap-1 border-b border-border px-5 py-1.5">
        {tabs.map(t => (
          <button key={t.id} type="button" onClick={() => setTab(t.id)}
            className={`inline-flex items-center gap-1.5 rounded-btn px-3 py-1.5 text-xs transition-colors ${tab === t.id ? 'bg-accent/10 font-medium text-accent' : 'text-secondary hover:bg-elevated hover:text-foreground'}`}>
            {t.label}
            {t.badge !== undefined && t.badge !== null && (
              <span className="rounded bg-elevated px-1 font-mono text-[10px] text-muted">{t.badge}</span>
            )}
          </button>
        ))}
        <div className="ml-auto flex flex-wrap items-center gap-3 text-[10px] text-muted">
          {ds && (ds.symbols > 0
            ? <span>本地日线：{ds.symbols} 只 · {ds.trading_days} 个交易日 · {ds.first_date} ~ {ds.last_date}</span>
            : <span className="text-amber-500">本地日线为空</span>)}
          {!!counts?.pending_confirm && <span className="text-amber-500">{counts.pending_confirm} 条候选评估通过，待你确认生效</span>}
        </div>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto px-5 py-4">
        <div className="mx-auto max-w-6xl">
          {tab === 'pool' ? (
            <PoolTab rebuildPending={rebuild.isPending} onRebuild={() => rebuild.mutate()} />
          ) : (
            <RulesTab
              rules={rules.data?.rules ?? []}
              loading={rules.isLoading}
              showLegacy={showLegacy}
              setShowLegacy={setShowLegacy}
              onOpenRegister={() => setRegisterOpen(true)}
              onOpenDetail={setDetailRule}
              onChanged={invalidateAll}
            />
          )}
        </div>
      </div>

      {registerOpen && (
        <RegisterModal
          existing={rules.data?.rules ?? []}
          onClose={() => setRegisterOpen(false)}
          onDone={(rule) => {
            setRegisterOpen(false)
            setDetailRule(rule)
            toast('已注册为候选并开始后台评估；通过后需人工确认才会生效', 'success')
            invalidateAll()
          }}
        />
      )}
      {detailRule && (
        <DetailModal
          rule={detailRule}
          onClose={() => setDetailRule(null)}
          onChanged={(r) => { setDetailRule(r); invalidateAll() }}
        />
      )}
      {settingsOpen && overview.data && (
        <SettingsModal settings={overview.data.settings} onClose={() => setSettingsOpen(false)} onSaved={() => { setSettingsOpen(false); invalidateAll() }} />
      )}
    </div>
  )
}

function PoolTab({ rebuildPending, onRebuild }: {
  rebuildPending: boolean
  onRebuild: () => void
}) {
  const [date, setDate] = useState('')
  const [sortBy, setSortBy] = useState('')
  const [reason, setReason] = useState('')
  const [symbolInput, setSymbolInput] = useState('')
  const [symbolQuery, setSymbolQuery] = useState('')
  const daily = useQuery({
    queryKey: QK.rulebookDaily(date, sortBy, reason, symbolQuery),
    queryFn: () => api.rulebookDaily({
      date: date || undefined, sort_by: sortBy || undefined,
      reason: reason || undefined, symbol: symbolQuery || undefined,
    }),
  })
  const trend = useQuery({ queryKey: QK.rulebookTrend, queryFn: () => api.rulebookDailyTrend(120) })
  const d: RulebookDaily | undefined = daily.data
  const stats = d?.rejected_return_stats
  const rejected = d?.rejected ?? []
  const pool = d?.pool ?? []

  if (daily.isLoading) return <div className="space-y-3"><Skeleton className="h-24 w-full" /><Skeleton className="h-56 w-full" /></div>
  if (!d || d.status === 'empty' || (!d.date && (d.pool?.length ?? 0) === 0)) {
    return (
      <EmptyBox
        title="尚无可操作池结果"
        desc="每个交易日盘后会自动按全部启用过滤规则生成标的池；也可以手动重算最新交易日。当前启用规则会永远把命中的股票剔除，不做数量上限或排序补足。"
        action={<button type="button" onClick={onRebuild} disabled={rebuildPending} className="mt-2 inline-flex h-8 items-center gap-1.5 rounded-btn border border-accent/30 bg-accent/10 px-3 text-xs font-medium text-accent hover:bg-accent/20 disabled:opacity-40"><Play size={13} />{rebuildPending ? '计算中…' : '重算最新交易日'}</button>}
      />
    )
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-xs text-muted">数据日期</span>
          <select value={date} onChange={e => setDate(e.target.value)}
            className="h-7 rounded-btn border border-border bg-surface px-2 text-xs text-foreground">
            <option value="">最新（{d.date}）</option>
            {(d.available_dates ?? []).slice().reverse().map(x => <option key={x} value={x}>{x}</option>)}
          </select>
          {d.generated_at && <span className="text-[10px] text-muted">生成于 {d.generated_at.replace('T', ' ')}</span>}
          {d.status === 'unchanged' && d.message && <Badge tone="warn">{d.message}</Badge>}
        </div>
        <button type="button" onClick={onRebuild} disabled={rebuildPending}
          className="inline-flex h-7 items-center gap-1 rounded-btn border border-border bg-surface px-2.5 text-[11px] text-secondary hover:text-foreground disabled:opacity-40">
          <RotateCcw size={12} /> {rebuildPending ? '计算中…' : '重算最新交易日'}
        </button>
      </div>

      <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6">
        <MetricBox label="全市场" value={int(d.universe_count)} />
        <MetricBox label="可操作池" value={int(d.pool_count)} />
        <MetricBox label="剔除" value={int(d.rejected_count)} />
        <MetricBox label="池子占比" value={pct(d.pool_ratio)} />
        <MetricBox label="剔除组后续 5 日" value={pct(stats?.rejected?.mean_return)} hint={stats?.note} />
        <MetricBox label="池内后续 5 日" value={pct(stats?.pool?.mean_return)} />
      </div>

      <section className="rounded-card border border-border bg-surface p-3">
        <SectionTitle right={<span className="text-[10px] text-muted">区分度（池内均值 − 剔除均值）<span className="ml-2 font-mono text-foreground">{num(stats?.discrimination)}</span>；待成熟样本 {int(stats?.rejected?.pending_count)} 只</span>}>
          剔除组后续 {stats?.horizon ?? 5} 日表现对照
        </SectionTitle>
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div className="rounded-btn border border-border bg-base px-3 py-2 text-xs text-secondary">
            <div className="text-[10px] text-muted">剔除组</div>
            <div className="mt-1 flex flex-wrap gap-4">
              <span>均值 <span className="font-mono text-foreground">{pct(stats?.rejected?.mean_return)}</span></span>
              <span>胜率 <span className="font-mono text-foreground">{pct(stats?.rejected?.win_rate)}</span></span>
              <span>成熟 / 待成熟 <span className="font-mono text-foreground">{int(stats?.rejected?.matured_count)} / {int(stats?.rejected?.pending_count)}</span></span>
            </div>
          </div>
          <div className="rounded-btn border border-border bg-base px-3 py-2 text-xs text-secondary">
            <div className="text-[10px] text-muted">池内保留组</div>
            <div className="mt-1 flex flex-wrap gap-4">
              <span>均值 <span className="font-mono text-foreground">{pct(stats?.pool?.mean_return)}</span></span>
              <span>胜率 <span className="font-mono text-foreground">{pct(stats?.pool?.win_rate)}</span></span>
              <span>成熟 / 待成熟 <span className="font-mono text-foreground">{int(stats?.pool?.matured_count)} / {int(stats?.pool?.pending_count)}</span></span>
            </div>
          </div>
        </div>
      </section>

      {(d.stacked?.length ?? 0) > 0 && (
        <section className="rounded-card border border-border bg-surface p-3">
          <SectionTitle>按启用顺序逐条叠加后的池子规模</SectionTitle>
          <div className="overflow-x-auto rounded border border-border">
            <table className="w-full min-w-[640px] text-left text-[11px]">
              <thead className="bg-elevated/60 text-muted">
                <tr>
                  <th className="px-2 py-1.5">启用顺序</th><th className="px-2 py-1.5">过滤规则</th>
                  <th className="px-2 py-1.5 text-right">单独剔除</th><th className="px-2 py-1.5 text-right">单独剔除比例</th>
                  <th className="px-2 py-1.5 text-right">与前者重叠</th><th className="px-2 py-1.5 text-right">累计剔除</th>
                  <th className="px-2 py-1.5 text-right">叠加后池子</th><th className="px-2 py-1.5 text-right">池子占比</th>
                </tr>
              </thead>
              <tbody>
                {(d.stacked ?? []).map((row, i) => (
                  <tr key={row.rule_id} className="border-t border-border/60">
                    <td className="px-2 py-1 text-muted">{i + 1}</td>
                    <td className="px-2 py-1 text-secondary">{row.name}<span className="ml-1.5 font-mono text-[10px] text-muted">{row.signal_id}</span></td>
                    <td className="px-2 py-1 text-right font-mono">{int(row.individual_removed)}</td>
                    <td className="px-2 py-1 text-right font-mono">{pct(row.individual_removal_ratio)}</td>
                    <td className="px-2 py-1 text-right font-mono text-muted">{int(row.overlap_with_previous)}</td>
                    <td className="px-2 py-1 text-right font-mono">{int(row.cumulative_removed)}</td>
                    <td className="px-2 py-1 text-right font-mono font-medium text-foreground">{int(row.pool_size)}</td>
                    <td className="px-2 py-1 text-right font-mono">{pct(row.pool_ratio)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}

      <section className="rounded-card border border-border bg-surface p-3">
        <SectionTitle right={<span className="text-[10px] text-muted">历史 {trend.data?.points.length ?? 0} 个交易日</span>}>池子规模趋势</SectionTitle>
        {(trend.data?.points.length ?? 0) > 0
          ? <PoolTrendChart points={trend.data?.points ?? []} />
          : <div className="py-4 text-center text-xs text-muted">{trend.isLoading ? '加载中…' : '暂无历史池子记录'}</div>}
      </section>

      <section className="rounded-card border border-border bg-surface p-3">
        <SectionTitle right={
          <div className="flex flex-wrap items-center gap-1.5">
            <input value={symbolInput} onChange={e => setSymbolInput(e.target.value)}
              onKeyDown={e => { if (e.key === 'Enter') setSymbolQuery(symbolInput.trim()) }}
              placeholder="查单只股票剔除原因，如 600000.SH"
              className="h-7 w-52 rounded-btn border border-border bg-base px-2 text-[11px] text-foreground placeholder:text-muted/60" />
            <button type="button" onClick={() => setSymbolQuery(symbolInput.trim())}
              className="h-7 rounded-btn border border-border bg-surface px-2.5 text-[11px] text-secondary hover:text-foreground">查询</button>
            {symbolQuery && <button type="button" onClick={() => { setSymbolQuery(''); setSymbolInput('') }} className="h-7 rounded-btn px-2 text-[11px] text-muted hover:text-foreground"><X size={12} className="inline" /> 清除</button>}
          </div>
        }>剔除清单与原因</SectionTitle>

        {symbolQuery && d.symbol_query && (
          <div className={`mb-3 rounded-btn border px-3 py-2 text-xs ${d.symbol_query.in_pool ? 'border-emerald-500/30 bg-emerald-500/5 text-emerald-500' : 'border-red-500/30 bg-red-500/5 text-red-400'}`}>
            <span className="font-mono font-medium">{d.symbol_query.symbol}</span>
            {d.symbol_query.in_pool
              ? ' 在可操作池内，未被任何启用规则命中'
              : <> 被剔除，命中 {d.symbol_query.reasons.length} 条规则：{d.symbol_query.reasons.map((r: any) => r.rule_name).join('、')}</>}
          </div>
        )}

        <div className="mb-3 flex flex-wrap items-center gap-2">
          <button type="button" onClick={() => setReason('')}
            className={`rounded-btn border px-2 py-1 text-[11px] ${reason === '' ? 'border-accent/40 bg-accent/10 text-accent' : 'border-border text-secondary hover:text-foreground'}`}>
            全部规则 {int(d.rejected_count)}
          </button>
          {(d.rejected_groups ?? []).map(g => (
            <button key={g.rule_id} type="button" onClick={() => setReason(reason === g.rule_id ? '' : g.rule_id)}
              title={`${g.rule_id} · ${g.signal_id ?? ''}`}
              className={`rounded-btn border px-2 py-1 text-[11px] ${reason === g.rule_id ? 'border-red-500/40 bg-red-500/10 text-red-400' : 'border-border text-secondary hover:text-foreground'}`}>
              {g.name} <span className="ml-0.5 font-mono text-muted">{g.count}</span>
            </button>
          ))}
          <div className="ml-auto flex items-center gap-1.5">
            <span className="text-[10px] text-muted">排序</span>
            <select value={sortBy} onChange={e => setSortBy(e.target.value)}
              className="h-7 rounded-btn border border-border bg-base px-2 text-[11px] text-secondary">
              <option value="">默认</option>
              <option value="return_desc">后续 5 日收益从高到低</option>
              <option value="return_asc">后续 5 日收益从低到高</option>
              <option value="symbol">按代码</option>
            </select>
          </div>
        </div>

        <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
          <div>
            <div className="mb-1.5 flex items-center justify-between text-[11px] text-muted">
              <span>可操作池</span><span>共 {int(pool.length)} 只（当日池子按实际结果输出，不设上限）</span>
            </div>
            <div className="max-h-[420px] overflow-auto rounded border border-border">
              <table className="w-full text-left text-[11px]">
                <thead className="sticky top-0 bg-elevated text-muted">
                  <tr><th className="px-2 py-1.5">代码 / 名称</th><th className="px-2 py-1.5 text-right">收盘</th><th className="px-2 py-1.5 text-right">涨跌</th><th className="px-2 py-1.5 text-right">后续 5 日</th></tr>
                </thead>
                <tbody>
                  {pool.map(item => (
                    <tr key={item.symbol} className="border-t border-border/50">
                      <td className="px-2 py-1"><div className="font-mono text-foreground">{item.symbol}</div><div className="text-[10px] text-muted">{item.name}{item.industry ? ` · ${item.industry}` : ''}</div></td>
                      <td className="px-2 py-1 text-right font-mono">{num(item.close, 2)}</td>
                      <td className={`px-2 py-1 text-right font-mono ${(item.change_pct ?? 0) >= 0 ? 'text-red-400' : 'text-emerald-500'}`}>{pct(item.change_pct)}</td>
                      <td className="px-2 py-1 text-right font-mono">{item.fwd_5_mature ? pct(item.fwd_5_return) : <span className="text-muted">待成熟</span>}</td>
                    </tr>
                  ))}
                  {pool.length === 0 && <tr><td colSpan={4} className="px-2 py-8 text-center text-muted">无可操作股票：全部被启用规则剔除</td></tr>}
                </tbody>
              </table>
            </div>
          </div>
          <div>
            <div className="mb-1.5 flex items-center justify-between text-[11px] text-muted">
              <span>剔除清单</span><span>当前显示 {int(rejected.length)} 只 · 每只列出全部命中规则</span>
            </div>
            <div className="max-h-[420px] overflow-auto rounded border border-border">
              <table className="w-full text-left text-[11px]">
                <thead className="sticky top-0 bg-elevated text-muted">
                  <tr><th className="px-2 py-1.5">代码 / 名称</th><th className="px-2 py-1.5">剔除原因</th><th className="px-2 py-1.5 text-right">涨跌</th><th className="px-2 py-1.5 text-right">后续 5 日</th></tr>
                </thead>
                <tbody>
                  {rejected.map(item => (
                    <tr key={item.symbol} className="border-t border-border/50 align-top">
                      <td className="px-2 py-1"><div className="font-mono text-foreground">{item.symbol}</div><div className="text-[10px] text-muted">{item.name}{item.industry ? ` · ${item.industry}` : ''}</div></td>
                      <td className="px-2 py-1">
                        <div className="flex flex-wrap gap-1">
                          {item.reasons.map(r => <Badge key={r.rule_id} tone="danger" title={r.rule_id}>{r.rule_name}</Badge>)}
                        </div>
                      </td>
                      <td className={`px-2 py-1 text-right font-mono ${(item.change_pct ?? 0) >= 0 ? 'text-red-400' : 'text-emerald-500'}`}>{pct(item.change_pct)}</td>
                      <td className="px-2 py-1 text-right font-mono">{item.fwd_5_mature ? pct(item.fwd_5_return) : <span className="text-muted">待成熟</span>}</td>
                    </tr>
                  ))}
                  {rejected.length === 0 && <tr><td colSpan={4} className="px-2 py-8 text-center text-muted">当日无剔除股票</td></tr>}
                </tbody>
              </table>
            </div>
          </div>
        </div>
        {d.data_note && <div className="mt-3 rounded border border-border bg-base px-3 py-2 text-[10px] leading-4 text-muted">{d.data_note}</div>}
      </section>
    </div>
  )
}

function RulesTab({ rules, loading, showLegacy, setShowLegacy, onOpenRegister, onOpenDetail, onChanged }: {
  rules: RulebookRule[]
  loading: boolean
  showLegacy: boolean
  setShowLegacy: (v: boolean) => void
  onOpenRegister: () => void
  onOpenDetail: (r: RulebookRule) => void
  onChanged: () => void
}) {
  const evaluate = useMutation({
    mutationFn: (id: string) => api.rulebookEvaluateRule(id, true),
    onSuccess: () => { toast('已开始后台评估，完成后自动刷新', 'success'); onChanged() },
    onError: (e: Error) => toast(e.message, 'error'),
  })
  const confirm = useMutation({
    mutationFn: api.rulebookConfirmRule,
    onSuccess: () => { toast('已确认生效，将从下一份每日池开始参与剔除', 'success'); onChanged() },
    onError: (e: Error) => toast(e.message, 'error'),
  })
  const enable = useMutation({
    mutationFn: api.rulebookEnableRule,
    onSuccess: () => { toast('已恢复启用', 'success'); onChanged() },
    onError: (e: Error) => toast(e.message, 'error'),
  })
  const disable = useMutation({
    mutationFn: api.rulebookDisableRule,
    onSuccess: () => { toast('已停用，历史评估与记录保留', 'success'); onChanged() },
    onError: (e: Error) => toast(e.message, 'error'),
  })
  const remove = useMutation({
    mutationFn: api.rulebookRemoveRule,
    onSuccess: () => { toast('已移除', 'success'); onChanged() },
    onError: (e: Error) => toast(e.message, 'error'),
  })
  const activeRules = rules.filter(r => !r.legacy && r.status === 'active')
  const nonLegacy = rules.filter(r => !r.legacy)
  const legacy = rules.filter(r => r.legacy)
  const [confirmRemove, setConfirmRemove] = useState<string | null>(null)

  if (loading) return <div className="space-y-3"><Skeleton className="h-12 w-full" /><Skeleton className="h-40 w-full" /></div>

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2 text-xs text-secondary">
          <Badge tone="ok">生效中 {activeRules.length}</Badge>
          <span className="text-muted">过滤规则只引用信号库定义，不在此处创建或编辑条件；命中即剔除，不设池子数量上限、不评分、不调权。</span>
        </div>
        <div className="flex items-center gap-2">
          <label className="inline-flex items-center gap-1.5 text-[11px] text-muted">
            <input type="checkbox" checked={showLegacy} onChange={e => setShowLegacy(e.target.checked)} /> 显示历史遗留
          </label>
          <button type="button" onClick={onOpenRegister}
            className="inline-flex h-8 items-center gap-1.5 rounded-btn border border-accent/30 bg-accent/10 px-3 text-xs font-medium text-accent hover:bg-accent/20">
            <Plus size={14} /> 从信号库选择信号
          </button>
        </div>
      </div>

      {nonLegacy.length === 0 ? (
        <EmptyBox
          title="尚无过滤规则"
          desc="规则库初始化不预置任何规则。需要过滤条件时，先在「信号库」创建原子或复合信号（需为日线信号），再从这里选择信号注册；注册后先后台评估，评估通过并人工确认才会生效。"
          action={<button type="button" onClick={onOpenRegister} className="mt-2 inline-flex h-8 items-center gap-1.5 rounded-btn border border-accent/30 bg-accent/10 px-3 text-xs font-medium text-accent hover:bg-accent/20"><Plus size={14} /> 从信号库选择信号</button>}
        />
      ) : (
        <div className="space-y-2">
          {nonLegacy.map(rule => {
            const meta = STATUS_META[rule.status] || { label: rule.status, cls: 'bg-muted/10 text-muted border-border' }
            const val = rule.validation
            const signalName = rule.signal_snapshot?.signal?.name || rule.signal_id
            const busy = rule.evaluation_status === 'evaluating' || rule.evaluation_status === 'pending'
            return (
              <div key={rule.rule_id} className="rounded-card border border-border bg-surface p-3">
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <h3 className="text-sm font-medium text-foreground">{signalName}</h3>
                      <Badge tone={rule.status === 'active' ? 'ok' : rule.status === 'candidate' ? 'warn' : rule.status === 'rejected' ? 'danger' : 'muted'}>{meta?.label ?? rule.status}</Badge>
                      {busy && <Badge tone="accent"><Loader2 size={10} className="mr-1 animate-spin" />{EVAL_STATUS_LABEL[rule.evaluation_status || ''] ?? rule.evaluation_status}</Badge>}
                      {rule.snapshot_outdated && <Badge tone="warn" title="信号库中的信号定义已在注册后发生变化；已启用规则仍按注册时的快照执行"><AlertTriangle size={10} className="mr-0.5" />信号已更新 · 仍按快照执行</Badge>}
                      {rule.signal_missing && <Badge tone="danger">信号库中已找不到原信号 · 仍按快照执行</Badge>}
                      {rule.source && <span className="text-[10px] text-muted">来源 {SOURCE_LABEL[rule.source] ?? rule.source}</span>}
                    </div>
                    <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-muted">
                      <span className="font-mono">{rule.rule_id}</span>
                      <span>信号 <span className="font-mono text-secondary">{rule.signal_id}</span></span>
                      <span>快照版本 <span className="font-mono text-secondary">{shortHash(rule.signal_version)}</span></span>
                      {rule.status === 'disabled' && <span className="text-muted">停用后恢复无需重新评估，继续按原快照生效</span>}
                    </div>
                  </div>
                  <div className="flex flex-wrap items-center gap-1">
                    {rule.status === 'candidate' && (
                      <button type="button" onClick={() => confirm.mutate(rule.rule_id)} disabled={!val?.passed || confirm.isPending || busy}
                        title={val?.passed ? '评估已通过，人工确认后生效' : '需评估通过后才能确认生效'}
                        className="inline-flex h-7 items-center gap-1 rounded-btn border border-emerald-500/30 bg-emerald-500/10 px-2 text-[11px] text-emerald-500 hover:bg-emerald-500/20 disabled:cursor-not-allowed disabled:opacity-40">
                        <Check size={12} /> 确认生效
                      </button>
                    )}
                    {rule.status === 'active' && (
                      <button type="button" onClick={() => disable.mutate(rule.rule_id)} disabled={disable.isPending}
                        className="inline-flex h-7 items-center gap-1 rounded-btn border border-border bg-base px-2 text-[11px] text-secondary hover:text-foreground disabled:opacity-40">
                        <Ban size={12} /> 停用
                      </button>
                    )}
                    {rule.status === 'disabled' && (
                      <button type="button" onClick={() => enable.mutate(rule.rule_id)} disabled={enable.isPending}
                        className="inline-flex h-7 items-center gap-1 rounded-btn border border-emerald-500/30 bg-emerald-500/10 px-2 text-[11px] text-emerald-500 hover:bg-emerald-500/20 disabled:opacity-40">
                        <RotateCcw size={12} /> 恢复
                      </button>
                    )}
                    {!busy && (
                      <button type="button" onClick={() => evaluate.mutate(rule.rule_id)} disabled={evaluate.isPending}
                        className="inline-flex h-7 items-center gap-1 rounded-btn border border-border bg-base px-2 text-[11px] text-secondary hover:text-foreground disabled:opacity-40">
                        <Play size={12} /> {val ? '重新评估' : '评估'}
                      </button>
                    )}
                    <button type="button" onClick={() => onOpenDetail({ ...rule })}
                      className="inline-flex h-7 items-center gap-1 rounded-btn border border-border bg-base px-2 text-[11px] text-secondary hover:text-foreground">
                      <Eye size={12} /> 报告
                    </button>
                    {rule.status !== 'active' && (
                      confirmRemove === rule.rule_id ? (
                        <button type="button" onClick={() => { remove.mutate(rule.rule_id); setConfirmRemove(null) }} disabled={remove.isPending}
                          className="inline-flex h-7 items-center gap-1 rounded-btn border border-red-500/40 bg-red-500/15 px-2 text-[11px] font-medium text-red-400">
                          <Trash2 size={12} /> 确认移除
                        </button>
                      ) : (
                        <button type="button" onClick={() => { setConfirmRemove(rule.rule_id); setTimeout(() => setConfirmRemove(cur => cur === rule.rule_id ? null : cur), 3000) }}
                          className="inline-flex h-7 items-center gap-1 rounded-btn border border-border bg-base px-2 text-[11px] text-muted hover:text-red-400">
                          <Trash2 size={12} /> 移除
                        </button>
                      )
                    )}
                  </div>
                </div>

                <div className="mt-3 grid grid-cols-2 gap-2 sm:grid-cols-4 lg:grid-cols-7">
                  <MetricBox label="评估结论" value={val ? (val.passed ? '通过' : '未通过') : (busy ? '评估中' : '未评估')} />
                  <MetricBox label="开发窗区分度" value={num(val?.dev?.main?.discrimination)} />
                  <MetricBox label="留出窗区分度" value={num(val?.holdout?.main?.discrimination)} />
                  <MetricBox label="日均剔除比例" value={pct(val?.dev?.removal?.avg_removal_ratio ?? rule.removal_ratio)} />
                  <MetricBox label="最大日剔除" value={pct(val?.dev?.removal?.max_removal_ratio)} />
                  <MetricBox label="顶部重叠率" value={pct(val?.dev?.redundancy?.max_overlap)} />
                  <MetricBox label="日均池子" value={num(val?.dev?.pool?.combined_avg_pool_size, 1)} />
                </div>
                {val?.reasons && val.reasons.length > 0 && (
                  <div className="mt-2 text-[11px] text-red-400">未通过原因：{val.reasons.join('；')}</div>
                )}
                {val?.warnings && val.warnings.length > 0 && (
                  <div className="mt-2 text-[11px] text-amber-500">{val.warnings.join('；')}</div>
                )}
              </div>
            )
          })}
        </div>
      )}

      {showLegacy && legacy.length > 0 && (
        <section className="rounded-card border border-border bg-surface p-3">
          <SectionTitle right={<span className="text-[10px] text-muted">已停用且不参与过滤，只保留只读记录与历史评估</span>}>历史遗留规则（旧规则库迁移）</SectionTitle>
          <div className="space-y-2">
            {legacy.map(rule => (
              <div key={rule.rule_id} className="flex flex-wrap items-center justify-between gap-2 rounded-btn border border-border bg-base px-3 py-2">
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="truncate text-xs text-secondary">{rule.legacy_definition?.name || rule.signal_id || rule.rule_id}</span>
                    <Badge tone="muted">已停用 · legacy</Badge>
                    {rule.legacy_type && <Badge tone="muted">{rule.legacy_type}</Badge>}
                  </div>
                  <div className="mt-0.5 font-mono text-[10px] text-muted">{rule.rule_id} · 来源 {rule.source}</div>
                </div>
                <button type="button" onClick={() => onOpenDetail({ ...rule })}
                  className="inline-flex h-7 items-center gap-1 rounded-btn border border-border bg-surface px-2 text-[11px] text-secondary hover:text-foreground">
                  <Eye size={12} /> 历史记录
                </button>
              </div>
            ))}
          </div>
        </section>
      )}
    </div>
  )
}

function RegisterModal({ existing, onClose, onDone }: {
  existing: RulebookRule[]
  onClose: () => void
  onDone: (rule: RulebookRule) => void
}) {
  const [search, setSearch] = useState('')
  const signals = useQuery({ queryKey: QK.customSignals, queryFn: api.customSignalsList })
  const register = useMutation({
    mutationFn: (signalId: string) => api.rulebookRegisterRule(signalId, true),
    onSuccess: (rule) => onDone(rule),
    onError: (e: Error) => toast(e.message, 'error'),
  })
  const registered = useMemo(() => {
    const map = new Map<string, RulebookRule>()
    for (const r of existing) {
      if (r.legacy || r.status === 'rejected') continue
      if (!map.has(r.signal_id)) map.set(r.signal_id, r)
    }
    return map
  }, [existing])
  const list = (signals.data?.signals ?? [])
    .filter(s => !s.archived && (s.timeframe ?? 'daily') === 'daily')
    .filter(s => !search.trim() || s.name.toLowerCase().includes(search.trim().toLowerCase()) || s.id.includes(search.trim()))
  return (
    <Modal onClose={onClose} ariaLabel="从信号库选择信号" panelClassName="w-[94vw] max-w-3xl max-h-[86vh] overflow-hidden rounded-card border border-border bg-surface shadow-xl">
      <div className="flex items-center justify-between border-b border-border px-4 py-3">
        <div>
          <h2 className="text-sm font-semibold text-foreground">从信号库选择信号</h2>
          <p className="mt-0.5 text-[11px] text-muted">只注册信号引用与版本快照；不在规则库内创建或编辑条件。复合信号需先在信号库用 AND/OR/NOT 组合。</p>
        </div>
        <button type="button" onClick={onClose} className="rounded p-1 text-muted hover:text-foreground"><X size={16} /></button>
      </div>
      <div className="border-b border-border px-4 py-2">
        <input value={search} onChange={e => setSearch(e.target.value)} placeholder="搜索信号名称或 id"
          className="h-8 w-full rounded-btn border border-border bg-base px-2.5 text-xs text-foreground placeholder:text-muted/60" />
      </div>
      <div className="max-h-[62vh] overflow-y-auto p-3">
        {signals.isLoading && <div className="space-y-2"><Skeleton className="h-12 w-full" /><Skeleton className="h-12 w-full" /></div>}
        {!signals.isLoading && list.length === 0 && (
          <div className="py-10 text-center text-xs text-muted">信号库中没有可用的日线信号；请先到「信号库」创建原子或复合信号。</div>
        )}
        <div className="space-y-2">
          {list.map(sig => {
            const existingRule = registered.get(sig.id)
            const activeOrPending = existingRule && existingRule.status !== 'disabled'
            return (
              <div key={sig.id} className="flex items-center justify-between gap-3 rounded-btn border border-border bg-base px-3 py-2">
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="truncate text-xs font-medium text-foreground">{sig.name}</span>
                    <Badge tone="muted">{sig.type === 'composite' ? '复合信号' : '原子信号'}</Badge>
                    {sig.kind && <Badge tone="muted">{sig.kind === 'entry' ? '入场' : sig.kind === 'exit' ? '出场' : '出入通用'}</Badge>}
                    {existingRule && <Badge tone={existingRule.status === 'active' ? 'ok' : existingRule.status === 'disabled' ? 'muted' : 'warn'}>已注册 · {STATUS_META[existingRule.status]?.label ?? existingRule.status}</Badge>}
                  </div>
                  <div className="mt-0.5 truncate font-mono text-[10px] text-muted">{sig.id}</div>
                </div>
                <button type="button" disabled={!!activeOrPending || register.isPending} onClick={() => register.mutate(sig.id)}
                  title={activeOrPending ? '该信号已有生效或候选中的过滤规则' : existingRule?.status === 'disabled' ? '将创建新的候选版本；旧停用记录保留' : '注册为过滤规则候选并开始评估'}
                  className="inline-flex h-7 shrink-0 items-center gap-1 rounded-btn border border-accent/30 bg-accent/10 px-2.5 text-[11px] font-medium text-accent hover:bg-accent/20 disabled:cursor-not-allowed disabled:opacity-40">
                  {register.isPending && register.variables === sig.id ? <Loader2 size={12} className="animate-spin" /> : <Plus size={12} />}
                  {existingRule?.status === 'disabled' ? '注册新版快照' : '注册为过滤规则'}
                </button>
              </div>
            )
          })}
        </div>
      </div>
    </Modal>
  )
}

function DetailModal({ rule, onClose, onChanged }: {
  rule: RulebookRule
  onClose: () => void
  onChanged: (rule: RulebookRule) => void
}) {
  const history = useQuery({ queryKey: QK.rulebookEvaluations(rule.rule_id), queryFn: () => api.rulebookEvaluations(rule.rule_id) })
  const [selectedId, setSelectedId] = useState<string>('latest')
  const items = history.data?.evaluations ?? []
  const selected = selectedId === 'latest' ? (items[0] || null) : (items.find(e => e.evaluation_id === selectedId) || null)
  const live = useQuery({
    queryKey: ['rulebook', 'rule-live', rule.rule_id],
    queryFn: () => api.rulebookRule(rule.rule_id),
    initialData: rule,
    enabled: !rule.legacy,
  })
  const cur = live.data ?? rule
  const evaluation = useMutation({
    mutationFn: () => api.rulebookEvaluateRule(cur.rule_id, true),
    onSuccess: (r) => { toast('已开始后台评估', 'success'); onChanged(r); void history.refetch() },
    onError: (e: Error) => toast(e.message, 'error'),
  })
  const confirm = useMutation({
    mutationFn: () => api.rulebookConfirmRule(cur.rule_id),
    onSuccess: (r) => { toast('已确认生效', 'success'); onChanged(r) },
    onError: (e: Error) => toast(e.message, 'error'),
  })
  const signal = cur.signal_snapshot?.signal
  const validation = selected || cur.validation
  return (
    <Modal onClose={onClose} ariaLabel="过滤规则评估报告" panelClassName="w-[96vw] max-w-5xl max-h-[90vh] flex flex-col rounded-card border border-border bg-surface shadow-xl">
      <div className="flex items-start justify-between gap-3 border-b border-border px-4 py-3">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-sm font-semibold text-foreground">{signal?.name || cur.signal_id}</h2>
            {cur.legacy ? <Badge tone="muted">legacy · 已停用</Badge> : <Badge tone={cur.status === 'active' ? 'ok' : cur.status === 'candidate' ? 'warn' : cur.status === 'rejected' ? 'danger' : 'muted'}>{STATUS_META[cur.status]?.label ?? cur.status}</Badge>}
            {cur.evaluation_status === 'evaluating' && <Badge tone="accent"><Loader2 size={10} className="mr-1 animate-spin" />评估中</Badge>}
            {cur.snapshot_outdated && <Badge tone="warn">信号库已更新 · 当前仍按注册快照</Badge>}
          </div>
          <div className="mt-1 font-mono text-[10px] text-muted">
            {cur.rule_id} · 信号 {cur.signal_id} · 快照 {shortHash(cur.signal_version)}{cur.created_at ? ` · 创建 ${cur.created_at.replace('T', ' ')}` : ''}
          </div>
        </div>
        <div className="flex shrink-0 items-center gap-1.5">
          {!cur.legacy && cur.evaluation_status !== 'evaluating' && (
            <button type="button" onClick={() => evaluation.mutate()} disabled={evaluation.isPending}
              className="inline-flex h-7 items-center gap-1 rounded-btn border border-border bg-base px-2 text-[11px] text-secondary hover:text-foreground disabled:opacity-40"><Play size={12} /> 重新评估</button>
          )}
          {!cur.legacy && cur.status === 'candidate' && (
            <button type="button" onClick={() => confirm.mutate()} disabled={!cur.validation?.passed || confirm.isPending || cur.evaluation_status === 'evaluating'}
              className="inline-flex h-7 items-center gap-1 rounded-btn border border-emerald-500/30 bg-emerald-500/10 px-2 text-[11px] text-emerald-500 hover:bg-emerald-500/20 disabled:opacity-40"><Check size={12} /> 确认生效</button>
          )}
          <button type="button" onClick={onClose} className="rounded p-1 text-muted hover:text-foreground"><X size={16} /></button>
        </div>
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto p-4">
        {items.length > 1 && (
          <div className="mb-3 flex flex-wrap items-center gap-1.5">
            <span className="text-[11px] text-muted">评估历史</span>
            <button type="button" onClick={() => setSelectedId('latest')} className={`rounded border px-2 py-0.5 text-[10px] ${selectedId === 'latest' ? 'border-accent/40 bg-accent/10 text-accent' : 'border-border text-secondary'}`}>最近一次</button>
            {items.slice(0, 8).map((e, i) => (
              <button key={e.evaluation_id || i} type="button" onClick={() => setSelectedId(e.evaluation_id || '')}
                className={`rounded border px-2 py-0.5 font-mono text-[10px] ${selectedId === e.evaluation_id ? 'border-accent/40 bg-accent/10 text-accent' : 'border-border text-secondary'}`}
                title={e.reasons?.join('；')}>
                {e.evaluated_at?.slice(5, 16).replace('T', ' ')} · {e.passed ? '通过' : '未通过'}
              </button>
            ))}
          </div>
        )}
        {cur.legacy && (
          <div className="mb-3 rounded-card border border-border bg-base p-3 text-xs text-secondary">
            <div className="font-medium text-foreground">旧规则库定义（历史只读）</div>
            <pre className="mt-2 max-h-52 overflow-auto whitespace-pre-wrap rounded bg-elevated/50 p-2 font-mono text-[10px] text-muted">{JSON.stringify(cur.legacy_definition || {}, null, 2)}</pre>
          </div>
        )}
        <ValidationView val={validation as RulebookValidation | null | undefined} evalWindow={cur.validation?.eval_window} />
        {history.isLoading && <div className="mt-3 text-xs text-muted">加载评估历史…</div>}
      </div>
    </Modal>
  )
}

const SETTING_FIELDS: Array<{ key: string; label: string; kind: 'int' | 'float' | 'pct' }> = [
  { key: 'eval_years', label: '评估历史年数', kind: 'int' },
  { key: 'holdout_months', label: '留出窗口（自然月）', kind: 'int' },
  { key: 'main_horizon', label: '主判定持有期（交易日）', kind: 'int' },
  { key: 'min_eval_samples', label: '最小有效剔除样本', kind: 'int' },
  { key: 'min_discrimination', label: '最小区分度（保留−剔除）', kind: 'float' },
  { key: 'max_negative_month_ratio', label: '负区分度月份占比上限', kind: 'pct' },
  { key: 'max_removal_ratio', label: '日均剔除比例上限', kind: 'pct' },
  { key: 'min_pool_size', label: '叠加后日均池子只数下限', kind: 'int' },
  { key: 'min_pool_ratio', label: '叠加后日均池子占比下限', kind: 'pct' },
  { key: 'redundancy_threshold', label: '命中重叠率冗余阈值', kind: 'pct' },
]

function SettingsModal({ settings, onClose, onSaved }: {
  settings: Record<string, any>
  onClose: () => void
  onSaved: () => void
}) {
  const [draft, setDraft] = useState<Record<string, string>>(() => Object.fromEntries(
    SETTING_FIELDS.map(f => [f.key, String(settings[f.key] ?? '')]),
  ))
  const save = useMutation({
    mutationFn: () => {
      const updates: Record<string, unknown> = {}
      for (const f of SETTING_FIELDS) {
        const raw = draft[f.key]
        if (raw === '' || raw === undefined) continue
        const n = Number(raw)
        if (!Number.isFinite(n)) throw new Error(`${f.label} 必须是数字`)
        updates[f.key] = f.kind === 'int' ? Math.round(n) : n
      }
      return api.rulebookUpdateSettings(updates)
    },
    onSuccess: () => { toast('评估参数已保存，下次评估生效', 'success'); onSaved() },
    onError: (e: Error) => toast(e.message, 'error'),
  })
  return (
    <Modal onClose={onClose} ariaLabel="评估参数设置" panelClassName="w-[92vw] max-w-2xl max-h-[86vh] overflow-y-auto rounded-card border border-border bg-surface shadow-xl">
      <div className="flex items-center justify-between border-b border-border px-4 py-3">
        <div>
          <h2 className="text-sm font-semibold text-foreground">评估参数</h2>
          <p className="mt-0.5 text-[11px] text-muted">所有评估门槛均可调整；仅影响后续评估与准入结论，不自动启用或停用规则。</p>
        </div>
        <button type="button" onClick={onClose} className="rounded p-1 text-muted hover:text-foreground"><X size={16} /></button>
      </div>
      <div className="grid grid-cols-1 gap-3 p-4 sm:grid-cols-2">
        {SETTING_FIELDS.map(f => (
          <label key={f.key} className="block text-xs">
            <span className="text-secondary">{f.label}</span>
            <input type="number" step={f.kind === 'float' ? '0.0001' : f.kind === 'pct' ? '0.01' : '1'}
              value={draft[f.key] ?? ''} onChange={e => setDraft(d => ({ ...d, [f.key]: e.target.value }))}
              className="mt-1 h-8 w-full rounded-btn border border-border bg-base px-2 font-mono text-xs text-foreground" />
            <span className="mt-0.5 block font-mono text-[10px] text-muted">{f.key}{f.kind === 'pct' ? ' · 小数形式，如 0.6 表示 60%' : ''}</span>
          </label>
        ))}
      </div>
      <div className="flex justify-end gap-2 border-t border-border px-4 py-3">
        <button type="button" onClick={onClose} className="h-8 rounded-btn border border-border px-3 text-xs text-secondary hover:text-foreground">取消</button>
        <button type="button" onClick={() => save.mutate()} disabled={save.isPending}
          className="inline-flex h-8 items-center gap-1.5 rounded-btn border border-accent/30 bg-accent/10 px-3 text-xs font-medium text-accent hover:bg-accent/20 disabled:opacity-40">
          <Check size={13} /> {save.isPending ? '保存中…' : '保存参数'}
        </button>
      </div>
    </Modal>
  )
}
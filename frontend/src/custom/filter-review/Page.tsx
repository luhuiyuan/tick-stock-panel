import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  CalendarRange, CheckCircle2, Database, Info, Loader2,
  RefreshCw, ShieldCheck, XCircle,
} from 'lucide-react'
import {
  api, type SignalForwardJob, type WaveFilterRule, type WaveRuleStat,
} from '@/lib/api'
import { cn } from '@/lib/cn'
import { fmtPct } from '@/lib/format'
import { PageHeader } from '@/components/PageHeader'

/**
 * 过滤规则验证 — 用全市场 L0 波段(与 phase-lab「价格结构识别」同一套摆动算法)
 * 作为「赚钱机会全集」的分母, 回答一个问题:
 * 「如果采纳某条过滤规则(如 60日线不穿不进), 我会放走多少上涨机会、躲掉多少下跌?」
 *
 * 判定口径: 波段启动日收盘时, 条件已连续 N 个交易日成立(如 close > ma60)
 *   - 成立 → 这波你能做 / 躲得掉
 *   - 不成立(或均线 warmup 不足) → 被规则放走
 * 涨波段被放走 = 错过的赚钱机会(按涨幅分档); 跌波段被放走 = 没躲掉的下跌。
 */

const N_CHOICES = [1, 3, 5, 10]

const isNum = (v: number | null | undefined): v is number =>
  v != null && Number.isFinite(v)

type Verdict = { tone: 'good' | 'harm' | 'light' | 'thin' | 'na'; badge: string; text: string }

function verdictOf(up?: WaveRuleStat, down?: WaveRuleStat): Verdict {
  if (!up || !up.total) return { tone: 'na', badge: '区间内无波段', text: '' }
  if ((up.released_count ?? 0) + (down?.released_count ?? 0) < 20) {
    return { tone: 'thin', badge: '样本不足', text: '被放走的波段太少, 统计不稳' }
  }
  const share = up.released_share ?? 0
  const released = up.released_mean_return
  const kept = up.kept_mean_return
  if (share < 0.08) {
    return {
      tone: 'light', badge: '几乎不挡机会',
      text: `只放走了 ${Math.round(share * 100)}% 的上涨波段, 这条规则基本不影响操作`,
    }
  }
  if (isNum(released) && isNum(kept) && released > kept) {
    return {
      tone: 'harm', badge: '会误杀好机会',
      text: `放走的上涨波段(${fmtPct(released)})平均比保留的(${fmtPct(kept)})还强, 加这条规则会把好行情拒之门外`,
    }
  }
  if (isNum(released) && isNum(kept)) {
    const cost = kept - released
    return {
      tone: 'good', badge: '值得加上',
      text: `放走的上涨波段平均比保留的弱 ${fmtPct(cost)}; 跌波段里另有 ${down?.kept_count ?? 0} 段下跌被规则躲掉`,
    }
  }
  return { tone: 'na', badge: '暂无数据', text: '' }
}

const VERDICT_STYLE: Record<Verdict['tone'], { badge: string; icon: typeof ShieldCheck }> = {
  good: { badge: 'bg-bull/12 text-bull border-bull/30', icon: CheckCircle2 },
  harm: { badge: 'bg-bear/12 text-bear border-bear/30', icon: XCircle },
  light: { badge: 'bg-elevated text-secondary border-border', icon: Info },
  thin: { badge: 'bg-warning/12 text-warning border-warning/30', icon: Info },
  na: { badge: 'bg-elevated text-muted border-border', icon: Database },
}

const BUCKET_ORDER = ['<5%', '5-10%', '10-30%', '≥30%']

function GroupRow({
  title, tone, stat, releaseLabel,
}: {
  title: string
  tone: 'up' | 'down'
  stat?: WaveRuleStat
  releaseLabel: string
}) {
  const retCls = (v: number | null | undefined) =>
    cn('font-mono tabular-nums', isNum(v) ? (v >= 0 ? 'text-bull' : 'text-bear') : 'text-muted')
  const kept = stat?.kept_count ?? 0
  const released = stat?.released_count ?? 0
  const total = stat?.total ?? 0
  return (
    <div className="rounded-lg border border-border bg-elevated/40 px-3 py-2.5">
      <div className="flex items-center justify-between gap-2 text-[11px]">
        <span className={cn('font-medium', tone === 'up' ? 'text-bull' : 'text-bear')}>{title}</span>
        <span className="text-[10px] text-muted">共 {total} 段</span>
      </div>
      <div className="mt-2 grid grid-cols-3 gap-2 text-center">
        <div>
          <div className="font-mono text-[13px] font-semibold tabular-nums text-foreground">{kept}</div>
          <div className="text-[9px] text-muted">
            {tone === 'up' ? '能做' : '躲掉'} · {isNum(stat?.kept_share) ? `${Math.round(stat!.kept_share * 100)}%` : '—'}
          </div>
        </div>
        <div>
          <div className={cn('font-mono text-[13px] font-semibold tabular-nums', released > 0 ? 'text-warning' : 'text-muted')}>
            {released}
          </div>
          <div className="text-[9px] text-muted">
            {releaseLabel} · {isNum(stat?.released_share) ? `${Math.round(stat!.released_share * 100)}%` : '—'}
          </div>
        </div>
        <div>
          <div className={retCls(tone === 'up' ? stat?.released_mean_return : stat?.released_worst_return)}>
            {tone === 'up'
              ? (isNum(stat?.released_mean_return) ? fmtPct(stat!.released_mean_return) : '—')
              : (isNum(stat?.released_worst_return) ? fmtPct(stat!.released_worst_return) : '—')}
          </div>
          <div className="text-[9px] text-muted">放走{tone === 'up' ? '平均涨幅' : '最深跌幅'}</div>
        </div>
      </div>
      {tone === 'up' && released > 0 && (
        <div className="mt-2 flex flex-wrap items-center gap-1 border-t border-border pt-1.5">
          <span className="text-[9px] text-muted">放走的按涨幅分档:</span>
          {BUCKET_ORDER.map(label => {
            const n = stat?.released_buckets?.[label] ?? 0
            if (!n) return null
            return (
              <span key={label} className="rounded bg-warning/10 px-1.5 py-0.5 text-[9px] text-warning">
                {label}: {n}
              </span>
            )
          })}
        </div>
      )}
    </div>
  )
}

function FilterRuleCard({ rule, rows }: { rule: WaveFilterRule; rows: WaveRuleStat[] }) {
  const up = rows.find(r => r.state === 'UP')
  const down = rows.find(r => r.state === 'DOWN')
  const verdict = verdictOf(up, down)
  const style = VERDICT_STYLE[verdict.tone]
  const Icon = style.icon
  return (
    <div className="rounded-lg border border-border bg-surface p-3.5">
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <span className="text-[13px] font-semibold text-foreground">{rule.name}</span>
            <span className="font-mono text-[10px] text-muted">{rule.id}</span>
          </div>
          <p className="mt-1 text-[11px] leading-relaxed text-muted">{rule.description}</p>
        </div>
        <span className={cn('shrink-0 rounded border px-2 py-0.5 text-[10px] font-medium', style.badge)}>
          {verdict.badge}
        </span>
      </div>

      <div className="mt-3 space-y-2">
        <GroupRow title="上涨波段 (赚钱机会)" tone="up" stat={up} releaseLabel="放走" />
        <GroupRow title="下跌波段 (风险)" tone="down" stat={down} releaseLabel="没躲掉" />
      </div>

      {verdict.text && (
        <div className="mt-2.5 flex items-start gap-1.5 border-t border-border pt-2.5">
          <Icon className={cn(
            'mt-0.5 h-3.5 w-3.5 shrink-0',
            verdict.tone === 'good' ? 'text-bull' : verdict.tone === 'harm' ? 'text-bear' : 'text-secondary',
          )} />
          <p className="text-[11px] leading-relaxed text-secondary">{verdict.text}</p>
        </div>
      )}
    </div>
  )
}

export function FilterReview() {
  const qc = useQueryClient()
  const defaults = useQuery({
    queryKey: ['sf-default-config'],
    queryFn: api.signalForwardDefaultConfig,
    staleTime: 60_000,
  })
  const [cfg, setCfg] = useState<{ date_from: string; date_to: string; nDays: number } | null>(null)
  const [jobId, setJobId] = useState<string | null>(null)

  useEffect(() => {
    if (defaults.data && !cfg) {
      setCfg({ date_from: defaults.data.date_from, date_to: defaults.data.date_to, nDays: 3 })
    }
  }, [defaults.data]) // eslint-disable-line react-hooks/exhaustive-deps

  const statusQ = useQuery({
    queryKey: ['filter-review-status', jobId],
    queryFn: () => api.filterReviewStatus(jobId ?? ''),
    staleTime: 5_000,
    refetchInterval: q => {
      const s = (q as unknown as { state?: { data?: { job?: SignalForwardJob | null } } })
        .state?.data?.job?.status
      return s && !['succeeded', 'failed', 'cancelled'].includes(s) ? 1500 : false
    },
  })
  const meta = statusQ.data?.meta

  const summaryQ = useQuery({
    queryKey: ['filter-review-summary', cfg?.date_from, cfg?.date_to, cfg?.nDays],
    queryFn: () => api.filterReviewSummary({
      date_from: cfg!.date_from, date_to: cfg!.date_to, n_days: cfg!.nDays,
    }),
    enabled: Boolean(cfg) && Boolean(meta?.computed),
    retry: false,
    staleTime: 60_000,
  })

  const rebuild = useMutation({
    mutationFn: () => api.filterReviewRebuild(),
    onSuccess: r => setJobId(r.job_id),
  })
  useEffect(() => {
    const s = statusQ.data?.job?.status
    if (s === 'succeeded') {
      void qc.invalidateQueries({ queryKey: ['filter-review-summary'] })
      setJobId(null)
    }
  }, [statusQ.data?.job?.status]) // eslint-disable-line react-hooks/exhaustive-deps

  const running = Boolean(jobId) && !['succeeded', 'failed', 'cancelled'].includes(statusQ.data?.job?.status ?? '')
  const summary = summaryQ.data
  // 分母: 区间内涨/跌波段总数(各规则相同)
  const upTotal = summary?.rows.find(r => r.state === 'UP')?.total ?? 0
  const downTotal = summary?.rows.find(r => r.state === 'DOWN')?.total ?? 0

  return (
    <div className="flex h-full min-h-0 flex-col bg-background">
      <PageHeader
        title="过滤规则验证"
        subtitle="以全市场 L0 波段为机会全集 · 看每条规则会放走多少上涨、躲掉多少下跌"
        right={
          cfg && (
            <div className="flex flex-wrap items-center justify-end gap-2">
              <div className="flex items-center gap-1">
                <CalendarRange className="h-3.5 w-3.5 text-accent" />
                <span className="text-[11px] text-secondary">统计区间</span>
                <input
                  type="date"
                  aria-label="开始日期"
                  className="rounded border border-border bg-elevated px-1.5 py-1 text-[11px] text-foreground"
                  value={cfg.date_from}
                  max={cfg.date_to}
                  onChange={e => setCfg({ ...cfg, date_from: e.target.value })}
                />
                <span className="text-[11px] text-muted">至</span>
                <input
                  type="date"
                  aria-label="结束日期"
                  className="rounded border border-border bg-elevated px-1.5 py-1 text-[11px] text-foreground"
                  value={cfg.date_to}
                  min={cfg.date_from}
                  onChange={e => setCfg({ ...cfg, date_to: e.target.value })}
                />
              </div>
              <label className="flex items-center gap-1 text-[11px] text-secondary">
                启动前连续
                <select
                  aria-label="连续站稳天数"
                  className="rounded border border-border bg-elevated px-1 py-1 text-[11px] text-foreground"
                  value={cfg.nDays}
                  onChange={e => setCfg({ ...cfg, nDays: Number(e.target.value) })}
                >
                  {N_CHOICES.map(n => <option key={n} value={n}>{n}</option>)}
                </select>
                日站稳
              </label>
              <button
                type="button"
                onClick={() => qc.invalidateQueries({ queryKey: ['filter-review-summary'] })}
                className="inline-flex items-center gap-1.5 rounded border border-border bg-surface px-2.5 py-1.5 text-[11px] text-secondary transition hover:border-accent/40 hover:text-foreground"
              >
                <RefreshCw className="h-3.5 w-3.5" />
                刷新
              </button>
              <button
                type="button"
                className="inline-flex items-center gap-1.5 rounded bg-accent px-3 py-1.5 text-[11px] font-medium text-white transition hover:opacity-90 disabled:opacity-45"
                disabled={running || rebuild.isPending}
                onClick={() => rebuild.mutate()}
                title="全市场重算 L0 波段(全历史), 几分钟"
              >
                {running ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Database className="h-3.5 w-3.5" />}
                {running ? `重算中 ${statusQ.data?.job?.progress ?? 0}%` : '重算波段'}
              </button>
              {(rebuild.isError || statusQ.data?.job?.status === 'failed') && (
                <span className="text-[11px] text-danger">
                  失败：{String(rebuild.error ?? statusQ.data?.job?.error ?? '')}
                </span>
              )}
            </div>
          )
        }
      />

      {!meta?.computed && !running && (
        <div className="flex flex-1 flex-col items-center justify-center gap-2 px-6 text-center">
          <Database className="h-8 w-8 text-muted" />
          <div className="text-sm text-foreground">波段库还没算好</div>
          <div className="max-w-md text-xs text-muted">
            点右上角「重算波段」: 系统会用与 phase-lab 相同的 L0 摆动算法把全市场历史的涨/跌波段全部算出来（几分钟），之后这里就能统计每条过滤规则放走了多少机会。
          </div>
        </div>
      )}

      {running && (
        <div className="flex flex-1 flex-col items-center justify-center gap-2">
          <Loader2 className="h-6 w-6 animate-spin text-accent" />
          <div className="text-sm text-muted">正在重算全市场 L0 波段… {statusQ.data?.job?.progress ?? 0}%</div>
          <div className="text-[11px] text-muted">{statusQ.data?.job?.message ?? ''}</div>
        </div>
      )}

      {meta?.computed && summary && (
        <div className="min-h-0 flex-1 space-y-3 overflow-y-auto p-3">
          {/* 分母横幅 */}
          <div className="flex flex-wrap items-center gap-x-6 gap-y-1 rounded-lg border border-border bg-surface px-3.5 py-2.5">
            <span className="text-[12px] text-secondary">
              统计分母: 区间内上涨波段 <b className="font-mono text-bull">{upTotal}</b> 段 ·
              下跌波段 <b className="font-mono text-bear">{downTotal}</b> 段
            </span>
            <span className="text-[10px] text-muted">
              波段库 {summary.total.toLocaleString()} 段(全历史) · 数据截至 {summary.as_of} · 判定口径: 启动日已连续 {summary.n_days} 日站稳
            </span>
          </div>

          {upTotal === 0 ? (
            <div className="rounded-lg border border-border bg-surface px-4 py-10 text-center text-[11px] text-muted">
              该区间没有波段数据, 请调整统计区间
            </div>
          ) : (
            <div className="grid grid-cols-1 gap-3 2xl:grid-cols-2">
              {summary.rules.map(rule => (
                <FilterRuleCard
                  key={rule.id}
                  rule={rule}
                  rows={summary.rows.filter(r => r.rule_id === rule.id)}
                />
              ))}
            </div>
          )}

          <div className="flex items-start gap-1.5 text-[10px] leading-relaxed text-muted">
            <Info className="mt-0.5 h-3 w-3 shrink-0" />
            波段口径与 phase-lab「价格结构识别」一致: 3 根K线确认的摆动点, 相邻摆动点之间为一段(涨/跌), 只含已闭合段。
            「启动前连续 N 日站稳」= 波段启动日收盘时, 条件已连续 N 个交易日成立; 均线 warmup 期视为未站稳。
            被放走的上涨波段按涨幅分档列出, 看清放走的是小虾米还是大鱼。历史统计不构成投资建议。
          </div>
        </div>
      )}

      {meta?.computed && summaryQ.isError && (
        <div className="flex flex-1 items-center justify-center text-sm text-muted">统计加载失败, 请刷新重试</div>
      )}
    </div>
  )
}

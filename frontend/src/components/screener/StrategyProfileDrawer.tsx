import { Archive, Loader2, X } from 'lucide-react'
import { Modal } from '@/components/Modal'
import { cn } from '@/lib/cn'
import type { StrategyDetail } from '@/lib/api'
import { useStrategyProfile } from '@/lib/useStrategyProfiles'

const fmtPct = (v: number | null | undefined): string =>
  v == null ? '—' : `${v >= 0 ? '+' : ''}${(v * 100).toFixed(1)}%`
const fmtNum = (v: number | null | undefined, digits = 2): string =>
  v == null ? '—' : v.toFixed(digits)
const fmtTime = (iso: string | null | undefined): string =>
  iso ? (iso.length >= 16 ? `${iso.slice(5, 10)} ${iso.slice(11, 16)}` : iso) : '—'

interface Props {
  strategyId: string | null
  strategy?: StrategyDetail
  onClose: () => void
}

function MetricCell({ label, value, tone }: { label: string; value: string; tone?: 'up' | 'down' }) {
  return (
    <div className="rounded-btn border border-border bg-base/40 px-2.5 py-2">
      <p className="text-[10px] text-muted">{label}</p>
      <p className={cn('mt-0.5 text-sm font-medium tabular-nums', tone === 'up' && 'text-danger', tone === 'down' && 'text-emerald-600')}>{value}</p>
    </div>
  )
}

/** 策略档案详情抽屉: 历次回测轨迹 + 派生摘要 (只读, 不含人工评级)。 */
export function StrategyProfileDrawer({ strategyId, strategy, onClose }: Props) {
  const { profile, isLoading } = useStrategyProfile(strategyId)
  const summary = profile?.summary
  const runs = profile?.profile?.runs ?? []

  const name = strategy?.name ?? profile?.name ?? strategyId ?? ''

  return (
    <Modal
      active={!!strategyId}
      onClose={onClose}
      ariaLabel="策略档案"
      overlayClassName="fixed inset-0 z-50 flex justify-end bg-black/50 backdrop-blur-sm"
      panelClassName="flex h-full w-[92%] max-w-xl flex-col overflow-hidden rounded-l-card border-y border-l border-border bg-surface shadow-2xl"
    >
      <header className="flex shrink-0 items-start justify-between gap-3 border-b border-border px-4 py-3">
        <div className="min-w-0">
          <h3 className="truncate text-sm font-semibold text-foreground" title={name}>{name}</h3>
          <p className="mt-0.5 truncate text-[10px] text-muted">{strategyId}</p>
        </div>
        <button type="button" aria-label="关闭档案" onClick={onClose} className="rounded p-1 text-muted hover:bg-elevated hover:text-foreground">
          <X className="h-4 w-4" />
        </button>
      </header>

      <div className="min-h-0 flex-1 overflow-y-auto px-4 py-3">
        {isLoading && <p className="flex items-center justify-center gap-2 py-8 text-xs text-muted"><Loader2 className="h-4 w-4 animate-spin" />档案加载中…</p>}

        {!isLoading && summary && summary.n_runs > 0 && (
          <section className="mb-4">
            <div className="grid grid-cols-3 gap-2">
              <MetricCell label="最近收益" value={fmtPct(summary.last?.total_return)} tone={(summary.last?.total_return ?? 0) >= 0 ? 'up' : 'down'} />
              <MetricCell label="最近 Sharpe" value={fmtNum(summary.last?.sharpe)} />
              <MetricCell label="最近回撤" value={fmtPct(summary.last?.max_drawdown)} tone="down" />
              <MetricCell label="样本交易" value={`${summary.n_trades_total} 笔`} />
              <MetricCell label="回测次数" value={`${summary.n_success}/${summary.n_runs}`} />
              <MetricCell label="样本充分" value={summary.sample_sufficient ? '是' : '不足'} />
            </div>
            {(summary.best_sharpe || summary.best_return) && (
              <p className="mt-2 text-[10px] text-muted">
                {summary.best_sharpe && `最佳 Sharpe ${fmtNum(summary.best_sharpe.sharpe)}`}
                {summary.best_sharpe && summary.best_return && ' · '}
                {summary.best_return && `最佳收益 ${fmtPct(summary.best_return.total_return)}`}
              </p>
            )}
          </section>
        )}

        {!isLoading && runs.length === 0 && (
          <p className="flex flex-col items-center gap-2 py-10 text-center text-xs leading-6 text-muted">
            <Archive className="h-5 w-5 text-muted/60" />
            该策略还没有回测记录。跑完一次策略回测后，关键指标会自动沉淀到这里。
          </p>
        )}

        {runs.length > 0 && (
          <section aria-label="回测历史轨迹">
            <h4 className="mb-2 text-[11px] font-medium text-secondary">历史回测 · {runs.length}</h4>
            <div className="space-y-2">
              {runs.map(run => {
                const m = run.metrics
                const scope = run.scope?.symbols ? `${run.scope.symbols.length} 只` : '全市场'
                return (
                  <div key={run.job_id} className="rounded-btn border border-border bg-base/40 px-3 py-2.5">
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-[11px] text-secondary">{fmtTime(run.finished_at ?? run.created_at)}</span>
                      <span className={cn('rounded border px-1.5 py-px text-[10px]',
                        run.status === 'success' ? 'border-emerald-600/25 text-emerald-600' : 'border-danger/25 text-danger')}>
                        {run.status === 'success' ? '成功' : '报错'}
                      </span>
                    </div>
                    <p className="mt-1 text-[10px] text-muted">
                      {run.window?.start ?? '—'} ~ {run.window?.end ?? '—'} · {scope}
                      {run.duration_ms != null && ` · ${(run.duration_ms / 1000).toFixed(1)}s`}
                    </p>
                    {run.status === 'success' ? (
                      <div className="mt-1.5 flex flex-wrap gap-x-3 gap-y-0.5 text-[10px] tabular-nums text-secondary">
                        <span>收益 {fmtPct(m.total_return)}</span>
                        <span>Sharpe {fmtNum(m.sharpe)}</span>
                        <span>回撤 {fmtPct(m.max_drawdown)}</span>
                        <span>胜率 {m.win_rate == null ? '—' : `${(m.win_rate * 100).toFixed(0)}%`}</span>
                        <span>样本 {m.n_trades ?? '—'} 笔</span>
                      </div>
                    ) : (
                      <p className="mt-1.5 break-words text-[10px] text-danger" title={run.error ?? ''}>{run.error ?? '回测失败'}</p>
                    )}
                  </div>
                )
              })}
            </div>
          </section>
        )}
      </div>
    </Modal>
  )
}

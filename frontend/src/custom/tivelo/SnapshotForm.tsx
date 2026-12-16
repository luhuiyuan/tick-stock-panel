import { useRef, useState, type FormEvent } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { Database, X } from 'lucide-react'
import { StockFinancialSearch } from '@/components/financials/StockFinancialSearch'
import { api } from '@/lib/api'
import type { EngineJobRecord, EngineJobRequest, EngineRepositoryDailyInput } from '@/lib/engineJobTypes'
import { cnToday, klineDateRange } from '@/lib/kline'
import { useDataStatus } from '@/lib/useSharedQueries'
import { Button, ErrorNotice, inputClass } from './ui'
import { newRequestKey } from './viewModel'

const EXCHANGES: Record<string, 'XSHG' | 'XSHE' | 'XBSE'> = {
  SH: 'XSHG',
  SZ: 'XSHE',
  BJ: 'XBSE',
}

function shiftDay(day: string, offset: number) {
  const value = new Date(day + 'T00:00:00Z')
  value.setUTCDate(value.getUTCDate() + offset)
  return value.toISOString().slice(0, 10)
}

const DATE_PRESETS = [
  { key: '3m', label: '近3个月', months: 3 },
  { key: '6m', label: '近6个月', months: 6 },
  { key: '1y', label: '近1年', months: 12 },
] as const

function lastDayOfMonth(day: string) {
  const [year, month] = day.split('-').map(Number)
  const last = new Date(Date.UTC(year, month, 0))
  return last.toISOString().slice(0, 10)
}

function monthStart(day: string, offset: number) {
  const [year, month] = day.split('-').map(Number)
  return new Date(Date.UTC(year, month - 1 + offset, 1)).toISOString().slice(0, 10)
}

/** 最近 12 个完整自然月（自动跳过尚未结束的当月）。 */
function fullYearRange(day: string) {
  const monthEnd = lastDayOfMonth(day)
  const end = day >= monthEnd ? monthEnd : lastDayOfMonth(monthStart(day, -1))
  return { start: monthStart(end, -11), end }
}

function captureRequest(key: string, symbols: string[], start: string, end: string, strategyResearch: boolean): EngineJobRequest {
  const bindings: EngineRepositoryDailyInput['symbols'] = symbols.map(symbol => ({
    symbol,
    instrument_id: 'cn-stock-' + symbol.toLowerCase(),
    venue_id: EXCHANGES[symbol.slice(-2)],
  }))
  const scope = {
    market_id: 'cn.equity',
    asset_class: 'equity',
    instrument_ids: bindings.map(item => item.instrument_id),
    start: start + 'T00:00:00+08:00',
    end: shiftDay(end, 1) + 'T00:00:00+08:00',
  } as const
  return {
    idempotency_key: key,
    nodes: [{
      node_id: 'prices',
      capture: {
        ...(strategyResearch ? { strategy_research: true as const } : {}),
        datasets: [
          {
            kind: 'tsp_repository_daily',
            layout: 'daily_raw_v1',
            expected_provider: 'local_archive',
            symbols: bindings,
            request: { ...scope, dataset_id: 'daily-raw', record_type: 'bar', timeframe: '1d', price_basis: 'raw' },
          },
          {
            kind: 'tsp_repository_factors',
            layout: 'event_factors_v1',
            representation: 'cumulative_forward',
            baseline_date: start,
            expected_provider: 'local_archive',
            symbols: bindings,
            request: { ...scope, dataset_id: 'factors', record_type: 'adjustment_factor' },
          },
        ],
      },
    }],
  }
}

export function SnapshotForm({ onCreated, onClose }: {
  onCreated: (job: EngineJobRecord) => void
  onClose: () => void
}) {
  const [selected, setSelected] = useState<Record<string, string>>({})
  const [universeMode, setUniverseMode] = useState(true)
  const [dates, setDates] = useState<{ start?: string; end?: string }>({})
  const [strategyResearch, setStrategyResearch] = useState(true)
  const [selectionError, setSelectionError] = useState('')
  const request = useRef<{ scope: string; key: string } | null>(null)
  const daily = useDataStatus().data?.daily
  const universe = useQuery({
    queryKey: ['engine-universe'],
    queryFn: () => api.engineUniverse(),
    enabled: universeMode,
    staleTime: 10 * 60 * 1000,
  })
  const yesterday = shiftDay(cnToday(), -1)
  const maxEnd = daily?.latest_date && daily.latest_date < yesterday ? daily.latest_date : yesterday
  const defaultStart = klineDateRange(6, maxEnd).start
  const earliest = daily?.earliest_date
  const start = dates.start ?? (earliest && earliest > defaultStart ? earliest : defaultStart)
  const end = dates.end ?? maxEnd
  const presets = [
    ...DATE_PRESETS.map(preset => ({ key: preset.key, label: preset.label, range: klineDateRange(preset.months, maxEnd) })),
    { key: 'full-year', label: '完整近一年', range: fullYearRange(maxEnd) },
  ].map(preset => ({
    ...preset,
    range: {
      start: earliest && earliest > preset.range.start ? earliest : preset.range.start,
      end: preset.range.end,
    },
  }))
  const submit = useMutation({
    mutationFn: async (body: EngineJobRequest) => {
      const preview = await api.previewEngineJob(body)
      return api.submitEngineJob(preview.plan.request, preview.plan_id)
    },
  })

  function generate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (submit.isPending) return
    const symbols = universeMode
      ? (universe.data?.items ?? []).map(item => item.symbol)
      : Object.keys(selected).sort()
    if (!symbols.length) {
      setSelectionError(universeMode
        ? (universe.isError ? '无法读取本地股票列表，请重试或改为手动选择。' : '正在读取本地股票列表，请稍候。')
        : '请搜索并添加至少一只股票。')
      return
    }
    if (strategyResearch && end >= shiftDay(start, 366)) {
      setSelectionError('策略研究的评价区间最多 366 个自然日（含首尾）。')
      return
    }
    setSelectionError('')
    const scope = JSON.stringify({ symbols, start, end, strategyResearch })
    if (request.current?.scope !== scope) request.current = { scope, key: newRequestKey() }
    submit.mutate(captureRequest(request.current.key, symbols, start, end, strategyResearch), { onSuccess: onCreated })
  }

  return (
    <form onSubmit={generate} className="w-full max-w-3xl p-3 sm:px-4">
      <header className="mb-3 border-b border-border pb-2.5">
        <h2 className="text-[16px] font-semibold text-foreground">生成日K快照</h2>
        <p className="mt-0.5 text-sm leading-5 text-secondary">把本地日K和复权因子保存为固定版本：默认全市场，只需选择起止日期。</p>
      </header>
      <fieldset disabled={submit.isPending} className="min-w-0 space-y-3">
        <div>
          <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2">
            <span className="text-sm font-medium">回测标的</span>
            <label className="flex items-center gap-1.5 text-sm text-secondary">
              <input type="checkbox" checked={universeMode} onChange={event => {
                setUniverseMode(event.target.checked)
                setSelectionError('')
                submit.reset()
              }} />
              全市场（不用逐个添加）
            </label>
          </div>
          {universeMode ? (
            <p className="rounded-btn border border-border px-2.5 py-2 text-sm text-secondary">
              {universe.isError
                ? '读取本地股票列表失败，取消勾选后可手动选择。'
                : universe.data
                  ? `将纳入本地全部 A 股 ${universe.data.count.toLocaleString('zh-CN')} 只。`
                  : '正在读取本地股票列表…'}
            </p>
          ) : (
            <StockFinancialSearch inputId="snapshot-symbol" assetTypes="stock" className="max-w-none [&_input]:h-8 [&_input]:rounded-btn [@media(pointer:coarse)]:[&_input]:h-9" onSelect={(symbol, name) => {
              if (!/^[0-9]{6}\.(SH|SZ|BJ)$/.test(symbol)) return
              setSelected(current => ({ ...current, [symbol]: name }))
              setSelectionError('')
              submit.reset()
            }} />
          )}
          {selectionError && <p role="alert" className="mt-2 text-sm text-danger">{selectionError}</p>}
          {!universeMode && Object.keys(selected).length > 0 && (
            <ul aria-label="已选标的" className="mt-1.5 flex flex-wrap gap-1.5">
              {Object.entries(selected).map(([symbol, name]) => (
                <li key={symbol}>
                  <Button compact
                    aria-label={`移除 ${name || symbol}`}
                    onClick={() => {
                      setSelected(({ [symbol]: _, ...remaining }) => remaining)
                      submit.reset()
                    }}
                  >
                    {name && <span>{name}</span>}
                    <span className="font-mono text-secondary">{symbol}</span>
                    <X aria-hidden="true" className="ml-1 size-3.5 text-secondary" />
                  </Button>
                </li>
              ))}
            </ul>
          )}
        </div>

        <div>
          <div className="mb-1.5 flex flex-wrap items-center gap-1.5">
            <span className="mr-0.5 text-sm font-medium">快速选择</span>
            {presets.map(preset => {
              const active = start === preset.range.start && end === preset.range.end
              return (
                <Button
                  key={preset.key}
                  compact
                  variant={active ? 'secondary' : 'quiet'}
                  aria-pressed={active}
                  title={`${preset.range.start} 至 ${preset.range.end}`}
                  className={active ? 'border-accent/50 text-foreground' : undefined}
                  onClick={() => {
                    setDates({ start: preset.range.start, end: preset.range.end })
                    setSelectionError('')
                    submit.reset()
                  }}
                >
                  {preset.label}
                </Button>
              )
            })}
          </div>
          <div className="grid gap-2.5 min-[360px]:grid-cols-2">
            <label className="block text-sm font-medium">
              <span className="mb-1.5 block">开始日期</span>
              <input type="date" required value={start} min={daily?.earliest_date ?? undefined} max={end || maxEnd}
                className={inputClass} onChange={event => { setDates(value => ({ ...value, start: event.target.value })); submit.reset() }} />
            </label>
            <label className="block text-sm font-medium">
              <span className="mb-1.5 block">结束日期</span>
              <input type="date" required value={end} min={start || daily?.earliest_date || undefined} max={maxEnd}
                className={inputClass} onChange={event => { setDates(value => ({ ...value, end: event.target.value })); submit.reset() }} />
            </label>
          </div>
          <p className="mt-1.5 text-xs leading-5 text-secondary">开始和结束日期均计入所选区间；「完整近一年」取最近 12 个完整自然月（不含尚未结束的当月）。</p>
        </div>
        <label className="flex items-start gap-2 text-sm">
          <input type="checkbox" checked={strategyResearch} onChange={event => {
            setStrategyResearch(event.target.checked)
            setSelectionError('')
            submit.reset()
          }} />
          <span>用于策略研究（推荐）：额外冻结每只股票最多 1000 根有效日线及对应复权因子；上述日期为评价区间，最多 366 个自然日。</span>
        </label>
        {!strategyResearch && (
          <p className="text-xs leading-5 text-secondary">
            未勾选时快照不含预热区，只能用于因子研究；依赖均线、周线等预热的策略研究会在预检阶段被拒绝。
          </p>
        )}
      </fieldset>

      {submit.error && <div className="mt-3"><ErrorNotice error={submit.error} /></div>}

      <div className="mt-3 flex flex-wrap items-center justify-between gap-2 border-t border-border pt-2.5">
        <p className="text-xs text-secondary" role="status">
          {submit.isPending
            ? '正在检查本地数据并提交任务…'
            : universeMode
              ? `全市场 ${universe.data ? universe.data.count.toLocaleString('zh-CN') : '—'} 只`
              : `已选 ${Object.keys(selected).length} 只股票`}
        </p>
        <div className="ml-auto flex gap-2">
          <Button variant="quiet" disabled={submit.isPending} onClick={onClose}>取消</Button>
          <Button variant="primary" type="submit" disabled={submit.isPending} aria-busy={submit.isPending}>
            <Database aria-hidden="true" className="size-3.5" />
            {submit.isPending ? '正在提交…' : '生成快照'}
          </Button>
        </div>
      </div>
    </form>
  )
}

// @vitest-environment jsdom
// 回归: 全量候选报告 (candidate_execution) 的 trades 为展示用抽样时,
// 明细页签显示「样本 / 全量」并提示抽样口径, 不再渲染语义不成立的「每日交易」页签,
// 导出 CSV 的完成交易数使用全量 stats.n_trades 并写明抽样说明。
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { StrategyBacktest } from './StrategyBacktest'
import type { DataStatus, StrategyBacktestResult } from '@/lib/api'
import { useBacktestTask } from '@/lib/backtestTask'

vi.mock('@/lib/api', () => ({
  api: {
    dataStatus: vi.fn(),
    enginePriceViews: vi.fn(),
    dataIntegrity: vi.fn(async () => ({ report: null, blocking_assets: [], data_revisions: {} })),
    screenerStrategies: vi.fn(async () => ({ presets: [] })),
    strategyGet: vi.fn(async () => ({})),
    watchlistList: vi.fn(async () => ({ items: [] })),
    watchlistGroups: vi.fn(async () => ({ groups: [] })),
    positionPolicyList: vi.fn(async () => ({ policies: [] })),
    etfSyncStatus: vi.fn(async () => ({ config: { allow_network: true, actions_source: 'route' }, direct_sources: [] })),
    factorColumns: vi.fn(async () => ({ columns: [] })),
    factorLibrary: vi.fn(async () => ({ factors: [] })),
    instrumentSearch: vi.fn(async () => ({ results: [] })),
    customSignalsList: vi.fn(async () => ({ signals: [] })),
    customSignalsOptions: vi.fn(async () => ({ fields: [], operators: [] })),
    extDataList: vi.fn(async () => ({ items: [] })),
    capabilities: vi.fn(async () => ({ capabilities: {} })),
    settings: vi.fn(async () => ({ onboarding_completed: true, mode: 'api_key', has_tickflow_key: true })),
    preferences: vi.fn(async () => ({})),
    dataSources: vi.fn(async () => []),
    regimeRecompute: vi.fn(async () => ({ ok: true, computed: 0 })),
    strategySaveConfig: vi.fn(async () => ({ ok: true })),
    researchCandidateCreate: vi.fn(async () => ({})),
  },
  REGIME_STATE_LABELS: { strong: '强势' } as Record<string, string>,
  REGIME_STATE_COLORS: {} as Record<string, string>,
}))
vi.mock('@/lib/backtestTask', () => ({
  startBacktest: vi.fn(),
  stopBacktest: vi.fn(async () => {}),
  tryReconnect: vi.fn(() => false),
  clearBacktest: vi.fn(),
  useBacktestTask: vi.fn(),
}))

let host: HTMLDivElement
let root: Root
let client: QueryClient

const originalCreateUrl = Object.getOwnPropertyDescriptor(URL, 'createObjectURL')
const originalRevokeUrl = Object.getOwnPropertyDescriptor(URL, 'revokeObjectURL')

beforeEach(async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  sessionStorage.clear()
  localStorage.clear()
  const { api } = await import('@/lib/api')
  vi.mocked(api.dataStatus).mockResolvedValue({
    indicators_ready: true, stats_pending: false,
    daily: null, enriched: null, etf_enriched: null,
  } as unknown as DataStatus)
  vi.mocked(api.enginePriceViews).mockResolvedValue([])
  vi.mocked(api.screenerStrategies).mockResolvedValue({ presets: [], load_errors: [], legacy_migration: undefined })
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
})

afterEach(async () => {
  await act(async () => root.unmount())
  client.clear()
  host.remove()
  vi.restoreAllMocks()
  for (const [key, descriptor] of [['createObjectURL', originalCreateUrl], ['revokeObjectURL', originalRevokeUrl]] as const) {
    if (descriptor) Object.defineProperty(URL, key, descriptor)
    else Reflect.deleteProperty(URL, key)
  }
})

const sampledResult = {
  run_id: 'sample0001',
  config: { start: '2025-09-01', end: '2026-12-07', mode: 'full' },
  stats: {
    mode: 'full', full_kind: 'candidate_execution',
    n_trades: 453320, n_candidates: 454001, win_rate: 0.42,
  },
  equity_curve: [],
  drawdown_curve: [],
  trades: [{
    symbol: '000001.SZ', name: '平安银行', entry_date: '2025-10-20', exit_date: '2025-12-01',
    entry_price: 10.8, exit_price: 10.98, pnl_pct: 0.0152, duration: 30,
    exit_reason: 'max_hold', shares: 100, lots: 1, position_pct: 0, entry_value: 1080,
    exit_value: 1098, pnl_amount: 18,
  }],
  trades_sampling: {
    method: 'exit_reason_x_return_bin', population: 453320, kept: 5600,
    stratum_rule: 'exit_reason x return_bin', per_stratum: 25, return_bins: 20,
    extreme_each: 20, per_symbol_min: 1,
  },
  per_symbol_stats: [],
  strategy_info: { id: 'p188', name: 'P188 DMI多空能量带趋势', description: '', entry_signals: [], exit_signals: [] },
  elapsed_ms: 1000,
  error: null,
} as unknown as StrategyBacktestResult

async function renderWithResult(result: StrategyBacktestResult) {
  vi.mocked(useBacktestTask).mockReturnValue({
    id: 1, isPending: false, progress: null, error: null, reconnecting: false, result,
  })
  await act(async () => root.render(
    <MemoryRouter><QueryClientProvider client={client}><StrategyBacktest /></QueryClientProvider></MemoryRouter>,
  ))
  await act(async () => { await new Promise(r => setTimeout(r, 80)) })
}

it('全量候选报告展示抽样说明并隐藏每日交易页签', async () => {
  await renderWithResult(sampledResult)

  const text = host.textContent ?? ''
  expect(text).toContain('交易明细 (样本 5600 / 全量 453320)')
  expect(text).toContain('交易明细为展示用抽样')
  expect(text).toContain('统计指标均基于全量计算')
  expect(text).not.toContain('每日交易 (')
  expect(text).toContain('000001.SZ')
})

it('导出 CSV 使用全量交易数并注明抽样口径', async () => {
  let captured: Blob | null = null
  Object.defineProperty(URL, 'createObjectURL', {
    value: (blob: Blob) => { captured = blob; return 'blob:test' },
    configurable: true,
  })
  Object.defineProperty(URL, 'revokeObjectURL', { value: vi.fn(), configurable: true })
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})

  await renderWithResult(sampledResult)
  const exportButton = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('导出 CSV'))!
  await act(async () => exportButton.click())

  expect(captured).toBeInstanceOf(Blob)
  const csv = await new Promise<string>((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result))
    reader.onerror = () => reject(reader.error)
    reader.readAsText(captured!)
  })
  expect(csv).toContain('完成交易数,453320')
  expect(csv).toContain('交易明细抽样')
  expect(csv).toContain('抽样 5600 / 全量 453320')
})

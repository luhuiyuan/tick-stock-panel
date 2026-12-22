export type StrategyTimeframe = '1d' | '1m' | '1w' | '1M'

const ORDER: StrategyTimeframe[] = ['1m', '1w', '1M', '1d']

export const TIMEFRAME_LABELS: Record<StrategyTimeframe, string> = {
  '1d': '日线',
  '1m': '分钟',
  '1w': '周线',
  '1M': '月线',
}

export function strategyTimeframe(item?: { timeframes?: string[] | null; execution_backend?: string | null } | null): StrategyTimeframe {
  if (item?.execution_backend === 'minute_filter') return '1m'
  const available = item?.timeframes ?? ['1d']
  for (const tf of ORDER) {
    if (available.includes(tf)) return tf
  }
  return '1d'
}

export function timeframeLabel(tf?: string | null): string {
  if (tf && tf in TIMEFRAME_LABELS) return TIMEFRAME_LABELS[tf as StrategyTimeframe]
  return tf ?? '日线'
}

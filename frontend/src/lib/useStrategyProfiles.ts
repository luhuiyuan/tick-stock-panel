import { useCallback, useMemo } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { api, type StrategyProfileDetail, type StrategyProfileItem } from '@/lib/api'
import { QK } from '@/lib/queryKeys'

/**
 * 策略表现档案 — 只读聚合视图。
 * 指标由回测/job 回写进入档案, 这里只负责拉取列表/详情与失效刷新。
 */
export function useStrategyProfiles() {
  const qc = useQueryClient()
  const query = useQuery({
    queryKey: QK.strategyProfiles,
    queryFn: ({ signal }) => api.strategyProfiles(signal),
    staleTime: 30_000,
    retry: 1,
  })

  const items = useMemo(() => query.data?.items ?? [], [query.data])
  const byId = useMemo(() => new Map(items.map(item => [item.strategy_id, item])), [items])

  const invalidate = useCallback(() => {
    void qc.invalidateQueries({ queryKey: QK.strategyProfiles })
  }, [qc])

  const rebuild = useCallback(async () => {
    await api.strategyProfileRebuild()
    invalidate()
  }, [invalidate])

  return {
    items,
    byId,
    isLoading: query.isLoading,
    isError: query.isError,
    invalidate,
    rebuild,
  }
}

export function useStrategyProfile(strategyId: string | null | undefined) {
  const query = useQuery({
    queryKey: QK.strategyProfile(strategyId ?? ''),
    queryFn: ({ signal }) => api.strategyProfile(strategyId!, signal),
    enabled: Boolean(strategyId),
    staleTime: 30_000,
    retry: 1,
  })
  return { profile: query.data ?? null, isLoading: query.isLoading, isError: query.isError }
}

export type StrategyProfiles = ReturnType<typeof useStrategyProfiles>
export type { StrategyProfileDetail, StrategyProfileItem }

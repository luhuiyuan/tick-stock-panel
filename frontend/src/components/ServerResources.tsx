/**
 * 服务器资源使用情况 (CPU / 内存 / 磁盘) — 侧边栏紧凑指标 + 设置「关于」详情卡片。
 */
import { useEffect, useRef } from 'react'
import { NavLink } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Cpu, HardDrive, MemoryStick, Gauge, RefreshCw } from 'lucide-react'
import { api, type SystemResources } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { cn } from '@/lib/cn'
import { TrendSparkline } from './TrendSparkline'

const REFRESH_MS = 5000

function clampPct(value?: number | null): number {
  if (value == null || Number.isNaN(value)) return 0
  return Math.max(0, Math.min(100, value))
}

function pctText(value?: number | null): string {
  return value == null ? '—' : `${value.toFixed(value >= 10 ? 0 : 1)}%`
}

function levelText(value?: number | null): string {
  if (value == null) return 'text-muted'
  if (value >= 85) return 'text-danger'
  if (value >= 70) return 'text-warning'
  return 'text-foreground'
}

function levelBar(value?: number | null): string {
  if (value == null) return 'bg-muted'
  if (value >= 85) return 'bg-danger'
  if (value >= 70) return 'bg-warning'
  return 'bg-accent'
}

export function formatBytes(value?: number | null): string {
  if (value == null || Number.isNaN(value)) return '—'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let size = Math.max(0, value)
  let unit = 0
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024
    unit += 1
  }
  return `${unit === 0 ? Math.round(size) : size.toFixed(size >= 100 ? 0 : 1)} ${units[unit]}`
}

export function formatUptime(seconds?: number | null): string {
  if (seconds == null || seconds < 0) return '—'
  const d = Math.floor(seconds / 86400)
  const h = Math.floor((seconds % 86400) / 3600)
  const m = Math.floor((seconds % 3600) / 60)
  if (d > 0) return `${d}天 ${h}小时`
  if (h > 0) return `${h}小时 ${m}分`
  return `${m}分 ${Math.floor(seconds % 60)}秒`
}

export function useServerResources(enabled = true) {
  return useQuery<SystemResources>({
    queryKey: QK.systemResources,
    queryFn: api.systemResources,
    enabled,
    refetchInterval: REFRESH_MS,
    refetchIntervalInBackground: false,
    staleTime: REFRESH_MS - 1000,
    retry: 1,
  })
}

interface Metric {
  key: string
  label: string
  pct: number | null
}

function metricsOf(data?: SystemResources): Metric[] {
  return [
    { key: 'cpu', label: 'CPU', pct: data ? data.cpu.percent : null },
    { key: 'mem', label: '内存', pct: data ? data.memory.percent : null },
    { key: 'disk', label: '磁盘', pct: data ? data.disk.percent : null },
  ]
}

/** 侧边栏紧凑指标: 非折叠态三列迷你进度条, 折叠态竖排三条。 */
export function ServerResourceStatus({ rail = false }: { rail?: boolean }) {
  const { data } = useServerResources()
  const metrics = metricsOf(data)
  const tooltip = data
    ? `CPU ${pctText(data.cpu.percent)} · 内存 ${pctText(data.memory.percent)} (${formatBytes(data.memory.anon_bytes)} / ${formatBytes(data.memory.total_bytes)}，含可回收缓存 ${pctText(data.memory.cgroup_percent)}) · 磁盘 ${pctText(data.disk.percent)}`
    : '服务器资源使用情况'

  if (rail) {
    return (
      <NavLink
        to="/settings?tab=about&highlight=server-resources"
        title={`服务器资源\n${tooltip}`}
        aria-label="服务器资源使用情况"
        className="tsp-sidebar-resources tsp-sidebar-resources-rail"
      >
        {metrics.map(m => (
          <span key={m.key} className="tsp-sidebar-resource-rail-track" aria-hidden="true">
            <span
              className={cn('tsp-sidebar-resource-rail-fill', levelBar(m.pct))}
              style={{ width: `${clampPct(m.pct)}%` }}
            />
          </span>
        ))}
      </NavLink>
    )
  }

  return (
    <NavLink
      to="/settings?tab=about&highlight=server-resources"
      title={tooltip}
      aria-label="服务器资源使用情况，点击查看详情"
      className="tsp-sidebar-resources"
    >
      <div className="flex items-center justify-between">
        <span className="tsp-sidebar-note text-[10px]">服务器资源</span>
        <span className="tsp-sidebar-note text-[10px]">详情</span>
      </div>
      <div className="mt-1.5 grid grid-cols-3 gap-2">
        {metrics.map(m => (
          <div key={m.key} className="min-w-0">
            <div className="flex items-baseline justify-between gap-1">
              <span className="tsp-sidebar-note truncate text-[10px]">{m.label}</span>
              <span className={cn('font-mono text-[10px] tabular-nums', levelText(m.pct))}>
                {pctText(m.pct)}
              </span>
            </div>
            <div className="mt-1 h-1 overflow-hidden rounded-full bg-elevated" aria-hidden="true">
              <div
                className={cn('h-full rounded-full transition-[width] duration-500', levelBar(m.pct))}
                style={{ width: `${clampPct(m.pct)}%` }}
              />
            </div>
          </div>
        ))}
      </div>
    </NavLink>
  )
}

interface TileProps {
  icon: typeof Cpu
  label: string
  pct: number | null
  subtitle: string
  chart?: React.ReactNode
  className?: string
  wide?: boolean
  children: React.ReactNode
}

function ResourceTile({ icon: Icon, label, pct, subtitle, chart, className, wide = false, children }: TileProps) {
  return (
    <div className={cn('rounded-btn border border-border bg-base/40 p-4', className)}>
      <div className="flex items-center gap-2">
        <Icon className="h-4 w-4 text-accent" aria-hidden="true" />
        <span className="text-xs font-medium text-foreground">{label}</span>
        <span className={cn('ml-auto font-mono text-xl font-semibold tabular-nums', levelText(pct))}>
          {pctText(pct)}
        </span>
      </div>
      {chart ?? (
        <div className="mt-3 h-1.5 overflow-hidden rounded-full bg-elevated" aria-hidden="true">
          <div
            className={cn('h-full rounded-full transition-[width] duration-500', levelBar(pct))}
            style={{ width: `${clampPct(pct)}%` }}
          />
        </div>
      )}
      <div className="mt-2 text-[10px] text-muted">{subtitle}</div>
      <dl className={cn('mt-3 text-[11px]', wide ? 'grid gap-x-8 gap-y-1.5 sm:grid-cols-2' : 'space-y-1.5')}>
        {children}
      </dl>
    </div>
  )
}

function seriesStats(values?: number[] | null): { peak: number; avg: number } | null {
  if (!values?.length) return null
  let peak = Number.NEGATIVE_INFINITY
  let sum = 0
  let count = 0
  for (const value of values) {
    if (!Number.isFinite(value)) continue
    peak = Math.max(peak, value)
    sum += value
    count += 1
  }
  return count ? { peak, avg: sum / count } : null
}

function Row({ label, value, danger = false }: { label: string; value: React.ReactNode; danger?: boolean }) {
  return (
    <div className="flex items-baseline justify-between gap-3">
      <dt className="shrink-0 text-muted">{label}</dt>
      <dd className={cn('min-w-0 truncate text-right font-mono tabular-nums text-secondary', danger && 'text-danger')}>
        {value}
      </dd>
    </div>
  )
}

/** 设置「关于」页的运行状态卡片。 */
export function ServerResourceCard({ highlight = false }: { highlight?: boolean }) {
  const { data, refetch, isFetching } = useServerResources()
  const ref = useRef<HTMLElement>(null)

  useEffect(() => {
    if (highlight) ref.current?.scrollIntoView({ block: 'center', behavior: 'smooth' })
  }, [highlight])

  const cpu = data?.cpu
  const mem = data?.memory
  const disk = data?.disk
  const history = data?.history
  const cpuStats = seriesStats(history?.cpu)
  const memStats = seriesStats(history?.mem)

  return (
    <section
      ref={ref}
      id="server-resources"
      className={cn(
        'rounded-card border border-border bg-surface p-5 transition-colors',
        highlight && 'border-accent/50',
      )}
    >
      <div className="mb-4 flex items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <Gauge className="h-4 w-4 text-accent" aria-hidden="true" />
          <h3 className="text-sm font-medium text-foreground">运行状态</h3>
          <span className="text-[11px] text-muted">服务器 CPU / 内存 / 磁盘实时使用情况</span>
        </div>
        <button
          type="button"
          onClick={() => void refetch()}
          disabled={isFetching}
          title="立即刷新"
          aria-label="立即刷新服务器资源"
          className="inline-flex h-7 w-7 items-center justify-center rounded-btn text-muted transition-colors hover:bg-elevated hover:text-foreground disabled:opacity-50"
        >
          <RefreshCw className={cn('h-3.5 w-3.5', isFetching && 'animate-spin')} aria-hidden="true" />
        </button>
      </div>

      {!data ? (
        <div className="py-6 text-center text-xs text-muted">正在读取服务器资源信息…</div>
      ) : (
        <>
          <div className="grid gap-3 md:grid-cols-2">
            <ResourceTile
              icon={Cpu}
              label="CPU"
              pct={cpu?.percent ?? null}
              subtitle={cpu?.quota_cores ? `容器配额 ${cpu.quota_cores} 核 · 虚线为 70% / 85% 警戒线` : '未设置容器 CPU 配额'}
              chart={
                <TrendSparkline
                  timestamps={history?.t ?? []}
                  layers={[
                    {
                      key: 'cpu',
                      label: 'CPU 使用率',
                      color: 'hsl(var(--accent))',
                      values: history?.cpu ?? [],
                    },
                  ]}
                  windowSeconds={history?.window_seconds ?? 1800}
                  now={data?.collected_at ?? 0}
                  height={92}
                  thresholds={[70, 85]}
                  showLegend
                  ariaLabel="近 30 分钟 CPU 使用率"
                />
              }
            >
              <Row label="逻辑核数" value={`${cpu?.count ?? '—'} 核`} />
              <Row label="本进程占用" value={pctText(cpu?.process_percent)} />
              <Row
                label="近30分钟 峰值 / 均值"
                value={cpuStats ? `${pctText(cpuStats.peak)} / ${pctText(cpuStats.avg)}` : '—'}
              />
            </ResourceTile>

            <ResourceTile
              icon={MemoryStick}
              label="内存"
              pct={mem?.percent ?? null}
              subtitle={`含可回收缓存 ${pctText(mem?.cgroup_percent)} · 虚线为 70% / 85% 警戒线`}
              chart={
                <TrendSparkline
                  timestamps={history?.t ?? []}
                  layers={[
                    {
                      key: 'mem',
                      label: '实际占用',
                      color: 'hsl(var(--accent))',
                      values: history?.mem ?? [],
                    },
                    {
                      key: 'cache',
                      label: '可回收缓存',
                      color: 'hsl(var(--fg-muted))',
                      values: history?.cache ?? [],
                      stroke: false,
                    },
                  ]}
                  windowSeconds={history?.window_seconds ?? 1800}
                  now={data?.collected_at ?? 0}
                  height={92}
                  thresholds={[70, 85]}
                  showLegend
                  ariaLabel="近 30 分钟内存使用率（实际占用与可回收缓存）"
                />
              }
            >
              <Row
                label="实际占用 / 上限"
                value={`${formatBytes(mem?.anon_bytes)} / ${formatBytes(mem?.total_bytes)}`}
              />
              <Row
                label="含缓存占用"
                value={`${formatBytes(mem?.cgroup_current_bytes ?? mem?.used_bytes)}（${pctText(mem?.cgroup_percent)}）`}
              />
              <Row label="本进程 RSS" value={formatBytes(mem?.process_rss_bytes)} />
              <Row label="系统可用" value={formatBytes(mem?.system_available_bytes)} />
              <Row
                label="近30分钟 峰值 / 均值"
                value={memStats ? `${pctText(memStats.peak)} / ${pctText(memStats.avg)}` : '—'}
              />
              {mem?.cgroup_oom_kill != null && (
                <Row label="容器 OOM 次数" value={String(mem.cgroup_oom_kill)} danger={mem.cgroup_oom_kill > 0} />
              )}
            </ResourceTile>

            <ResourceTile
              icon={HardDrive}
              label="磁盘"
              pct={disk?.percent ?? null}
              subtitle={disk?.path ?? '数据目录所在分区'}
              wide
              className="md:col-span-2"
            >
              <Row
                label="已用 / 总量"
                value={`${formatBytes(disk?.used_bytes)} / ${formatBytes(disk?.total_bytes)}`}
              />
              <Row label="可用空间" value={formatBytes(disk?.free_bytes)} />
            </ResourceTile>
          </div>

          <div className="mt-3 flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-muted">
            <span>进程运行 {formatUptime(data.uptime_seconds)}</span>
            <span>PID {data.pid}</span>
            <span>
              采样于 {new Date(data.collected_at * 1000).toLocaleTimeString('zh-CN', { hour12: false })} · 每 {REFRESH_MS / 1000} 秒自动刷新 · 曲线为近 {(history?.window_seconds ?? 1800) / 60} 分钟
            </span>
          </div>
        </>
      )}
    </section>
  )
}

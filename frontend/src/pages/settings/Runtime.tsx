import { useCallback, useEffect, useState } from 'react'
import { toast } from '@/components/Toast'
import { workerApi, type RuntimeMode, type WorkerNode } from '@/lib/worker'
import { cn } from '@/lib/cn'

function fmtTime(value?: string | null): string {
  if (!value) return '—'
  const d = new Date(value)
  return Number.isNaN(d.getTime()) ? value : d.toLocaleString()
}

const ACTIVITY_LABEL: Record<string, string> = {
  idle: '空闲',
  syncing_data: '同步数据',
  syncing_definitions: '同步策略定义',
  running_job: '执行回测',
  waiting_config: '等待配置',
  error: '异常',
}

function activityLabel(activity?: string | null): string {
  if (!activity) return '—'
  return ACTIVITY_LABEL[activity] ?? activity
}

function fmtProgress(progress?: Record<string, any> | null): string {
  if (!progress) return ''
  const parts: string[] = []
  if (typeof progress.current === 'number' && typeof progress.total === 'number' && progress.total > 0) {
    parts.push(`${progress.current}/${progress.total}`)
  }
  if (typeof progress.percent === 'number') parts.push(`${progress.percent}%`)
  return parts.join(' ')
}

export function SettingsRuntimePanel() {
  const [loading, setLoading] = useState(true)
  const [refreshing, setRefreshing] = useState(false)
  const [saving, setSaving] = useState(false)
  const [mode, setMode] = useState<RuntimeMode>('cloud')
  const [cloudUrl, setCloudUrl] = useState('')
  const [sharecode, setSharecode] = useState('')
  const [allowLocal, setAllowLocal] = useState(true)
  const [nodes, setNodes] = useState<WorkerNode[]>([])
  const [worker, setWorker] = useState<Record<string, any>>({})
  const [currentRevision, setCurrentRevision] = useState('')
  const [busy, setBusy] = useState<string | null>(null)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const runtime = await workerApi.runtime()
      setMode(runtime.mode)
      setCloudUrl(runtime.cloud_url || '')
      setSharecode(runtime.sharecode || '')
      setAllowLocal(runtime.allow_local_strategy_backtest)
      setWorker(runtime.worker || {})
      if (runtime.mode === 'cloud') {
        const data = await workerApi.nodes()
        setNodes(data.nodes)
        setCurrentRevision(data.current_manifest_revision)
      }
    } catch (err) {
      toast(String(err), 'error')
    } finally {
      setLoading(false)
    }
  }, [])

  const refreshNodes = useCallback(async () => {
    setRefreshing(true)
    try {
      const data = await workerApi.nodes()
      setNodes(data.nodes)
      setCurrentRevision(data.current_manifest_revision)
    } catch (err) {
      toast(String(err), 'error')
    } finally {
      setRefreshing(false)
    }
  }, [])

  useEffect(() => { void load() }, [load])

  useEffect(() => {
    if (mode !== 'worker') return
    const timer = window.setInterval(() => {
      workerApi.runtime().then((r) => setWorker(r.worker || {})).catch(() => {})
    }, 5000)
    return () => window.clearInterval(timer)
  }, [mode])

  const saveMode = async () => {
    setSaving(true)
    try {
      const result = await workerApi.saveRuntime(mode, cloudUrl, sharecode)
      toast(result.restart_required ? '已保存，请重启 TSP 后生效' : '已保存')
      await load()
    } catch (err) {
      toast(String(err), 'error')
    } finally {
      setSaving(false)
    }
  }

  const setLocal = async (value: boolean) => {
    setAllowLocal(value)
    try {
      await workerApi.setLocalBacktest(value)
      toast(value ? '已允许本机执行策略回测' : '已关闭本机策略回测，新任务将进入远程队列')
    } catch (err) {
      setAllowLocal(!value)
      toast(String(err), 'error')
    }
  }

  const nodeAction = async (node: WorkerNode, action: 'approve' | 'enable' | 'disable' | 'remove') => {
    setBusy(`${node.id}:${action}`)
    try {
      if (action === 'approve') await workerApi.approve(node.id)
      else if (action === 'enable') await workerApi.enable(node.id)
      else if (action === 'disable') await workerApi.disable(node.id)
      else await workerApi.remove(node.id)
      await refreshNodes()
    } catch (err) {
      toast(String(err), 'error')
    } finally {
      setBusy(null)
    }
  }

  if (loading) return <div className="py-12 text-center text-xs text-muted">加载中…</div>

  const statusLabel = (status: string) => status === 'enabled' ? '已通过' : status === 'pending' ? '等待通过' : '已停用'

  return (
    <div className="space-y-5">
      <section className="rounded-card border border-border bg-surface p-4">
        <h2 className="text-sm font-semibold text-foreground">运行模式</h2>
        <p className="mt-1 text-xs text-muted">保存后需重启 TSP 生效。worker 模式只运行远程回测与只读页面，不启动本地行情和自动任务。</p>
        <div className="mt-4 flex flex-wrap gap-3">
          {(['cloud', 'worker'] as RuntimeMode[]).map((value) => (
            <label key={value} className={cn('flex cursor-pointer items-center gap-2 rounded-btn border px-3 py-2 text-sm', mode === value ? 'border-accent bg-accent/10 text-accent' : 'border-border text-secondary')}>
              <input type="radio" name="runtime-mode" checked={mode === value} onChange={() => setMode(value)} />
              {value === 'cloud' ? '云端模式' : 'worker 模式'}
            </label>
          ))}
        </div>
        <div className="mt-4 flex flex-wrap items-end gap-3">
          {mode === 'worker' && (
            <>
              <label className="min-w-[260px] flex-1 text-xs text-secondary">
                云端地址
                <input
                  className="mt-1 w-full rounded-input border border-border bg-base px-3 py-2 text-sm text-foreground"
                  value={cloudUrl}
                  onChange={(e) => setCloudUrl(e.target.value)}
                  placeholder="例如 https://tsp.example.com，或直接粘贴分享链接"
                />
              </label>
              <label className="min-w-[220px] flex-1 text-xs text-secondary">
                分享码（可选）
                <input
                  className="mt-1 w-full rounded-input border border-border bg-base px-3 py-2 text-sm text-foreground"
                  value={sharecode}
                  onChange={(e) => setSharecode(e.target.value)}
                  placeholder="WorkBuddy 分享链接里的 sharecode"
                />
              </label>
            </>
          )}
          <button onClick={saveMode} disabled={saving} className="rounded-btn bg-accent px-4 py-2 text-sm font-medium text-white disabled:opacity-50">
            {saving ? '保存中…' : '保存运行模式'}
          </button>
        </div>
        {worker?.state && (
          <div className="mt-4 rounded-btn border border-border bg-elevated/30 p-3 text-xs text-secondary">
            <div>worker 状态：<span className="font-medium text-foreground">{String(worker.state)}</span>{worker.connected ? ' · 已连接' : ' · 未连接'}</div>
            <div className="mt-1">节点：{worker.name || '—'} {worker.node_id ? `(${worker.node_id})` : ''} · 最后心跳 {fmtTime(worker.last_seen_at)}</div>
            <div className="mt-1">数据版本：{worker.data_revision || '尚未同步'} · 已同步文件 {worker.sync_files ?? 0}</div>
            <div className="mt-1">当前活动：{activityLabel(worker.activity)} {fmtProgress(worker.activity_progress)}{worker.activity_progress?.detail ? ` · ${worker.activity_progress.detail}` : ''}</div>
            {worker.current_job_id && <div className="mt-1">当前任务：{worker.current_job_id} · {worker.current_job_state || 'running'}</div>}
            {worker.last_progress && <div className="mt-1 text-muted">最近进度：{JSON.stringify(worker.last_progress)}</div>}
            {worker.last_error && <div className="mt-1 text-danger">最近错误：{worker.last_error}</div>}
          </div>
        )}
      </section>

      {mode === 'cloud' && (
        <>
          <section className="rounded-card border border-border bg-surface p-4">
            <h2 className="text-sm font-semibold text-foreground">是否允许本机执行策略回测</h2>
            <p className="mt-1 text-xs text-muted">关闭后，新提交或重试的普通策略回测只进入远程队列，由已通过的 worker 领取；修改立即对新任务生效，无需重启。</p>
            <div className="mt-4 flex gap-3">
              {[{ value: true, label: '是' }, { value: false, label: '否' }].map((row) => (
                <label key={row.label} className={cn('flex cursor-pointer items-center gap-2 rounded-btn border px-3 py-2 text-sm', allowLocal === row.value ? 'border-accent bg-accent/10 text-accent' : 'border-border text-secondary')}>
                  <input type="radio" name="allow-local" checked={allowLocal === row.value} onChange={() => void setLocal(row.value)} />
                  {row.label}
                </label>
              ))}
            </div>
          </section>

          <section className="rounded-card border border-border bg-surface p-4">
            <div className="flex items-center justify-between gap-2">
              <div>
                <h2 className="text-sm font-semibold text-foreground">回测节点</h2>
                <p className="mt-1 text-xs text-muted">worker 配置云端地址后会自动出现在这里，首次需要点击「通过」才会接入。</p>
              </div>
              <button onClick={() => void refreshNodes()} disabled={refreshing} className="rounded-btn border border-border px-3 py-1.5 text-xs text-secondary hover:text-foreground disabled:opacity-50">{refreshing ? '刷新中…' : '刷新'}</button>
            </div>
            <div className="mt-4 overflow-x-auto">
              <table className="w-full min-w-[860px] text-left text-xs">
                <thead className="text-muted">
                  <tr className="border-b border-border">
                    <th className="py-2 pr-3">节点</th><th className="py-2 pr-3">状态</th><th className="py-2 pr-3">最后心跳</th><th className="py-2 pr-3">版本</th><th className="py-2 pr-3">数据版本</th><th className="py-2 pr-3">当前活动</th><th className="py-2 pr-3">当前任务</th><th className="py-2">操作</th>
                  </tr>
                </thead>
                <tbody>
                  {nodes.map((node) => {
                    const stale = node.data_revision !== currentRevision
                    return (
                      <tr key={node.id} className="border-b border-border/60 align-top">
                        <td className="py-2 pr-3">
                          <div className="font-medium text-foreground">{node.name}</div>
                          <div className="text-muted">{node.platform || '—'}</div>
                          <div className="mt-0.5 font-mono text-[10px] text-muted" title={`节点 ${node.id}`}>
                            #{node.id.slice(0, 8)}{node.machine_fingerprint ? ` · 机器 ${node.machine_fingerprint}` : ''}
                          </div>
                        </td>
                        <td className="py-2 pr-3">{statusLabel(node.status)}{node.protocol_ok === false && <div className="mt-1 text-danger">需要升级</div>}</td>
                        <td className="py-2 pr-3">{fmtTime(node.last_seen_at)}{node.online === false && <div className="text-muted">离线</div>}</td>
                        <td className="py-2 pr-3">{node.app_version || '—'}<div className="text-muted">协议 v{node.protocol_version || '—'}</div></td>
                        <td className="py-2 pr-3"><span className="font-mono">{node.data_revision ? node.data_revision.slice(0, 10) : '未同步'}</span>{stale && node.data_revision && <div className="mt-1 text-amber-500">落后</div>}</td>
                        <td className="py-2 pr-3">
                          <div>{activityLabel(node.activity)} {fmtProgress(node.activity_progress)}</div>
                          {node.activity_progress?.detail && <div className="mt-1 max-w-[240px] truncate text-muted" title={node.activity_progress.detail}>{node.activity_progress.detail}</div>}
                        </td>
                        <td className="py-2 pr-3 font-mono">{node.current_job_id || '—'}</td>
                        <td className="py-2">
                          <div className="flex flex-wrap gap-1.5">
                            {node.status === 'pending' && <button disabled={!!busy} onClick={() => void nodeAction(node, 'approve')} className="rounded-btn bg-accent px-2 py-1 text-white disabled:opacity-50">通过</button>}
                            {node.status === 'enabled' && <button disabled={!!busy} onClick={() => void nodeAction(node, 'disable')} className="rounded-btn border border-border px-2 py-1 text-secondary disabled:opacity-50">停用</button>}
                            {node.status === 'disabled' && <button disabled={!!busy} onClick={() => void nodeAction(node, 'enable')} className="rounded-btn border border-border px-2 py-1 text-secondary disabled:opacity-50">启用</button>}
                            {node.status !== 'enabled' && <button disabled={!!busy} onClick={() => void nodeAction(node, 'remove')} className="rounded-btn border border-border px-2 py-1 text-danger disabled:opacity-50">删除</button>}
                          </div>
                        </td>
                      </tr>
                    )
                  })}
                  {!nodes.length && <tr><td colSpan={8} className="py-8 text-center text-muted">暂无节点。worker 配置云端地址并连接后会出现在这里。</td></tr>}
                </tbody>
              </table>
            </div>
          </section>
        </>
      )}
    </div>
  )
}

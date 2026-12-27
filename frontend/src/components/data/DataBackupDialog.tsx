/**
 * 行情数据备份 / 恢复。
 *
 * 导出：勾选行情数据类别（含指数日 K）→ 后台打包 → 下载 ZIP。
 * 恢复：上传 ZIP → 预览各表/冲突/依赖警告 → 选表与写入模式 → 后台恢复。
 *
 * 两个任务都走后台线程 + 轮询：关掉弹窗任务继续跑，重新打开自动接上最近的
 * 那一个（进度、结果、下载都在）。
 */
import { useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  AlertTriangle, CheckCircle2, Download, FileArchive, HardDrive, Loader2, Upload, X,
} from 'lucide-react'
import {
  api, dataBackupDownloadUrl, uploadDataBackup,
  type DataBackupEstimate, type DataBackupPreview, type DataBackupTask,
} from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { Modal } from '@/components/Modal'
import { toast } from '@/components/Toast'

type Tab = 'export' | 'restore'
type Mode = 'replace' | 'merge'

const PHASE: Record<string, string> = {
  queued: '排队中', scanning: '统计文件', packing: '打包', restoring: '写入分区', done: '完成',
}
const DONE_STATES = new Set(['succeeded', 'failed', 'cancelled'])
const MAX_UPLOAD = 4 * 1024 ** 3

const bytes = (value?: number | null) => {
  if (value == null || !Number.isFinite(value)) return '—'
  if (value === 0) return '0 B'
  if (value >= 1024 ** 3) return `${(value / 1024 ** 3).toFixed(2)} GB`
  if (value >= 1024 ** 2) return `${(value / 1024 ** 2).toFixed(1)} MB`
  return `${Math.max(1, Math.round(value / 1024))} KB`
}

const BUTTON = 'inline-flex min-h-9 items-center justify-center gap-1.5 rounded-btn border border-border bg-surface px-3 text-sm text-secondary transition-colors hover:bg-elevated hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent disabled:cursor-not-allowed disabled:opacity-50'
const PRIMARY = 'inline-flex min-h-9 items-center justify-center gap-1.5 rounded-btn bg-accent px-3.5 text-sm font-medium text-white transition-opacity hover:opacity-90 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent disabled:cursor-not-allowed disabled:opacity-50'

function Bar({ value }: { value: number }) {
  return <div className="h-1.5 overflow-hidden rounded-full bg-elevated">
    <div className="h-full rounded-full bg-accent transition-[width] duration-300"
      style={{ width: `${Math.min(100, Math.max(0, value * 100))}%` }} />
  </div>
}

function TaskProgress({ task }: { task: DataBackupTask }) {
  const ratio = task.total > 0 ? task.done / task.total : 0
  const label = task.state === 'cancelled' ? '已取消'
    : task.state === 'failed' ? '失败'
      : PHASE[task.phase] ?? task.phase
  return <div className="space-y-1.5 rounded-card border border-border bg-elevated/30 px-3 py-2.5">
    <div className="flex items-center gap-2 text-xs">
      {task.state === 'running' || task.state === 'queued'
        ? <Loader2 className="h-3.5 w-3.5 animate-spin text-accent" />
        : task.state === 'succeeded'
          ? <CheckCircle2 className="h-3.5 w-3.5 text-accent" />
          : <AlertTriangle className="h-3.5 w-3.5 text-danger" />}
      <span>{label}</span>
      <span className="ml-auto font-mono text-[11px] text-muted">
        {task.total > 0 ? `${task.done.toLocaleString()} / ${task.total.toLocaleString()}` : '—'}
        {task.bytes > 0 && ` · ${bytes(task.bytes)}`}
      </span>
    </div>
    <Bar value={ratio} />
    {task.error && task.state !== 'cancelled'
      && <p className="text-[11px] leading-5 text-danger">{task.error}</p>}
  </div>
}

/** 轮询后台任务；进入终态后回调一次。 */
function useTask(taskId: string | null, onDone?: (task: DataBackupTask) => void) {
  const [task, setTask] = useState<DataBackupTask | null>(null)
  const done = useRef(onDone)
  done.current = onDone
  useEffect(() => {
    if (!taskId) { setTask(null); return }
    let alive = true
    const timer = window.setInterval(async () => {
      try {
        const next = await api.dataBackupTask(taskId)
        if (!alive) return
        setTask(next)
        if (DONE_STATES.has(next.state)) {
          window.clearInterval(timer)
          done.current?.(next)
        }
      } catch {
        window.clearInterval(timer)
      }
    }, 800)
    return () => { alive = false; window.clearInterval(timer) }
  }, [taskId])
  return task
}

/** 优先接还在跑的；否则接 24 小时内那次成功（还能下载）；失败/取消的不接。 */
function pickResumable(tasks: DataBackupTask[]): string | null {
  const running = tasks.find(task => !DONE_STATES.has(task.state))
  if (running) return running.id
  const cutoff = Date.now() / 1000 - 24 * 3600
  const succeeded = tasks.find(task => task.state === 'succeeded' && task.created_at >= cutoff)
  return succeeded ? succeeded.id : null
}

export function DataBackupDialog({ onClose }: { onClose: () => void }) {
  const [tab, setTab] = useState<Tab>('export')
  const [exportTaskId, setExportTaskId] = useState<string | null>(null)
  const [restoreTaskId, setRestoreTaskId] = useState<string | null>(null)
  const exportTask = useTask(exportTaskId)
  const restoreTask = useTask(restoreTaskId)

  // 打开时接上后台仍在跑（或刚跑完）的任务：关掉弹窗不等于取消任务。
  useEffect(() => {
    let alive = true
    void Promise.all([
      api.dataBackupTasks('export').catch(() => ({ tasks: [] })),
      api.dataBackupTasks('restore').catch(() => ({ tasks: [] })),
    ]).then(([exports, restores]) => {
      if (!alive) return
      const latestExport = pickResumable(exports.tasks)
      const latestRestore = pickResumable(restores.tasks)
      if (latestExport) setExportTaskId(current => current ?? latestExport)
      if (latestRestore) setRestoreTaskId(current => current ?? latestRestore)
    })
    return () => { alive = false }
  }, [])

  const close = () => onClose()

  return <Modal onClose={close} ariaLabel="行情数据备份与恢复"
    panelClassName="w-[min(800px,95vw)] max-h-[88vh] overflow-hidden rounded-card border border-border bg-surface shadow-2xl">
    <div className="flex items-center gap-2 border-b border-border px-4 py-3">
      <HardDrive className="h-4 w-4 text-secondary" aria-hidden="true" />
      <h2 className="text-sm font-semibold">行情数据备份</h2>
      <button type="button" onClick={close} aria-label="关闭"
        className="ml-auto rounded-btn p-1.5 text-muted transition-colors hover:bg-elevated hover:text-foreground">
        <X className="h-4 w-4" />
      </button>
    </div>
    <div className="flex gap-1 border-b border-border px-3">
      {([['export', '备份导出'], ['restore', '恢复导入']] as const).map(([key, label]) =>
        <button key={key} type="button" onClick={() => setTab(key)}
          className={`-mb-px border-b-2 px-3 py-2 text-xs transition-colors ${tab === key
            ? 'border-accent font-medium text-foreground' : 'border-transparent text-muted hover:text-foreground'}`}>
          {label}
        </button>)}
    </div>
    <div className="max-h-[calc(88vh-8rem)] overflow-y-auto p-4">
      {tab === 'export'
        ? <ExportPanel task={exportTask} onStart={setExportTaskId} onReset={() => setExportTaskId(null)} />
        : <RestorePanel task={restoreTask} onStart={setRestoreTaskId} />}
    </div>
  </Modal>
}

function ExportPanel({ task, onStart, onReset }: {
  task: DataBackupTask | null; onStart: (id: string) => void; onReset: () => void
}) {
  const { data, isLoading } = useQuery<DataBackupEstimate>({
    queryKey: ['data-backup-estimate'], queryFn: () => api.dataBackupEstimate(), staleTime: 30_000,
  })
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const initialised = useRef(false)

  useEffect(() => {
    if (!initialised.current && data) {
      initialised.current = true
      setSelected(new Set(data.tables.filter(item => item.files > 0).map(item => item.key)))
    }
  }, [data])

  const chosen = (data?.tables ?? []).filter(item => selected.has(item.key))
  const totalBytes = chosen.reduce((sum, item) => sum + item.bytes, 0)
  const totalFiles = chosen.reduce((sum, item) => sum + item.files, 0)
  const free = data?.free_bytes ?? null
  const enough = free == null || free > totalBytes + 512 * 1024 ** 2

  const start = async () => {
    if (!chosen.length || busy) return
    setBusy(true); setError('')
    try {
      const result = await api.dataBackupExport(chosen.map(item => item.key))
      onStart(result.task_id)
    } catch (err) {
      setError(err instanceof Error ? err.message : '无法创建打包任务')
    } finally { setBusy(false) }
  }

  const done = task?.state === 'succeeded'
  const running = !!task && !DONE_STATES.has(task.state)

  // 关掉弹窗不会中断，真要停下只能显式取消。
  const cancel = async () => {
    if (!task || !running) return
    setError('')
    await api.dataBackupCancel(task.id).catch(err => {
      setError(err instanceof Error ? err.message : '无法取消任务')
    })
  }

  return <div className="space-y-3">
    <p className="text-xs leading-5 text-secondary">
      勾选要备份的数据，打包成一个 ZIP。导出期间会暂停实时行情与分钟增量，避免把写到一半的分区打进包。
      配置（策略、信号、自选）请用「配置备份」，不在这里。
    </p>

    {isLoading
      ? <div className="grid h-24 place-items-center text-xs text-muted">正在统计各表文件…</div>
      : <div className="overflow-hidden rounded-card border border-border">
        <table className="w-full text-xs">
          <thead className="bg-elevated/60 text-[11px] text-muted">
            <tr>
              <th scope="col" className="w-8 px-2 py-1.5" />
              <th scope="col" className="px-2 py-1.5 text-left font-medium">数据</th>
              <th scope="col" className="px-2 py-1.5 text-right font-medium">文件</th>
              <th scope="col" className="px-2 py-1.5 text-right font-medium">大小</th>
              <th scope="col" className="px-2 py-1.5 text-right font-medium">覆盖区间</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-border/60">
            {(data?.tables ?? []).map(item => <tr key={item.key}
              className={`hover:bg-elevated/30 ${item.files === 0 ? 'opacity-50' : ''}`}>
              <td className="px-2 py-1.5">
                <input type="checkbox" className="accent-accent" checked={selected.has(item.key)}
                  disabled={item.files === 0} aria-label={`备份${item.label}`} onChange={() => {
                    const next = new Set(selected)
                    if (next.has(item.key)) next.delete(item.key); else next.add(item.key)
                    setSelected(next)
                  }} />
              </td>
              <td className="px-2 py-1.5">{item.label}</td>
              <td className="px-2 py-1.5 text-right font-mono text-secondary">{item.files.toLocaleString()}</td>
              <td className="px-2 py-1.5 text-right font-mono text-secondary">{bytes(item.bytes)}</td>
              <td className="px-2 py-1.5 text-right font-mono text-muted">
                {item.range ? `${item.range[0]} ~ ${item.range[1]}` : '—'}
              </td>
            </tr>)}
          </tbody>
        </table>
      </div>}

    <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-muted">
      <span>已选 {chosen.length} 类 · {totalFiles.toLocaleString()} 文件 · {bytes(totalBytes)}</span>
      {free != null && <span className={enough ? '' : 'text-danger'}>磁盘可用 {bytes(free)}</span>}
      {!enough && <span className="text-danger">空间不足：打包需要约 {bytes(totalBytes)} 临时空间</span>}
    </div>

    {!done && <div className="flex items-center gap-2">
      <button type="button" className={PRIMARY} onClick={start} disabled={busy || running || !chosen.length || !enough}>
        {busy || running ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <FileArchive className="h-3.5 w-3.5" />}
        {running ? '正在打包…' : '开始打包'}
      </button>
      {running && <button type="button" className={BUTTON} onClick={() => void cancel()}>取消</button>}
      {running && <span className="text-[11px] text-muted">任务在后台执行，关掉窗口不影响。</span>}
    </div>}

    {error && <p className="text-xs text-danger">{error}</p>}
    {task && !done && <TaskProgress task={task} />}
    {done && <div className="flex flex-wrap items-center gap-2 rounded-card border border-accent/30 bg-accent/[0.06] px-3 py-2.5">
      <CheckCircle2 className="h-4 w-4 text-accent" />
      <span className="text-xs">
        打包完成{task?.result?.tables ? ` · ${Object.keys(task.result.tables).length} 类` : ''} · {bytes(task?.bytes)}
      </span>
      <button type="button" className={`${BUTTON} ml-auto`} onClick={onReset}>重新打包</button>
      <a className={BUTTON} href={dataBackupDownloadUrl(task!.id)} download>
        <Download className="h-3.5 w-3.5" />下载备份
      </a>
    </div>}
  </div>
}

function RestorePanel({ task, onStart }: { task: DataBackupTask | null; onStart: (id: string) => void }) {
  const client = useQueryClient()
  const input = useRef<HTMLInputElement>(null)
  const [file, setFile] = useState<File | null>(null)
  const [percent, setPercent] = useState(0)
  const [uploadId, setUploadId] = useState('')
  const [preview, setPreview] = useState<DataBackupPreview | null>(null)
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const [mode, setMode] = useState<Mode>('replace')
  const [confirmed, setConfirmed] = useState(false)
  const [busy, setBusy] = useState<'upload' | 'inspect' | 'apply' | null>(null)
  const [error, setError] = useState('')
  const finished = useRef(false)

  useEffect(() => {
    if (task?.state === 'succeeded' && !finished.current) {
      finished.current = true
      void Promise.all([
        client.invalidateQueries({ queryKey: QK.dataStatus }),
        client.invalidateQueries({ queryKey: QK.dataIntegrity }),
      ])
    }
  }, [task?.state, client])

  const pick = async (next: File) => {
    if (busy) return
    setFile(next); setPreview(null); setUploadId(''); setError(''); setPercent(0); setConfirmed(false)
    if (next.size > MAX_UPLOAD) { setError('备份包超过 4GB 上限'); return }
    setBusy('upload')
    try {
      const uploaded = await uploadDataBackup(next, (loaded, total) => setPercent(total ? loaded / total : 0))
      setUploadId(uploaded.upload_id)
      setBusy('inspect')
      const result = await api.dataBackupInspect(uploaded.upload_id)
      setPreview(result)
      setSelected(new Set(result.tables.filter(item => item.files > 0).map(item => item.key)))
    } catch (err) {
      setError(err instanceof Error ? err.message : '备份包解析失败')
    } finally { setBusy(null) }
  }

  const apply = async () => {
    if (!uploadId || !preview || busy) return
    const tables = preview.tables.filter(item => selected.has(item.key)).map(item => item.key)
    if (!tables.length) { setError('至少选择一类数据'); return }
    setBusy('apply'); setError(''); finished.current = false
    try {
      const result = await api.dataBackupApply(uploadId, tables, mode)
      onStart(result.task_id)
      toast('已开始恢复，期间实时行情会暂停', 'success')
    } catch (err) {
      setError(err instanceof Error ? err.message : '无法开始恢复')
    } finally { setBusy(null) }
  }

  const running = !!task && !DONE_STATES.has(task.state)
  const result = task?.state === 'succeeded' ? task.result : null

  return <div className="space-y-3">
    <p className="text-xs leading-5 text-secondary">
      上传备份包后先预览再写入。默认「覆盖分区」：包内出现的日期整分区替换，包外日期与股票不受影响。
    </p>

    {!preview && <button type="button" onClick={() => input.current?.click()} disabled={!!busy}
      className="flex w-full flex-col items-center gap-1.5 rounded-card border border-dashed border-border bg-elevated/20 px-4 py-7 text-xs text-muted transition-colors hover:border-accent/50 hover:text-foreground disabled:opacity-60">
      {busy ? <Loader2 className="h-6 w-6 animate-spin text-accent" /> : <Upload className="h-6 w-6" />}
      <span>{busy === 'upload' ? `正在上传… ${(percent * 100).toFixed(0)}%` : busy === 'inspect' ? '正在检查备份包…' : '选择或拖入行情数据备份 ZIP'}</span>
      <span className="text-[11px] text-muted/70">最大 4GB · 只接受本系统导出的数据备份包</span>
    </button>}

    <input ref={input} type="file" accept=".zip,application/zip" className="hidden"
      onChange={event => {
        const next = event.target.files?.[0]
        event.target.value = ''
        if (next) void pick(next)
      }} />

    {busy === 'upload' && <Bar value={percent} />}
    {error && <p className="text-xs text-danger">{error}</p>}

    {preview && <>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 rounded-card border border-border bg-elevated/30 px-3 py-2 text-[11px] text-muted">
        <span className="text-foreground">{file?.name}</span>
        <span>导出时间 {preview.created_at ? new Date(preview.created_at).toLocaleString('zh-CN') : '—'}</span>
        <span>来源版本 {preview.app_version || '—'}</span>
        <span>{preview.total_files.toLocaleString()} 文件 · {bytes(preview.total_bytes)}</span>
      </div>

      {preview.warnings.length > 0 && <ul className="space-y-1 rounded-card border border-warning/30 bg-warning/[0.06] px-3 py-2">
        {preview.warnings.map(text => <li key={text} className="flex gap-1.5 text-[11px] leading-5 text-warning">
          <AlertTriangle className="mt-0.5 h-3 w-3 shrink-0" />{text}
        </li>)}
      </ul>}

      <div className="overflow-hidden rounded-card border border-border">
        <table className="w-full text-xs">
          <thead className="bg-elevated/60 text-[11px] text-muted"><tr>
            <th scope="col" className="w-8 px-2 py-1.5" />
            <th scope="col" className="px-2 py-1.5 text-left font-medium">数据</th>
            <th scope="col" className="px-2 py-1.5 text-right font-medium">文件</th>
            <th scope="col" className="px-2 py-1.5 text-right font-medium">大小</th>
            <th scope="col" className="px-2 py-1.5 text-right font-medium">覆盖本地</th>
          </tr></thead>
          <tbody className="divide-y divide-border/60">
            {preview.tables.map(item => <tr key={item.key} className={item.files === 0 ? 'opacity-50' : ''}>
              <td className="px-2 py-1.5">
                <input type="checkbox" className="accent-accent" checked={selected.has(item.key)}
                  disabled={item.files === 0} aria-label={`恢复${item.label}`} onChange={() => {
                    const next = new Set(selected)
                    if (next.has(item.key)) next.delete(item.key); else next.add(item.key)
                    setSelected(next)
                  }} />
              </td>
              <td className="px-2 py-1.5">{item.label}</td>
              <td className="px-2 py-1.5 text-right font-mono text-secondary">{item.files.toLocaleString()}</td>
              <td className="px-2 py-1.5 text-right font-mono text-secondary">{bytes(item.bytes)}</td>
              <td className="px-2 py-1.5 text-right font-mono text-muted">
                {item.conflicts ? `${item.conflicts.toLocaleString()} 个分区` : '无冲突'}
              </td>
            </tr>)}
          </tbody>
        </table>
      </div>

      <div className="space-y-1.5">
        <span className="text-xs text-secondary">写入方式</span>
        <label className="flex items-start gap-2 text-xs">
          <input type="radio" name="backup-mode" className="mt-0.5 accent-accent" checked={mode === 'replace'}
            onChange={() => setMode('replace')} />
          <span>覆盖分区（默认）<span className="ml-1 text-[11px] text-muted">包内日期整分区替换，最快；同日包内没有的股票会消失</span></span>
        </label>
        <label className="flex items-start gap-2 text-xs">
          <input type="radio" name="backup-mode" className="mt-0.5 accent-accent" checked={mode === 'merge'}
            onChange={() => setMode('merge')} />
          <span>按主键合并<span className="ml-1 text-[11px] text-muted">保留本地独占行，备份行优先；4880 个分区会慢一些</span></span>
        </label>
      </div>

      <label className="flex items-start gap-2 rounded-card border border-danger/25 bg-danger/[0.05] px-3 py-2 text-[11px] leading-5">
        <input type="checkbox" className="mt-0.5 accent-accent" checked={confirmed}
          onChange={event => setConfirmed(event.target.checked)} />
        <span>我了解恢复会覆盖本地同名分区；恢复 Enriched 会改变指标结果，恢复完成后按需重算。</span>
      </label>

      <div className="flex items-center gap-2">
        <button type="button" className={PRIMARY} onClick={apply}
          disabled={!confirmed || !!busy || running || !selected.size}>
          {running ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Upload className="h-3.5 w-3.5" />}
          {running ? '正在恢复…' : '开始恢复'}
        </button>
        <button type="button" className={BUTTON} disabled={!!busy || running}
          onClick={() => { setPreview(null); setFile(null); setUploadId('') }}>重新选择</button>
      </div>
    </>}

    {task && <TaskProgress task={task} />}
    {running && <p className="text-[11px] text-muted">恢复在后台执行，关掉窗口不影响；完成后数据画像会自动刷新。</p>}

    {result && <div className="space-y-1.5 rounded-card border border-border bg-elevated/20 px-3 py-2.5">
      <div className="flex items-center gap-2 text-xs">
        <CheckCircle2 className="h-3.5 w-3.5 text-accent" />
        已恢复 {result.written ?? 0} 个分区
        {result.merged ? ` · 其中合并 ${result.merged}` : ''}
        {result.rows ? ` · ${Number(result.rows).toLocaleString()} 行` : ''}
      </div>
      {Object.entries(result.tables ?? {}).map(([key, item]) => <div key={key}
        className="flex items-center gap-2 text-[11px] text-muted">
        <span className="w-16 shrink-0">{item.label}</span>
        <span className="font-mono">写入 {item.written} · 失败 {item.failed}</span>
      </div>)}
      {(result.skipped_tables ?? []).map(item => <p key={item.key} className="text-[11px] text-warning">
        已跳过 {item.key}：{item.reason}
      </p>)}
      {(result.failed ?? []).length > 0 && <details className="text-[11px] text-danger">
        <summary className="cursor-pointer">{result.failed?.length} 个分区失败（点击查看前 20 条）</summary>
        <ul className="mt-1 space-y-0.5 font-mono">
          {(result.failed ?? []).map(item => <li key={item.name}>{item.name}：{item.error}</li>)}
        </ul>
      </details>}
      {result.rollback_dir && <p className="text-[11px] text-muted">回滚副本保留在 {result.rollback_dir}</p>}
    </div>}
  </div>
}

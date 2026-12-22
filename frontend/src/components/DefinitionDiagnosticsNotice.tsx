import { useQuery } from '@tanstack/react-query'
import { AlertTriangle } from 'lucide-react'
import { api, type DefinitionDiagnosticError, type DefinitionDuplicateGroup } from '@/lib/api'
import { QK } from '@/lib/queryKeys'

type Kind = 'signal' | 'factor' | 'strategy'
const KIND_LABEL: Record<Kind, string> = { signal: '信号', factor: '因子', strategy: '策略' }

export function DefinitionDiagnosticsNotice({ kinds = ['signal', 'factor', 'strategy'] }: { kinds?: Kind[] }) {
  const available = typeof api.definitionDiagnostics === 'function'
  const query = useQuery({
    queryKey: QK.definitionDiagnostics,
    queryFn: ({ signal }) => api.definitionDiagnostics(signal),
    enabled: available,
    staleTime: 60_000,
    retry: false,
  })
  const data = query.data
  if (!data) return null
  const items: (DefinitionDiagnosticError & { kind: Kind })[] = kinds.flatMap(kind =>
    (data.errors[kind] ?? []).map(item => ({ ...item, kind })),
  )
  const duplicateGroups: (DefinitionDuplicateGroup & { kind: Kind })[] = kinds.flatMap(kind =>
    (data.duplicates?.[kind] ?? []).map(group => ({ ...group, kind })),
  )
  if (items.length === 0 && duplicateGroups.length === 0) return null

  return (
    <div role="status" className="mb-3 rounded-lg border border-warning/30 bg-warning/10 px-3 py-2 text-xs text-warning">
      <div className="flex items-start gap-2">
        <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
        <div className="min-w-0 flex-1 space-y-1.5">
          {items.length > 0 && (
            <div>
              <div className="font-medium">
                有 {items.length} 个定义加载或校验失败，已隔离跳过，不影响其他定义正常使用。
              </div>
              <details className="mt-1">
                <summary className="cursor-pointer select-none text-warning/90 hover:text-warning">查看失败明细</summary>
                <ul className="mt-1.5 max-h-56 space-y-1 overflow-auto font-mono text-[11px] leading-relaxed">
                  {items.slice(0, 50).map(item => (
                    <li key={`${item.kind}:${item.path}:${item.file}`} className="break-words">
                      <span className="mr-1 rounded bg-warning/15 px-1">{KIND_LABEL[item.kind]}</span>
                      <span className="text-foreground/80">{item.file}</span>
                      <span className="text-warning/90">：{item.error}</span>
                    </li>
                  ))}
                  {items.length > 50 && <li className="text-warning/80">……另有 {items.length - 50} 条未显示</li>}
                </ul>
              </details>
            </div>
          )}
          {duplicateGroups.length > 0 && (
            <div>
              <div className="font-medium">
                发现 {duplicateGroups.length} 组疑似重复定义，仅告警，不影响加载与使用。
              </div>
              <details className="mt-1">
                <summary className="cursor-pointer select-none text-warning/90 hover:text-warning">查看重复明细</summary>
                <ul className="mt-1.5 max-h-56 space-y-1 overflow-auto text-[11px] leading-relaxed">
                  {duplicateGroups.slice(0, 50).map(group => (
                    <li key={`${group.kind}:${group.fingerprint}`} className="break-words">
                      <span className="mr-1 rounded bg-warning/15 px-1">{KIND_LABEL[group.kind]}</span>
                      <span className="text-foreground/80">
                        {group.items.map(item => `${item.label}（${item.id}）`).join(' ≈ ')}
                      </span>
                      <span className="text-warning/90">：{group.reason}</span>
                    </li>
                  ))}
                  {duplicateGroups.length > 50 && <li className="text-warning/80">……另有 {duplicateGroups.length - 50} 组未显示</li>}
                </ul>
              </details>
            </div>
          )}
        </div>
      </div>
    </div>
  )
}

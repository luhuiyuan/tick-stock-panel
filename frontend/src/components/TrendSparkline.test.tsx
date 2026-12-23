// @vitest-environment jsdom
;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true
import { act, type ReactNode } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, expect, it } from 'vitest'
import { TrendSparkline } from './TrendSparkline'

let container: HTMLDivElement | null = null
let root: Root | null = null

function render(node: ReactNode) {
  container = document.createElement('div')
  document.body.appendChild(container)
  act(() => {
    root = createRoot(container as HTMLDivElement)
    root.render(node)
  })
}

afterEach(() => {
  act(() => root?.unmount())
  container?.remove()
  root = null
  container = null
})

it('样本不足时显示采集占位', () => {
  render(
    <TrendSparkline
      timestamps={[1000]}
      layers={[{ key: 'cpu', label: 'CPU', color: 'hsl(var(--accent))', values: [12] }]}
      windowSeconds={1800}
      now={1000}
      ariaLabel="CPU"
    />,
  )
  expect(container?.textContent).toContain('正在采集')
})

it('样本足够时渲染堆叠曲线、刻度与图例', () => {
  render(
    <TrendSparkline
      timestamps={[1000, 1005, 1010, 1015]}
      layers={[
        { key: 'mem', label: '实际占用', color: 'hsl(var(--accent))', values: [60, 62, 61, 63] },
        { key: 'cache', label: '可回收缓存', color: 'hsl(var(--fg-muted))', values: [10, 11, 12, 11], stroke: false },
      ]}
      windowSeconds={1800}
      now={1015}
      showLegend
      ariaLabel="内存"
    />,
  )
  const paths = container?.querySelectorAll('path') ?? []
  expect(paths.length).toBeGreaterThanOrEqual(3)
  // 单调三次插值: 路径应包含三次贝塞尔段, 而不是折线段
  expect(Array.from(paths).some(p => p.getAttribute('d')?.includes(' C '))).toBe(true)
  // 纵轴百分比刻度
  for (const tick of ['0%', '50%', '100%']) {
    expect(container?.textContent).toContain(tick)
  }
  // 横轴时间刻度
  expect(container?.textContent).toContain('-30分')
  expect(container?.textContent).toContain('-20分')
  expect(container?.textContent).toContain('-10分')
  expect(container?.textContent).toContain('现在')
  // 图例
  expect(container?.textContent).toContain('实际占用')
  expect(container?.textContent).toContain('可回收缓存')
})

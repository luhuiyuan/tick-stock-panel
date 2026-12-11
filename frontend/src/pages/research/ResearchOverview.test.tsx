// @vitest-environment jsdom
import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it } from 'vitest'
import { FactorOverview } from './ResearchOverview'
import type { Row } from './panelResearch'

it('distinguishes archived fixed combinations and uses the final plotted NAV, not a similarly named field', () => {
  const row = (kind: string, left: string, right: string, exitNav: number): Row => ({
    kind,
    candidate: { kind: 'combination', members: [
      { factor_id: 'draft_price', direction: 'positive', weight: Number(left[0]) / 3, weight_fraction: left },
      { factor_id: 'volume', direction: 'negative', weight: Number(right[0]) / 3, weight_fraction: right },
    ] },
    effective_groups: 2,
    portfolio_nav: { '2': { qd_net_return: .05 } },
    periods: [
      { exit: '2025-01-03', groups: [{ group: '2', qd_net_nav: 1.02 }] },
      { exit: '2025-01-10', groups: [{ group: '2', qd_net_nav: exitNav }] },
    ],
  })
  const first = row('factor_exploration', '1/3', '2/3', 1.05)
  const second = row('factor_independent_confirmation', '2/3', '1/3', .98)
  const missing = { ...first, effective_groups: 3 }
  const host = document.createElement('div')
  host.innerHTML = renderToStaticMarkup(<FactorOverview rows={[first, second, missing]} drafts={{ draft_price: {} }} />)
  const rows = [...host.querySelectorAll('tbody tr')]
  expect(rows.map(r => r.lastElementChild?.textContent)).toEqual(['1.050', '0.980', '—'])
  expect(rows[0].textContent).toContain('draft_price (1/3，DSL 草稿) + volume (2/3)')
  expect(rows[1].textContent).toContain('draft_price (2/3，DSL 草稿) + volume (1/3)')
  const chartNames = [...host.querySelectorAll('figcaption')].map(n => n.textContent)
  expect(chartNames[0]).toContain('探索（非独立证据）')
  expect(chartNames[1]).toContain('样本外独立确认')
})

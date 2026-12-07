import { lazy } from 'react'
import { ChartNoAxesCombined } from 'lucide-react'
import type { FrontendExtension } from '@/extensions/types'

const Page = lazy(() => import('./Page').then(module => ({ default: module.PerformanceResearch })))
const Detail = lazy(() => import('./Page').then(module => ({ default: module.PerformanceDetail })))

const extension: FrontendExtension = {
  id: 'official.performance-research',
  apiVersion: 1,
  routes: [
    { id: 'performance-research', path: '/performance-research', component: Page },
    { id: 'performance-research-detail', path: '/performance-research/detail', component: Detail },
  ],
  navigation: [
    { id: 'performance-research', routeId: 'performance-research', label: '回测表现', icon: ChartNoAxesCombined },
  ],
}
export default extension

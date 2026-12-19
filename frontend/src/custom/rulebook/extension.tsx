import { lazy } from 'react'
import type { FrontendExtension } from '@/extensions/types'
import { IconSignals } from '@/components/BrandIcons'

export const Rulebook = lazy(() => import('./Page').then(m => ({ default: m.Rulebook })))

const extension: FrontendExtension = {
  id: 'official.rulebook',
  apiVersion: 1,
  routes: [{ id: 'rulebook', path: '/rulebook', component: Rulebook }],
  navigation: [{ id: 'rulebook', routeId: 'rulebook', label: '过滤规则', icon: IconSignals }],
}

export default extension

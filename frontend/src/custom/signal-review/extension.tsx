import { lazy } from 'react'
import type { FrontendExtension } from '@/extensions/types'
import { IconBacktest } from '@/components/BrandIcons'

const SignalReview = lazy(() => import('./Page').then(module => ({ default: module.SignalReview })))

const extension: FrontendExtension = {
  id: 'official.signal-review',
  apiVersion: 1,
  routes: [{ id: 'signal-review', path: '/signal-review', component: SignalReview }],
  navigation: [
    { id: 'signal-review', routeId: 'signal-review', label: '信号收益回测', icon: IconBacktest },
  ],
}

export default extension

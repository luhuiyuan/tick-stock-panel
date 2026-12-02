import { lazy } from 'react'
import type { FrontendExtension } from '@/extensions/types'
import { Filter } from 'lucide-react'

const FilterReview = lazy(() => import('./Page').then(module => ({ default: module.FilterReview })))

const extension: FrontendExtension = {
  id: 'official.filter-review',
  apiVersion: 1,
  routes: [{ id: 'filter-review', path: '/filter-review', component: FilterReview }],
  navigation: [
    { id: 'filter-review', routeId: 'filter-review', label: '过滤规则验证', icon: Filter },
  ],
}

export default extension

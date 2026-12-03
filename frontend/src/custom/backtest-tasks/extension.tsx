import { lazy } from 'react'
import type { FrontendExtension } from '@/extensions/types'
import { ListChecks } from 'lucide-react'

const BacktestTasks = lazy(() => import('./Page').then(module => ({ default: module.BacktestTasks })))

const extension: FrontendExtension = {
  id: 'official.backtest-tasks',
  apiVersion: 1,
  routes: [{ id: 'backtest-tasks', path: '/backtest-tasks', component: BacktestTasks }],
  navigation: [
    { id: 'backtest-tasks', routeId: 'backtest-tasks', label: '回测任务池', icon: ListChecks },
  ],
}

export default extension

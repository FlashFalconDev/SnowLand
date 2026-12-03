import { currentClientCode } from '@/utils/tenant'

export function openDashboardRefreshChannel() {
  return typeof BroadcastChannel === 'undefined'
    ? null
    : new BroadcastChannel(`snowland:dashboard-refresh:${currentClientCode()}`)
}

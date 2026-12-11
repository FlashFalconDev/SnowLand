import type { AdminUser } from './api/auth'

export interface AdminPermissionDefinition {
  key: string
  label: string
  group: string
  description: string
}

export const orderBalancePermissions = ['order_charge_operate', 'order_amendment_refund_request', 'order_amendment_refund_review', 'order_balance_waive']

export function canUseFrontendSupport(basePath: string, user?: AdminUser | null): boolean {
  return basePath === '/flashfalcon' && !!user?.is_superuser
}

export function hasAdminPermission(user: AdminUser | null | undefined, permission?: string): boolean {
  if (!permission) return !!user?.is_manager || !!user?.is_superuser
  if (permission === 'referral_fees') {
    return !!user?.is_manager && user.role === 'hq_admin' && (user.permissions || []).includes(permission)
  }
  if (permission === 'email_settings' && user?.is_superuser) return true
  if (permission === 'insurance_ledger_finance' || permission === 'email_settings') {
    return !!user?.is_manager && user.role === 'hq_admin' && !!user.can_view_all_campuses
      && (user.permissions || []).includes(permission)
  }
  if (permission === 'member_merge') {
    return !!user?.can_view_all_campuses && (!!user.is_superuser || (!!user.is_manager && user.role === 'hq_admin'))
      && (user.permissions || []).includes(permission)
  }
  if (permission === 'vehicle_petty_cash_finance') {
    return !!user?.is_manager && ['hq_admin', 'assistant'].includes(user.role || '') && !!user.can_view_all_campuses
      && (user.permissions || []).includes(permission)
  }
  if (permission === 'insurance_id_correct') {
    return !!user?.is_manager && ['insurance', 'hq_admin'].includes(user.role || '')
      && (user.permissions || []).includes(permission)
  }
  if (orderBalancePermissions.includes(permission)) {
    return !!user?.is_manager && !['coach', 'campus_manager', 'campus_principal'].includes(user.role || '')
      && (user.permissions || []).includes(permission)
  }
  if (user?.is_superuser) return true
  if (!user?.is_manager) return false
  if (permission === 'vehicle_review' && !['hq_admin', 'campus_principal', 'campus_manager'].includes(user.role || '')) return false
  if (permission === 'vehicle_finance' && !['hq_admin', 'assistant'].includes(user.role || '')) return false
  if (['member_loyalty', 'social_sync', 'staff', 'order_export'].includes(permission) &&
    (user.role !== 'hq_admin' || !user.can_view_all_campuses)) return false
  if (['order_edit', 'order_payments', 'order_refunds'].includes(permission) &&
    ['campus_manager', 'campus_principal'].includes(user.role || '')) return false
  if (['recruitment', 'site_translations'].includes(permission) && !user.can_view_all_campuses) return false
  if (permission === 'contact_inbox' && (user.can_view_all_campuses === false || ['campus_manager', 'campus_principal', 'coach', 'photographer'].includes(user.role || ''))) return false
  return (user.permissions || []).includes(permission)
}

export function canApplyForVehiclePettyCash(user: AdminUser | null | undefined): boolean {
  return user?.is_coach === true && user.vehicle_petty_cash_apply === true
}

/** Mirrors API/bank_reconcile.py can_reconcile: all-campus HQ/assistant staff with order_payments. */
export function canPreviewBankReconcile(user: AdminUser | null | undefined): boolean {
  if (!hasAdminPermission(user, 'order_payments')) return false
  if (user?.is_superuser) return true
  return !!user?.is_manager && ['', 'hq_admin', 'assistant'].includes(user.role || '') && user.can_view_all_campuses === true
}

export function canPrepareStaffBooking(user: AdminUser | null | undefined): boolean {
  return user?.is_coach === true || hasAdminPermission(user, 'booking_links')
}

export function groupPermissions(definitions: AdminPermissionDefinition[]) {
  return definitions.reduce<Record<string, AdminPermissionDefinition[]>>((groups, permission) => {
    groups[permission.group] = groups[permission.group] || []
    groups[permission.group].push(permission)
    return groups
  }, {})
}

import adminApi from './axios'
import type { OrderBooking, PaymentStatus, ReservationStatus } from './orders'

type SplitGroup = {
  coach_id: number | null
  coach_name: string
  status: ReservationStatus
  lessons: OrderBooking[]
  equipment_label?: string
  fees: { payment_amount: number; total_fee: number; equipment_rental_fee: number; addon_fee: number | null } | null
}

export type GroupSplitAllocation = {
  equipment_booking_id?: number | null
  addon_booking_id?: number | null
  coach_fees?: Record<string, number>
  reference?: string
}

export type GroupSplitRequirements = {
  equipment: { amount: number; default_booking_id: number | null; bundled_addon: boolean } | null
  addon: { amount: number; default_booking_id: number | null; requires_reference: boolean } | null
  unknown_coach_booking_ids: number[]
}

export type GroupSplitPreview = {
  number_of_people: number
  before: SplitGroup
  retained: SplitGroup
  moved: SplitGroup
  order_totals: { payment_amount: number; total_fee: number }
  allocation_requirements: GroupSplitRequirements | null
  allocation: Omit<GroupSplitAllocation, 'reference'>
  original_coach_fees: [number, number] | null
  payments: { id: number; status: PaymentStatus; expires_at: string | null }[]
  blockers: { code: string; message: string }[]
  candidate_coaches: { id: number; name: string; requires_confirmation: boolean }[]
  can_confirm: boolean
  preview_token?: string
  restore_available: boolean
  restore_reservation_id: number | null
  origins: { booking_id: number; logical_member_id: number; original_member_id: number; original_reservation_id: number }[]
}

export async function previewGroupSplit(
  orderId: number, reservationId: number, bookingIds: number[], coachId: number | null, allocation: GroupSplitAllocation,
) {
  const result = await adminApi.post(`/orders/${orderId}/group-split/`, {
    action: 'preview', reservation_id: reservationId, booking_ids: bookingIds, coach_id: coachId, allocation,
  }) as unknown as { data: GroupSplitPreview }
  return result.data
}

export async function confirmGroupSplit(orderId: number, previewToken: string) {
  return await adminApi.post(`/orders/${orderId}/group-split/`, {
    action: 'confirm', confirmed: true, preview_token: previewToken,
  }) as unknown as { data: { source_reservation_id: number; new_reservation_id: number; restored_original_group: boolean } }
}

/**
 * 訂單管理 API
 */
import adminApi from './axios'
import type { OrderSettlement } from '../../components/booking/SettlementSummary'
import type { OrderReferrer } from './referralFees'
import type { OrderListFilters } from '../orderListFilters'

export type ReservationStatus =
  | 'created' | 'cancelled' | 'auto_assigned' | 'manually_assigned'
  | 'pending_coach_confirmation' | 'completed' | 'auto_assignment_failed'
  | 'manual_assignment_needed' | 'form_filled' | 'deleted'
export type PaymentStatus = 'unpaid' | 'pending' | 'paid' | 'expired' | 'refunded'
export type ManualPaymentPostingDateMode = 'optional' | 'required' | 'disabled'

export interface OrderBooking {
  id: number
  course_template_id?: number | null
  date: string
  start_time: string
  end_time: string
  course_name: string
}

export interface OrderAvailableCoach {
  id: number
  name: string
  availability_status: 'active' | 'passive'
  requires_confirmation: boolean
}

export interface OrderUnavailableCoach {
  id: number
  name: string
  reason_codes: string[]
  reason_details?: { code: string; message: string }[]
}

export interface OrderReservation {
  id: number
  resort: string
  course_type: string
  course_category_id: number | null
  course_category_name: string | null
  course_template_id?: number | null
  ability_level: string
  preferred_coach_id: number | null
  preferred_coach: string | null
  is_preferred_coach: boolean
  import_designation?: { coach_id: number | null; coach_name: string | null; reasons: Record<string, string> }
  scheduling_locked?: boolean
  shared_course_class_id?: number | null
  shared_class_status?: 'collecting' | 'ready' | 'cancelled' | null
  language: string
  equipment?: string | null
  equipment_assistance_time_label?: string
  number_of_people: number
  status: ReservationStatus
  total_fee: number
  candidate_status?: 'ok' | 'error'
  available_coaches?: OrderAvailableCoach[] | null
  unavailable_coaches?: OrderUnavailableCoach[] | null
  bookings: OrderBooking[]
}

export type OrderTestStatusBlockReason = { code: string; label: string; hint: string }

interface WaiverDetails {
  kind: 'waive_topup'
  previous_total: number
  waived_amount: number
  new_total: number
  original_received: number
  currency: PaymentCurrency
  remaining_due: number
  approved_by: string
  approved_at: string
}

interface PartialCancellationDetails {
  kind: 'partial_cancel'
  reservation_id: number
  lesson_count: number
  target_amount: number
  new_total: number
  remaining_groups: { id: number; amount: number }[]
  original_received: number
  currency: PaymentCurrency
  default_refund_amount: number
  refund_amount: number
  max_refund_amount: number
  native_refund_amount: number
  insurance_review_required: boolean
  refund_allowed: boolean
}

type NegotiatedResortDetails = {
  kind: 'resort_negotiated_difference'
  system_amount: number
  amount: number
  reason: string
  actor_id: number
  recorded_at: string
  currency: 'TWD'
}

type OriginalCoachFeeDetails = {
  kind: 'original_coach_fee'
  currency: 'TWD'
  actor_id: number
  approved_by: string
  approved_at: string
  recorded_at: string
  record_only?: boolean
  entries: {
    reservation_id: number; amount: number; reason: string; recorded_course_fee: number; recorded_coach_fee: number
    lessons?: { booking_id: number; course_fee: number; coach_fee: number }[]
  }[]
}

type OrderAdjustmentDetails = WaiverDetails | NegotiatedResortDetails | OriginalCoachFeeDetails | (PartialCancellationDetails & {
  approved_by: string
  approved_at: string
  retained_cancellation_amount: number
})

export interface OrderRevisionSnapshot {
  order_number?: string
  test_override_reasons?: Pick<OrderTestStatusBlockReason, 'code' | 'label'>[]
  reservations?: {
    id: number
    resort_id?: number | null
    resort_name?: string
    course_type_name?: string
    course_template_name?: string
    coach_id?: number | null
    coach_name?: string
    people?: number
    payable?: number
    status?: string
    bookings?: { id: number; date: string; start_time: string; end_time: string; course_name?: string }[]
  }[]
}

export interface Order {
  settlement?: OrderSettlement
  received_settlement?: OrderSettlement | null
  id: number
  sn: string
  is_test?: boolean
  can_schedule_unassigned?: boolean
  can_mark_test?: boolean
  can_check_test_status?: boolean
  expired_course_recovery?: { can_restore: boolean; payable: OrderSettlement }
  name: string
  user: number | null
  user_name: string
  display_name?: string
  user_email: string
  booking_contact?: { name: string; email: string; phone: string; messenger_type: string; messenger_id: string }
  reservations: OrderReservation[]
  total_fee: number
  payment_status: PaymentStatus
  has_unrejected_transfer_report: boolean
  latest_payment_has_unrejected_transfer_report: boolean
  older_unrejected_transfer_reports?: { id: number; bank_account: string; created_at: string }[]
  amendment_balance?: { amount: number; statuses: string[]; refund_action?: AmendmentRefundAction | null; settlement?: {currency:ForeignPaymentCurrency;amount:number} } | null
  payment_method: string
  capacity_conflict?: OrderCapacityConflict | null
  bank_account?: string | null
  bank_posted_date?: string | null
  manual_payment_posting_date_mode?: ManualPaymentPostingDateMode
  created_at: string
  order_number?: string
  campus?: number | null
  campus_code?: string
  campus_name?: string
  marketing_source?: string
  marketing_source_detail?: string
  marketing_source_override?: string | null
  marketing_source_options?: string[]
  referral?: OrderReferrer
  import_lesson_notes?: Record<string, string>
  line_group_url?: string
  line_group_qr_url?: string
  source_order_number?: string
  revisions?: { id: number; version: number; change_type: string; difference_amount: number; reason: string; created_at: string; created_by_name?: string; snapshot?: OrderRevisionSnapshot; adjustment_details?: OrderAdjustmentDetails }[]
  cancellation?: { id: number; status: string; reason: string; refund_amount: number | null; refund_percent: string; handling_fee_percent: string; calculation_mode: 'auto' | 'rule' | 'manual'; selected_rule_days_before: number | null; requires_cash_review:boolean;actual_received_amount:number|null;cash_review_note:string;currency_snapshot?:CancellationSettlement;refund_bank_name?:string;refund_account_number?:string;refund_account_holder?:string;refund_overseas_details?:string } | null
}

type OrderCapacityConflict = { detected_at: string; conflicts: import('@/api/booking').SlotUnavailable[] }
type CampusManagerCapacityConflict = {
  conflicts: Pick<import('@/api/booking').SlotUnavailable, 'date' | 'start_time' | 'end_time' | 'template_name'>[]
}

interface ListResp {
  code: number; msg: string
  data: { list: Order[]; total: number; page?: number; page_size?: number; total_pages?: number }
}
interface ActionResp { code: number; msg: string; restore_expired_courses?: boolean }

export interface CampusManagerOrder {
  id: number
  sn: string
  is_test?: boolean
  capacity_conflict?: CampusManagerCapacityConflict | null
  campus_name: string
  student_alias: string
  number_of_people: number
  course_dates: string[]
  sessions: {
    date: string
    start_time: string
    end_time: string
    course_type: string
    course_category_id: number | null
    course_category_name: string | null
    number_of_people: number
    ability_level: string
    age_ranges: string[]
  }[]
}

export type OrderWorkflow = 'edit' | 'payments' | 'refunds'

export interface OrdersQuery extends Partial<OrderListFilters> {
  workflow?: OrderWorkflow
  include_test?: boolean
  page?: number
  page_size?: number
  search?: string
  status?: string
  payment_status?: string
  balance_status?: string
}

export interface OrdersPage {
  items: Order[]
  total: number
  page: number
  page_size: number
  total_pages: number
}

function orderListParams(query: OrdersQuery) {
  const params: Record<string, string | number> = {
    page: query.page ?? 1,
    page_size: query.page_size ?? 10,
  }
  if (query.workflow) params.workflow = query.workflow
  if (query.include_test) params.include_test = '1'
  if (query.search) params.search = query.search
  if (query.status) params.status = query.status
  if (query.payment_status) params.payment_status = query.payment_status
  if (query.balance_status) params.balance_status = query.balance_status
  if (query.date_basis) params.date_basis = query.date_basis
  if (query.start) params.start = query.start
  if (query.end) params.end = query.end
  if (query.unassigned_coach) params.unassigned_coach = query.unassigned_coach
  return params
}

export async function fetchOrdersPaged(query: OrdersQuery = {}): Promise<OrdersPage> {
  const res = (await adminApi.get('/orders/', { params: orderListParams(query) })) as unknown as ListResp
  return {
    items: res.data?.list || [],
    total: res.data?.total || 0,
    page: res.data?.page || 1,
    page_size: res.data?.page_size || 10,
    total_pages: res.data?.total_pages || 0,
  }
}

/** 校區主管專用：只讀近期課程摘要。 */
export async function fetchCampusManagerOrdersPaged(query: Omit<OrdersQuery, 'status' | 'payment_status' | 'balance_status'> = {}) {
  const res = (await adminApi.get('/orders/', { params: orderListParams(query) })) as unknown as {
    data: { list: CampusManagerOrder[]; total: number; page: number; total_pages: number }
  }
  return res.data
}

/** 舊接口：向後相容保留，只取第一頁，避免誤抓全部訂單 */
export async function fetchOrders(): Promise<Order[]> {
  const page = await fetchOrdersPaged({ page: 1, page_size: 10 })
  return page.items
}

export async function fetchOrder(id: number, workflow?: OrderWorkflow, allCampuses = false): Promise<Order> {
  const res = (await adminApi.get(`/orders/${id}/`, {
    params: { workflow }, headers: allCampuses ? { 'X-Campus-ID': 'all' } : undefined,
  })) as any
  return res.data || res
}

export async function changeOrderTestStatus(id: number, isTest: boolean, reason: string, acknowledgedReasons?: string[]): Promise<ActionResp> {
  return await adminApi.post(`/orders/${id}/test-status/`, {
    is_test: isTest, reason, ...(acknowledgedReasons ? { acknowledged_reasons: acknowledgedReasons } : {}),
  }) as unknown as ActionResp
}

export async function saveOrderMarketingSource(id: number, source: string | null): Promise<ActionResp> {
  return (await adminApi.put(`/orders/${id}/marketing-source/`, {
    marketing_source_override: source,
  })) as unknown as ActionResp
}

export async function fetchGuestPaymentLink(id: number): Promise<{ path: string; valid_days: number }> {
  const response = (await adminApi.get(`/orders/${id}/payment-link/`)) as unknown as {
    code: number; data: { path: string; valid_days: number }
  }
  return response.data
}

/**
 * 編輯訂單：指派教練、改付款狀態、可選觸發 AI 排課
 * action='save' → 只儲存變更
 * action='schedule' → 儲存後呼叫 AI 排課
 */
export async function updateOrder(
  id: number,
  payload: {
    action: 'save' | 'schedule'
    payment_status?: PaymentStatus
    bank_posted_date?: string | null
    reject_transfer_report?: boolean
    payment_currency?: PaymentCurrency
    payment_received_amount?: number
    reservation_updates?: { reservation_id: number; coach_id: number | null }[]
    booking_updates?: { booking_id: number; date: string; start_time: string; end_time: string }[]
  }
): Promise<ActionResp> {
  const res = (await adminApi.put(`/orders/${id}/`, payload)) as unknown as ActionResp
  return res
}

export interface ExpiredOrderRecovery {
  legacy: boolean
  already_restored?: boolean
  audit_id?: number
  quote_token?: string
  payment_status: PaymentStatus
  receipt_base: number | null
  payable: OrderSettlement
  courses: {
    reservation_id: number
    original_coach_name: string | null
    coach_retained: boolean
    reason_codes: string[]
    lessons: { id: number; date: string; start_time: string; end_time: string; started: boolean }[]
  }[]
  capacity: {
    kind: 'private' | 'shared'; label: string; date: string; start_time: string; end_time: string
    occupied: number; added: number; limit: number; after_status?: 'ready' | 'collecting'
  }[]
  redemption: { points_delta: number; rewards_delta: number }
}

export async function previewExpiredOrderRecovery(id: number) {
  const response = await adminApi.get(`/orders/${id}/restore-expired/`) as unknown as { data: ExpiredOrderRecovery }
  return response.data
}

export async function confirmExpiredOrderRecovery(id: number, token: string, legacyVerified: boolean) {
  const response = await adminApi.post(`/orders/${id}/restore-expired/`, {
    quote_token: token, legacy_verified: legacyVerified,
  }) as unknown as { data: ExpiredOrderRecovery }
  return response.data
}

export async function setOrderSchedulingLock(orderId: number, reservationId: number, locked: boolean) {
  return await adminApi.put(`/orders/${orderId}/reservations/${reservationId}/scheduling-lock/`, { locked }) as unknown as ActionResp
}

export async function rejectOrderTransferReport(orderId: number, paymentId: number) {
  return await adminApi.post(`/orders/${orderId}/payments/${paymentId}/reject-transfer-report/`) as unknown as ActionResp
}

import type { ForeignPaymentCurrency, PaymentCurrency } from '../../utils/settlementPreview'

export interface OrderAmendmentCourse {
  booking_id: number | null; template_id: number; date: string; start_time: string; end_time: string
}
export interface OrderAmendmentItem {
  reservation_id: number
  resort_id?: number
  reprice_resort?: boolean
  /** Required when the destination belongs to another campus. */
  cross_campus?: OrderAmendmentCrossCampus
  negotiated_difference?: { amount: number; reason: string }
  number_of_people?: number
  language?: 'zh' | 'en' | 'yue'
  equipment?: 'rentWithoutyourself' | 'ownWithoutAssistance' | 'assistDuringCourse' | 'purchaseAssistanceTime' | null
  equipment_assistance_time_slot_id?: number | null
  is_preferred_coach?: boolean; preferred_coach_id?: number | null
  reprice_coach_fee?: boolean
  replacement_coach_id?: number
  discount_amount?: number
  retained_member_ids?: number[]
  ability_level_counts?: Record<string, number>
  courses: OrderAmendmentCourse[]
  removed_booking_ids?: number[]
  original_coach_fee?: { amount: number; reason: string }
}
export interface OrderAmendmentBreakdown {
  currency: PaymentCurrency
  rows: { key: string; label: string; previous: number | null; new: number | null; difference: number | null; note?: string }[]
  previous_total: number; new_total: number; difference: number
  paid: boolean
  coach_fee_unrecorded: boolean
}
export interface OrderAmendmentResortChange {
  previous_id: number; previous_name: string; new_id: number; new_name: string; reprice: boolean
  standard_amount: number; standard_difference: number
  coach_id: number | null; coach_name: string
  previous_campus_name?: string; new_campus_name?: string; dropped_designated_coach?: string
  cross_campus?: {
    source_campus_id: number; source_campus_name: string; target_campus_id: number; target_campus_name: string
    price_mode: 'recalculate' | 'original' | 'manual'; booking_campus: 'target' | 'source'; manual_amount: number | null
  }
  vehicle: {
    review_required: boolean; target_needs_vehicle: boolean
    shared_occupancy: number
    trips: { id: number; resort_id: number | null; status: string; purpose: string; start: string; end: string }[]
  }
}
export interface OrderAmendmentQuote {
  settlement?: AmendmentSettlement
  preserved_balances?: PreservedAmendmentBalance[]
  closure_warnings?: string[]
  payment_review_required?: boolean
  negotiated_difference?: Pick<NegotiatedResortDetails, 'system_amount' | 'amount'>
  breakdown?: OrderAmendmentBreakdown
  balance_amount?: number
  previous_total: number; new_total: number; difference_amount: number
  status: 'preview_only'; notice: string; quote_token: string
  items: {
    reservation_id: number; number_of_people: number; language: string; equipment: string | null
    is_preferred_coach: boolean; preferred_coach_id: number | null
    courses: (OrderAmendmentCourse & { template_name: string })[]
    /** null: split from a supplemented fee, hidden without the payment permission. */
    course_fee: number | null; coach_fee: number | null; language_fee: number; equipment_fee: number; discount_amount: number
    addon_fee: number | null
    resort_change: OrderAmendmentResortChange | null
    coach_availability?: { message: string; blocked: boolean; candidates: { id: number; name: string }[]; selected_coach_id?: number } | null
    previous_amount: number; new_amount: number; price_basis_changed: boolean
    price_mode: 'standard' | 'preserve' | 'coach_fee' | 'addon_fees' | 'manual'
    keeps_agreed_price?: boolean
    coach_fee_known?: boolean
    price_note?: string
    coach_fee_change: { previous_fee: number; new_fee: number; difference_amount: number } | null
    participant_review_required: boolean; discount_changed: boolean
    waiver_resign_count: number; insurance_recheck_count: number
    retained_member_ids: number[] | null; ability_level_counts: Record<string, number> | null
  }[]
}
// This endpoint only previews; it never updates an order or initiates payment.
export async function previewOrderAmendment(orderId: number, changes: OrderAmendmentItem[]): Promise<OrderAmendmentQuote> {
  const result = await adminApi.post(`/orders/${orderId}/amendment-quote/`, { changes }) as unknown as { data: OrderAmendmentQuote }
  return result.data
}

export interface OrderAmendmentConfirmation {
  changes: OrderAmendmentItem[]
  quote_token: string
  request_key: string
  reason: string
  confirmed: boolean
  reschedule?: boolean
  resort_operations_reviewed?: boolean
}
interface OrderAmendmentTemplateCategory {
  course_category_id?: number | null
  course_category_name?: string
}
interface OrderAmendmentResortSettings {
  templates: (OrderAmendmentTemplateCategory & {
    id: number; name: string; is_active: boolean; duration_hours: number; course_type_id: number; course_type_name: string
    minimum_group_size: number; max_capacity: number; sessions: { start_time: string; end_time: string }[]
  })[]
  coaches: { id: number; name: string; customer_selectable: boolean; unavailable?: boolean }[]
  equipment_slots: { id: number; name: string }[]
}
export interface OrderAmendmentCrossCampus {
  campus_id: number
  price_mode: 'recalculate' | 'original' | 'manual'
  booking_campus: 'target' | 'source'
  manual_amount?: number
  manual_reason?: string
}
export interface OrderAmendmentEditorItem extends OrderAmendmentItem, OrderAmendmentResortSettings {
  addon_fee: number | null
  coach_fee_known: boolean
  recorded_course_and_coach_fee?: number
  recorded_lesson_coach_fee?: number
  courses: (OrderAmendmentCourse & OrderAmendmentTemplateCategory & {
    booking_id: number; can_remove: boolean; template_name?: string; template_duration_hours?: number | null
  })[]
  resort: string; course_type: string; course_type_id: number | null; blocked_reason: string
  resort_options: (OrderAmendmentResortSettings & { id: number; name: string })[]
  /** Only returned to staff who may edit orders on both campuses. */
  cross_campus_options?: (OrderAmendmentResortSettings & { id: number; name: string; campus_id: number; campus_name: string })[]
  campus_name?: string
  resort_blocked_reason: string
  members: { id: number; name: string }[]
}
type OrderAmendmentOptions = {
  items: OrderAmendmentEditorItem[]; negotiated_difference_available?: boolean; original_coach_fee_available?: boolean
}
/** Server-priced increase for one change at a time. null means only a preview can tell. */
export interface OrderAmendmentOptionPrices {
  currency: PaymentCurrency
  equipment: number | null
  /** The default draft, without the separate designation difference. */
  coaches: Record<string, number | null>
  coach_reprice: Record<string, number | null>
  /** The amount applies only to the returned time selection. */
  templates: Record<string, Record<string, { amount: number; start_time: string; end_time: string } | null>>
}
export async function fetchOrderAmendmentOptionPrices(orderId: number, reservationId: number): Promise<OrderAmendmentOptionPrices> {
  const result = await adminApi.get(`/orders/${orderId}/amendment-option-prices/`, {
    params: { reservation_id: reservationId },
  }) as unknown as { data: OrderAmendmentOptionPrices }
  return result.data
}
export async function fetchOrderAmendmentOptions(orderId: number): Promise<OrderAmendmentOptions> {
  const result = await adminApi.get(`/orders/${orderId}/amendment-options/`) as unknown as { data: OrderAmendmentOptions }
  return result.data
}
export interface OrderAmendmentResult {
  settlement?: AmendmentSettlement
  adjustment_details?: OrderAdjustmentDetails
  preserved_balances?: PreservedAmendmentBalance[]
  resort_changes?: OrderAmendmentResortChange[]
  id: number; version: number; previous_total: number; new_total: number
  difference_amount: number; balance_amount: number
  status: 'included_in_order' | 'no_difference' | 'topup_due' | 'topup_reported' | 'refund_account_due' | 'refund_due' | 'settled' | 'superseded' | 'cancelled'
  participant_changes: Record<string, { retained_ids: number[]; archived_ids: number[]; created_ids: number[] }>
  bank_snapshot: Record<string, string>
  duplicate: boolean; notification_status: string; notice: string
  notification?: {in_app:string;email:string;local_test:boolean}
}
export interface PreservedAmendmentBalance {
  amount: number
  currency: PaymentCurrency
}
// The caller keeps the same request_key for retries; this does not collect or refund money.
export async function confirmOrderAmendment(orderId: number, payload: OrderAmendmentConfirmation): Promise<OrderAmendmentResult> {
  const result = await adminApi.post(`/orders/${orderId}/amendment-confirm/`, payload) as unknown as { data: OrderAmendmentResult }
  return result.data
}

export type PartialCancellationQuote = PartialCancellationDetails & { quote_token: string }
type PartialCancellationInput = { reservation_id: number; refund_amount?: number }

export async function previewPartialCancellation(orderId: number, payload: PartialCancellationInput): Promise<PartialCancellationQuote> {
  const result = await adminApi.post(`/orders/${orderId}/partial-cancellation-quote/`, payload) as unknown as { data: PartialCancellationQuote }
  return result.data
}

export async function confirmPartialCancellation(orderId: number, payload: PartialCancellationInput & {
  quote_token: string; request_key: string; reason: string
}): Promise<OrderAmendmentResult> {
  const result = await adminApi.post(`/orders/${orderId}/partial-cancellation-confirm/`, payload) as unknown as { data: OrderAmendmentResult }
  return result.data
}

export interface AmendmentSettlement {
  currency:ForeignPaymentCurrency;base_currency:'TWD';rate:string;locked_at?:string|null
  previous_total:number;new_total:number;difference_amount:number;balance_amount:number
}
export interface AmendmentBalance {
  settlement?: AmendmentSettlement
  is_resort_negotiated?: boolean
  adjustment_details?: OrderAdjustmentDetails & { reason: string }
  id: number; version: number; previous_total: number; new_total: number; difference_amount: number; balance_amount: number
  status: OrderAmendmentResult['status']; updated_at: string; settled_at: string | null
  bank_snapshot: Record<string,string>; refund_bank: Record<string,string>; topup_reference: string; review_message: string
  notification?: {in_app:string;email:string;local_test:boolean}
  refund_action?: AmendmentRefundAction | null
  topup_notified?: boolean
  events: { action: string; previous_status: string; status: string; note: string; reference: string; external_reference?: string;
    settlement?: {currency: PaymentCurrency; amount: number} | null; created_at: string; actor: string }[]
}
export interface AmendmentBalanceAction {
  currency?:PaymentCurrency;expected_amount?:number
  amendment_id: number; expected_updated_at: string; request_key: string
  action: 'confirm_topup' | 'reject_topup' | 'confirm_refund' | 'waive_topup'; note: string; confirmed?: boolean
}
export async function fetchAmendmentBalances(orderId:number):Promise<{items:AmendmentBalance[]}> {
  const result=await adminApi.get(`/orders/${orderId}/amendment-balances/`) as unknown as {data:{items:AmendmentBalance[]}}
  return result.data
}
export async function processAmendmentBalance(orderId:number,payload:AmendmentBalanceAction):Promise<{msg:string;data:AmendmentBalance}> {
  return await adminApi.post(`/orders/${orderId}/amendment-balances/`,payload) as unknown as {msg:string;data:AmendmentBalance}
}

export type AmendmentRefundAction = 'request_refund' | 'approve_refund' | 'reject_refund' | 'record_refund'
export type AmendmentWorkflowAction = AmendmentRefundAction | 'mark_topup_notified' | 'record_topup'
type AmendmentWorkflowInput = Omit<AmendmentBalanceAction, 'action' | 'currency' | 'expected_amount'> & {
  action: AmendmentWorkflowAction
  currency: PaymentCurrency
  expected_amount: number
  external_reference?: string
}

export async function fetchAmendmentTopupLink(orderId: number, amendmentId: number) {
  const result = await adminApi.get(`/orders/${orderId}/amendment-workflow/`, {
    params: { amendment_id: amendmentId },
  }) as unknown as { data: { path: string } }
  return result.data.path
}

export async function processAmendmentWorkflow(orderId: number, payload: AmendmentWorkflowInput) {
  return await adminApi.post(`/orders/${orderId}/amendment-workflow/`, payload) as unknown as { data: AmendmentBalance }
}
export async function completeOrderCourse(orderId: number, reservationId: number): Promise<{ code: number; msg: string }> {
  return await adminApi.post(`/orders/${orderId}/complete-course/`, { reservation_id: reservationId }) as unknown as ActionResp
}

export async function saveClassGroupLink(orderId: number, line_group_url: string): Promise<ActionResp> {
  return await adminApi.post(`/orders/${orderId}/class-group-link/`, { line_group_url }) as unknown as ActionResp
}

export async function saveClassGroupQR(orderId: number, file: File | null, onProgress: (percent: number) => void): Promise<{ msg: string; data: { line_group_qr_url: string } }> {
  if (!file) return await adminApi.delete(`/orders/${orderId}/class-group-qr/`) as any
  const form = new FormData(); form.append('file', file)
  return await adminApi.post(`/orders/${orderId}/class-group-qr/`, form, {
    headers: { 'Content-Type': 'multipart/form-data' },
    onUploadProgress: event => onProgress(event.total ? Math.min(99, Math.round(event.loaded * 100 / event.total)) : 0),
  }) as any
}

export interface CancellationSettlement { currency:ForeignPaymentCurrency;base_currency:'TWD';rate:string;locked_at?:string|null;original_amount:number;refund_amount:number|null;actual_received_amount?:number;cash_review?:{accounting_mode:'original_receipt_ratio';actual_received_amount:number;refund_amount:number;actual_received_base_amount:number;refund_base_amount:number} }
export type CancellationMode = 'direct' | 'refund' | 'reconcile'
export interface RefundPreview { cancellation_mode: CancellationMode; settlement?:CancellationSettlement;original_amount: number; days_before: number; course_started?: boolean; refund_percent: number; handling_fee_percent: number; refund_amount: number | null; requires_cash_review:boolean; has_settled_resort_negotiations?: boolean; available_rules: { days_before: number; refund_percent: number }[] }
export async function previewOrderRefund(id: number): Promise<RefundPreview> {
  const res = await adminApi.get(`/orders/${id}/refund-preview/`) as any
  return res.data
}

export async function requestOrderCancellation(id: number, payload: { cancellation_mode: 'direct' | 'refund'; reason: string; reason_note?: string; refund_bank?: { bank_name: string; account_number: string; account_holder: string;overseas_details?:string }; selected_rule_days_before?: number; manual_refund_amount?: number;currency?:ForeignPaymentCurrency;expected_refund_amount?:number|null }): Promise<ActionResp> {
  return await adminApi.post(`/orders/${id}/cancel/`, payload) as unknown as ActionResp
}

export interface CancellationCashReview { actual_received_amount:number;refund_amount:number;cash_review_note:string;confirmed_received:boolean }
export type CancellationReviewPayload=Partial<CancellationCashReview>&{currency?:ForeignPaymentCurrency;expected_refund_amount?:number|null;confirmed_refund?:boolean;actual_received_currency_amount?:number;refund_currency_amount?:number}
export async function processOrderCancellation(cancellationId: number, status: 'approved' | 'rejected' | 'refunded', review?:CancellationReviewPayload): Promise<void> {
  await adminApi.post(`/cancellations/${cancellationId}/process/`, { status, ...review })
}

export async function exportOrders(params: {
  date_basis: 'created' | 'lesson'; start: string; end: string; sort: 'asc' | 'desc'
  search?: string; status?: string; payment_status?: string; include_test?: '1'
}): Promise<Blob> {
  return await adminApi.get('/orders/export/', { params, responseType: 'blob' }) as unknown as Blob
}

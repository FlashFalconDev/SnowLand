/**
 * 訂單管理 API
 */
import adminApi from './axios'
import type { CompletionEvidenceMode } from './operations'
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
  course_template_name?: string | null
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
  course_type_id?: number | null
  course_category_id: number | null
  course_category_name: string | null
  course_template_id?: number | null
  course_template?: string
  ability_level: string
  preferred_coach_id: number | null
  preferred_coach: string | null
  is_preferred_coach: boolean
  customer_notice_waiting?: boolean
  split_coach_substitution?: {
    allowed: boolean; reason: string; is_substitute: boolean; reservation_ids?: number[]; can_keep_coach?: boolean;
    original_designated_coach_id?: number | null; original_designated_coach_name?: string | null;
  }
  can_restore_designated_coach?: boolean
  import_designation?: { coach_id: number | null; coach_name: string | null; reasons: Record<string, string> }
  scheduling_locked?: boolean
  requires_support_confirmation?: boolean
  shared_course_class_id?: number | null
  shared_class_status?: 'collecting' | 'ready' | 'cancelled' | null
  language: string
  equipment?: string | null
  equipment_assistance_time_label?: string
  number_of_people: number
  status: ReservationStatus
  total_fee: number
  discount_code?: string
  candidate_status?: 'ok' | 'error'
  available_coaches?: OrderAvailableCoach[] | null
  unavailable_coaches?: OrderUnavailableCoach[] | null
  designated_coach_check?: {
    status: 'ok' | 'error'
    coach_name?: string
    reason_codes?: string[]
    reason_details?: { code: string; message: string }[]
  }
  bookings: OrderBooking[]
  completion_available_at?: string | null
  completion_evidence_mode?: CompletionEvidenceMode | null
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

type OrderAdjustmentDetails = WaiverDetails | NegotiatedResortDetails | (PartialCancellationDetails & {
  approved_by: string
  approved_at: string
  retained_cancellation_amount: number
})

export interface OrderRevisionSnapshot {
  order_number?: string
  original_equipment_coverages?: Pick<OriginalEquipmentCoverage, 'booking_id' | 'reference' | 'reason'>[]
  coach_substitution?: {
    original_designated_coach_name: string | null
    previous_coach_name: string
    replacement_coach_name: string
    reason: string
    actor_id: number
    actor_name?: string | null
  }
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
  /** 補登的客人實際下單時間（ISO）；沒補為 null。 */
  original_ordered_at?: string | null
  order_number?: string
  campus?: number | null
  campus_code?: string
  campus_name?: string
  marketing_source?: string
  marketing_source_detail?: string
  marketing_source_override?: string | null
  marketing_source_options?: string[]
  referral?: OrderReferrer
  referral_access_notice?: string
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
  discount_code?: string
  status?: string
  payment_status?: string
  balance_status?: string
  /** 只列出有「人工排定（非客人指定）」堂次的訂單（伺服器端篩選）。 */
  manual_non_designated?: boolean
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
  if (query.discount_code) params.discount_code = query.discount_code
  if (query.status) params.status = query.status
  if (query.payment_status) params.payment_status = query.payment_status
  if (query.balance_status) params.balance_status = query.balance_status
  if (query.date_basis) params.date_basis = query.date_basis
  if (query.start) params.start = query.start
  if (query.end) params.end = query.end
  if (query.unassigned_coach) params.unassigned_coach = query.unassigned_coach
  if (query.manual_non_designated) params.manual_non_designated = '1'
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
    substitution_version?: number
    notify_customer?: boolean
    notify_coach?: boolean
    reservation_updates?: {
      reservation_id: number
      coach_id: number | null
      substitution?: { expected_coach_id: number; reason: string }
    }[]
    booking_updates?: { booking_id: number; date: string; start_time: string; end_time: string }[]
  }
): Promise<ActionResp> {
  const res = (await adminApi.put(`/orders/${id}/`, payload)) as unknown as ActionResp
  return res
}

export async function restoreOrderDesignatedCoach(id: number, reservationId: number, coachId: number, allCampuses = false) {
  return await adminApi.post(
    `/orders/${id}/reservations/${reservationId}/restore-designated-coach/`, { coach_id: coachId },
    allCampuses ? { headers: { 'X-Campus-ID': 'all' } } : undefined,
  ) as unknown as { code: number; msg: string; data: Order }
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

export type BulkRescheduleOutcome = 'rescheduled' | 'kept' | 'skipped'
export type BulkRescheduleReason =
  | 'not_found' | 'no_manual_lessons' | 'customer_designated' | 'locked' | 'started' | 'shared_class'
  | 'photography' | 'resort_auto_off' | 'import_unpaid' | 'import_manual_kept' | 'manual_kept' | 'not_eligible' | 'no_coach' | 'error'

export interface BulkRescheduleCoach { id: number; name: string }

export interface BulkRescheduleReservationResult {
  reservation_id: number
  outcome: BulkRescheduleOutcome
  reason_code: BulkRescheduleReason | null
  message: string
  previous_coach: BulkRescheduleCoach | null
  coach: BulkRescheduleCoach | null
}

export interface BulkRescheduleOrderResult {
  order_id: number
  order_number: string | null
  outcome: BulkRescheduleOutcome
  reason_code: BulkRescheduleReason | null
  message: string
  reservations: BulkRescheduleReservationResult[]
}

/** 依目前篩選全選時送給後端的條件（與訂單列表同一組）。 */
export interface BulkRescheduleFilters {
  search?: string
  discount_code?: string
  status?: string
  payment_status?: string
  manual_non_designated?: '1'
  include_test?: '1'
  date_basis?: string
  start?: string
  end?: string
  unassigned_coach?: string
}
export interface BulkRescheduleCursor { date: string; id: number }
/** 勾選的訂單，或「依目前篩選全選」（由後端依上課日期從早到晚每批最多 50 張）。 */
export type BulkRescheduleSelection =
  | { kind: 'ids'; ids: number[]; keepManual?: boolean }  // keepManual：從「依篩選全選」結果重試，後台手動排定一律不放掉
  | { kind: 'filters'; filters: BulkRescheduleFilters; after: BulkRescheduleCursor | null }

export interface BulkRescheduleBatchInfo {
  mode: 'order_ids' | 'filters'
  order_ids: number[]
  total_matching: number
  remaining: number
  has_more: boolean
  next_after: BulkRescheduleCursor | null
}

export interface BulkReschedulePreviewLesson { date: string; start_time: string; end_time: string }
export interface BulkReschedulePreviewReservation {
  reservation_id: number
  action: 'release' | 'schedule' | 'skip'
  reason_code: BulkRescheduleReason | null
  message: string
  coach: BulkRescheduleCoach | null
  status: string
  lessons: BulkReschedulePreviewLesson[]
}
export interface BulkReschedulePreviewOrder {
  order_id: number
  order_number: string | null
  message: string | null
  reservations: BulkReschedulePreviewReservation[]
}
export interface BulkReschedulePreview extends BulkRescheduleBatchInfo {
  release_import_manual: boolean
  orders: BulkReschedulePreviewOrder[]
  summary: { orders: number; release: number; schedule: number; skip: number; orders_with_work: number }
}

export interface BulkRescheduleResponse extends Partial<BulkRescheduleBatchInfo> {
  summary: Record<BulkRescheduleOutcome, number>
  results: BulkRescheduleOrderResult[]
}

function bulkRescheduleBody(selection: BulkRescheduleSelection, releaseImportManual: boolean) {
  return {
    ...(selection.kind === 'ids'
      ? { order_ids: selection.ids, ...(selection.keepManual ? { keep_manual: true } : {}) } : { filters: selection.filters, after: selection.after }),
    release_import_manual: releaseImportManual,
  }
}

/** 預覽：只讀，不排課；回傳這一批會動哪些單、哪些堂次。 */
export async function previewBulkReschedule(selection: BulkRescheduleSelection, releaseImportManual: boolean): Promise<BulkReschedulePreview> {
  const response = await adminApi.post('/orders/bulk-reschedule/preview/', bulkRescheduleBody(selection, releaseImportManual)) as unknown as { data: BulkReschedulePreview }
  return response.data
}

/**
 * 批次改回自動排課（人工排定放掉重排；不指定且沒有教練的待排課堂次直接重排）。排不出來會保留原狀。單次最多 50 張。
 * 依篩選全選時必須帶預覽回傳的 order_ids；批次內容有變會回 409，要求重新預覽。
 */
export async function bulkRescheduleOrders(
  selection: BulkRescheduleSelection, releaseImportManual = false, expectedOrderIds?: number[],
): Promise<BulkRescheduleResponse> {
  // 每張訂單各跑一次排課，50 張可能超過預設 15 秒；只放寬這個請求的等待時間，不重送。
  const response = await adminApi.post('/orders/bulk-reschedule/', {
    ...bulkRescheduleBody(selection, releaseImportManual),
    ...(expectedOrderIds ? { expected_order_ids: expectedOrderIds } : {}),
  }, { timeout: 180000 }) as unknown as { data: BulkRescheduleResponse }
  return response.data
}

export async function setOrderSchedulingLock(orderId: number, reservationId: number, locked: boolean) {
  return await adminApi.put(`/orders/${orderId}/reservations/${reservationId}/scheduling-lock/`, { locked }) as unknown as ActionResp
}

export type GroupMergeMode = 'merge' | 'same_coach'
export interface GroupMergeTarget {
  id: number; label: string; eligible: boolean; reason: string; coach: string
  same_coach_eligible?: boolean; same_coach_reason?: string
  reconcile_required?: boolean
}
export interface GroupMemberPair {
  source_member_id: number; target_member_id: number
}
export interface GroupMemberReview {
  id: number; name: string; insurance_status: string; insurance_completed: boolean; waiver_completed: boolean
}
export interface GroupMemberReconcilePreview {
  token: string
  groups: { reservation_id: number; dates: string[]; members: GroupMemberReview[] }[]
  pairs: (GroupMemberPair & { evidence_kind: string })[]
}
export interface GroupMemberOrigin {
  selected_source?: { origin_id: number; booking_id: number; date: string; reservation_id: number; member_id: number }
  booking_id: number; date: string; logical_member_id: number; original_member_id: number
  original_reservation_id: number; version: number; evidence_kind: string; actor_id: number | null; archived: boolean
  insurance_status: string; insurance_completed: boolean; insurance_premium_amount: string | null
  insurance_requires_update: boolean
  insurance_premium_currency: string; waiver_completed: boolean; waiver_resign_required: boolean
  ledger_count: number; signature_count: number; document_history_count: number; evaluation_count: number
}
export interface GroupMergeResult {
  order_id: number; source_reservation_id: number; target_reservation_id: number
  moved_bookings?: number; order_total: number; booking_count?: number; coach_id: number | null
}

/** 併入同組：只在員工點開視窗時查一次，列出同訂單內各目標與不能併的原因。 */
export async function fetchGroupMergeTargets(orderId: number, sourceReservationId: number): Promise<GroupMergeTarget[]> {
  const res = await adminApi.get(`/orders/${orderId}/group-merge/`, { params: { source: sourceReservationId } }) as unknown as { data: { targets: GroupMergeTarget[] } }
  return res.data.targets
}

export async function mergeOrderGroups(orderId: number, sourceReservationId: number, targetReservationId: number, mode: GroupMergeMode = 'merge') {
  return await adminApi.post(`/orders/${orderId}/group-merge/`, {
    source_reservation_id: sourceReservationId, target_reservation_id: targetReservationId, mode,
  }) as unknown as ActionResp & { data: GroupMergeResult }
}

export async function previewGroupMemberReconciliation(orderId: number, sourceId: number, targetId: number) {
  const res = await adminApi.get(`/orders/${orderId}/group-merge/`, { params: { source: sourceId, reconcile_target: targetId } }) as unknown as { data: GroupMemberReconcilePreview }
  return res.data
}

export async function confirmGroupMemberReconciliation(orderId: number, sourceId: number, targetId: number, token: string, pairs: GroupMemberPair[]) {
  return await adminApi.post(`/orders/${orderId}/group-merge/`, {
    source_reservation_id: sourceId, target_reservation_id: targetId, mode: 'reconcile', preview_token: token, pairs,
  }) as unknown as ActionResp & { data: GroupMergeResult }
}

export async function fetchGroupMemberOrigins(orderId: number, reservationId: number) {
  const res = await adminApi.get(`/orders/${orderId}/group-merge/`, { params: { origins: reservationId } }) as unknown as { data: { origins: GroupMemberOrigin[] } }
  return res.data.origins
}

export async function rejectOrderTransferReport(orderId: number, paymentId: number) {
  return await adminApi.post(`/orders/${orderId}/payments/${paymentId}/reject-transfer-report/`) as unknown as ActionResp
}

import type { ForeignPaymentCurrency, PaymentCurrency } from '../../utils/settlementPreview'

export interface OrderAmendmentCourse {
  booking_id: number | null; template_id: number; date: string; start_time: string; end_time: string
  source_origin_ids?: number[]
  coach_fee_override?: { mode: 'inherit' | 'charge' | 'waive'; reason?: string }
}
export interface OriginalCoachFeeInput {
  amount: number
  reason: string
}
export interface OriginalCoachFeeSplit extends OriginalCoachFeeInput {
  reservation_id: number
  course_fee: number
  lessons: { booking_id: number; course_fee: number; coach_fee: number }[]
}
export interface OriginalEquipmentCoverage {
  booking_id: number
  slot_id: number
  reference: string
  reason: string
}
export interface OrderAmendmentItem {
  reservation_id: number
  resort_id?: number
  reprice_resort?: boolean
  negotiated_difference?: { amount: number; reason: string }
  number_of_people?: number
  language?: 'zh' | 'en' | 'yue'
  equipment?: 'rentWithoutyourself' | 'ownWithoutAssistance' | 'assistDuringCourse' | 'purchaseAssistanceTime' | null
  equipment_assistance_time_slot_id?: number | null
  is_preferred_coach?: boolean; preferred_coach_id?: number | null
  reprice_coach_fee?: boolean
  charge_original_zero_coach_fee?: boolean
  original_coach_fee?: OriginalCoachFeeInput
  original_equipment_coverage?: OriginalEquipmentCoverage
  replacement_coach_id?: number
  discount_amount?: number
  retained_member_ids?: number[]
  ability_level_counts?: Record<string, number>
  courses: OrderAmendmentCourse[]
  removed_booking_ids?: number[]
  lesson_source_token?: string
}
export interface OrderAmendmentBreakdown {
  currency: PaymentCurrency
  rows: { key: string; label: string; previous: number | null; new: number | null; difference: number | null; note?: string }[]
  previous_total: number; new_total: number; difference: number
  paid: boolean
  coach_fee_unrecorded: boolean
  /** What confirmation saves, in the order currency, with older unsettled differences merged in. */
  balance: { amount: number; currency: PaymentCurrency; status: string; includes_prior: boolean }
}
export interface OrderAmendmentResortChange {
  previous_id: number; previous_name: string; new_id: number; new_name: string; reprice: boolean
  standard_amount: number; standard_difference: number
  coach_id: number | null; coach_name: string
  vehicle: {
    review_required: boolean; target_needs_vehicle: boolean
    shared_occupancy: number
    trips: { id: number; resort_id: number | null; status: string; purpose: string; start: string; end: string }[]
  }
}
export interface OrderAmendmentCoachConflict {
  lesson_number: number
  date: string
  start_time: string
  end_time: string
  reason_codes: string[]
}

export interface OrderAmendmentQuote {
  settlement?: AmendmentSettlement
  preserved_balances?: PreservedAmendmentBalance[]
  closure_warnings?: string[]
  discount_date_warnings?: {
    reservation_id: number; codes: string[]; discount_amount: number; code_discount_amount?: number | null
  }[]
  payment_review_required?: boolean
  negotiated_difference?: Pick<NegotiatedResortDetails, 'system_amount' | 'amount'>
  breakdown?: OrderAmendmentBreakdown
  balance_amount?: number
  previous_total: number; new_total: number; difference_amount: number
  status: 'preview_only'; notice: string; quote_token: string | null
  items: {
    reservation_id: number; number_of_people: number; language: string; equipment: string | null
    is_preferred_coach: boolean; preferred_coach_id: number | null
    courses: (OrderAmendmentCourse & { template_name: string; fee_snapshot?: { coach?: number } | null })[]
    course_fee: number; coach_fee: number; language_fee: number; equipment_fee: number; discount_amount: number
    addon_fee: number | null; addon_already_included?: boolean
    resort_change: OrderAmendmentResortChange | null
    coach_availability?: { message: string; blocked: boolean; candidates: { id: number; name: string }[]; selected_coach_id?: number; coach_conflicts?: OrderAmendmentCoachConflict[] } | null
    previous_amount: number; new_amount: number; price_basis_changed: boolean
    price_mode: 'standard' | 'preserve' | 'coach_fee' | 'addon_fees'
    coach_fee_change: { previous_fee: number; new_fee: number; difference_amount: number } | null
    original_coach_fee?: OriginalCoachFeeSplit
    original_equipment_coverage?: OriginalEquipmentCoverage & { reservation_id: number; addon_fee: number }
    fee_review_blocker?: string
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
  notify_customer?: boolean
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
  coaches: {
    id: number; name: string; customer_selectable: boolean
    employment_start: string | null; employment_end: string | null
  }[]
  equipment_slots: { id: number; name: string }[]
}
export interface OrderAmendmentEditorItem extends OrderAmendmentItem, OrderAmendmentResortSettings {
  addon_fee: number | null
  original_equipment_coverage_option?: { blocked_reason: string }
  coach_fee_known: boolean
  equipment_purchase_locked?: boolean
  can_charge_original_zero_coach_fee?: boolean
  waived_coach_fee_template_ids?: number[]
  courses: (OrderAmendmentCourse & OrderAmendmentTemplateCategory & {
    booking_id: number; can_remove: boolean; template_name?: string; template_duration_hours?: number | null
    recorded_coach_fee?: number | null
    coach_fee_decision?: { mode: 'charge' | 'waive'; source: string; reason: string } | null
  })[]
  resort: string; course_type: string; course_type_id: number | null; blocked_reason: string
  resort_options: (OrderAmendmentResortSettings & { id: number; name: string })[]
  resort_blocked_reason: string
  members: { id: number; name: string }[]
  lesson_sources?: {
    logical_member_id: number; name: string
    options: {
      id: number; date: string; booking_id: number; original_reservation_id: number
      original_member_id: number; name: string; masked_number: string; evidence_kind: string
    }[]
  }[]
  lesson_source_error?: string
}
type OrderAmendmentOptions = {
  items: OrderAmendmentEditorItem[]
  negotiated_difference_available?: boolean
  lesson_coach_fee_enabled?: boolean
  split_purchase_blocked_reason?: string
}
/** Server-priced increase for one change at a time. null means only a preview can tell. */
export interface OrderAmendmentOptionPrices {
  currency: PaymentCurrency
  equipment: number | null
  /** The default draft, without the separate designation difference. */
  coaches: Record<string, number | null>
  /** Only the coach asked for, and only after the user ticks the designation difference. */
  coach_reprice: Record<string, number | null>
  /** The amount applies only to the returned time selection. */
  templates: Record<string, Record<string, { amount: number; start_time: string; end_time: string } | null>>
}
export type OrderAmendmentPriceField = 'equipment' | 'coaches' | 'templates' | 'coach_reprice'
/** One menu per request, asked only when the user opens it. Templates are priced per lesson. */
export async function fetchOrderAmendmentOptionPrices(
  orderId: number, reservationId: number, field: OrderAmendmentPriceField, bookingId?: number, coachId?: number,
): Promise<OrderAmendmentOptionPrices> {
  const result = await adminApi.get(`/orders/${orderId}/amendment-option-prices/`, {
    params: { reservation_id: reservationId, field, ...(bookingId ? { booking_id: bookingId } : {}), ...(coachId ? { coach_id: coachId } : {}) },
  }) as unknown as { data: OrderAmendmentOptionPrices }
  return result.data
}
export async function fetchOrderAmendmentOptions(orderId: number): Promise<OrderAmendmentOptions> {
  const result = await adminApi.get(`/orders/${orderId}/amendment-options/`) as unknown as { data: OrderAmendmentOptions }
  return result.data
}
export interface OrderAmendmentResult {
  order?: Order
  original_coach_fee_backfills?: OriginalCoachFeeSplit[]
  original_equipment_coverages?: (OriginalEquipmentCoverage & { reservation_id: number; addon_fee: number })[]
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
  quote_token: string; request_key: string; reason: string; notify_customer?: boolean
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
  send_customer_email?: boolean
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
type AmendmentWorkflowInput = Omit<AmendmentBalanceAction, 'action' | 'currency' | 'expected_amount' | 'send_customer_email'> & {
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

export interface CompletedResortOption { id: number; name: string; campus_names?: string[] }
export interface CorrectedResortResp { code: number; msg: string; data: { reservation_id: number; resort: { id: number; name: string } } }
export interface CompletedResortOptions { resorts: CompletedResortOption[]; blocked_reason?: string }
export async function fetchCompletedResortOptions(orderId: number, reservationId: number): Promise<CompletedResortOptions> {
  const result = await adminApi.get(`/orders/${orderId}/correct-course-resort/`, {
    params: { reservation_id: reservationId },
  }) as unknown as { data: CompletedResortOptions }
  return result.data
}
export async function correctCompletedCourseResort(
  orderId: number, input: { reservation_id: number; resort_id: number; reason: string },
): Promise<CorrectedResortResp> {
  return await adminApi.post(`/orders/${orderId}/correct-course-resort/`, input) as unknown as CorrectedResortResp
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
  search?: string; status?: string; payment_status?: string; include_test?: '1'; export?: 'xlsx'
}): Promise<Blob> {
  return await adminApi.get('/orders/export/', { params, responseType: 'blob' }) as unknown as Blob
}

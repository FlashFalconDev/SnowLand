import adminApi from './axios'
import type { CartItem } from '@/types/booking'
import type { SkillEntries, SkillSnapshot } from './assessment'

interface ListResponse<T> { data?: { list?: T[] } }
interface DetailResponse<T> { data: T }

export interface NotificationTemplate {
  id: number; campus: number | null; name: string; event: string; channel: string
  subject: string; body: string; days_before: number; repeat_interval_days: number; course_template_ids: number[]; show_order_number?: boolean; show_customer_name?: boolean; is_active: boolean; delivery_count: number
}

export interface NotificationDelivery {
  id: number; template_name: string; order_number: string; recipient: string
  channel: string; email_synced: boolean; manual: boolean; local_test: boolean; waiting_for_coach?: boolean
  scheduled_at: string; sent_at: string | null; status: string; error_message: string
}

export interface PayRule {
  id: number; coach: number; coach_name: string; course_type: number | null; course_type_name?: string; discipline: string; certification_level: string
  effective_from?: string | null
  hourly_rate: string; specified_fee: number; referral_percent: string
  assistance_hour_factor: string; supervisor_allowance: number; is_active: boolean
}

export interface PayrollCoach {
  id: number; name: string; campus_ids: number[]; can_manage: boolean
  referral_campus_ids?: number[]
}

export interface PayrollSettlement {
  version: number; base_currency: 'TWD'; base_amount: number; currency: 'TWD'|'JPY'; rate: string
  gross_amount: number; deductions: {name:string;basis:number;percent:string;amount:number}[]
  deduction_total: number; net_amount: number; base_net_amount: number; base_deduction_total: number
  vehicle_deduction_twd?: number; vehicle_deduction_amount?: number; net_after_vehicle?: number; base_net_after_vehicle?: number
  note: string; reviewed_by: number; reviewed_at: string
}
export interface PayrollStatement {
  id: number; coach: number; coach_name: string; campus: number; campus_name: string
  period_start: string; period_end: string; course_pay: number; specified_fees: number
  referral_commission: number; assistance_pay: number; supervisor_allowance: number
  adjustment: number; total_amount: number; status: string
  includes_archived_lines?: boolean
  resort_summary?: string[]
  settlement_snapshot?: Partial<PayrollSettlement>
  published_at: string | null; confirmation_deadline: string | null; review_token: string | null
  confirmed_at: string | null; confirmation_method: string
  confirmation_timezone: string
  document_snapshot: Partial<PayrollDocument>; document_digest: string; signature_file_url: string; signer_name: string; signed_at: string | null
  lines: PayrollLine[]
}

export interface PayrollLine {
  id: number; line_type: string; description: string; quantity: string; unit_amount: string; total_amount: number
  metadata?: Record<string, unknown>
  display_context?: {
    resort_name: string | null; order_number?: string | null; ordered_date?: string | null
    ordered_at?: string | null; lesson_date: string | null; service_date: string | null
    referral_completion_date?: string | null
  }
}

export interface Evaluation {
  can_edit_assessment: boolean
  is_coach_draft?: boolean
  skill_snapshot?: SkillSnapshot | null
  id: number; booking: number; member: number; member_name: string; member_nickname?: string; coach_name: string; course_date: string
  evaluation_display_name?: string | null
  order_date?: string; order_number: string; course_name: string; campus_name: string; resort_name: string
  coach_notes: string; self_assessment: Record<string, unknown>; coach_assessment: Record<string, unknown>
  learning_progress: Record<string, unknown>; trail_names: string[]; available_trails?: string[]; completed_at: string | null
  media: { id: number; media_type: 'photo' | 'video'; url: string; caption: string; is_public: boolean }[]
}

export type PendingEvaluation = Omit<Evaluation, 'id'> & { id: number | null }

export type CompletionEvidenceMode = 'legacy' | 'evidence' | 'mixed'

export interface CoachCourseCompletion {
  reservation_id: number
  order_number: string
  course_name: string
  sessions: {
    id: number; date: string; start_time: string; end_time: string
    can_save_draft: boolean; draft_blocked_reason: string
    has_private_photo?: boolean
    teaching_content?: string; completion_missing?: string[]
  }[]
  completed: boolean
  /** 沒設定切換日時不回傳，畫面維持原樣；已完課為 null。 */
  completion_evidence_mode?: CompletionEvidenceMode | null
  blocked_reason: string
  evaluations: PendingEvaluation[]
}

const coachCourseCompletionPath = '/coach/evaluations/course-completion/'

export const fetchCoachCourseCompletion = async (booking: string | null) => (
  await adminApi.get(coachCourseCompletionPath, { params: booking ? { booking } : {} }) as unknown as DetailResponse<{ list: CoachCourseCompletion[] }>
).data.list

export const confirmCoachCourseCompletion = async (reservationId: number) => (
  await adminApi.patch(coachCourseCompletionPath, { reservation_id: reservationId }) as unknown as { msg: string }
)

interface LessonContent { teaching_content: string; can_edit: boolean; evidence_required: boolean; completion_enabled?: true }
const lessonContentPath = (booking: number, coachView: boolean) => `${coachView ? '/coach' : ''}/evaluations/lesson-content/${booking}/`

export async function fetchLessonContent(booking: number, coachView: boolean) {
  return (await adminApi.get(lessonContentPath(booking, coachView)) as unknown as DetailResponse<LessonContent>).data
}

export async function saveLessonContent(booking: number, coachView: boolean, teachingContent: string) {
  return (await adminApi.patch(lessonContentPath(booking, coachView), { teaching_content: teachingContent }) as unknown as DetailResponse<LessonContent>).data
}

export interface SupplementAward {
  key: string; kind: 'specified' | 'assistance'; amount: number
}

interface PayrollCourseSupplements {
  bookings: {
    id: number; date: string; start_time: string; name: string; order_number: string; fees_only: boolean
    hourly_amount: number | null; award_options: SupplementAward[]
  }[]
  records: {
    id: number; booking_id: number; amount: number; note: string; verified_by_id: number; verified_at: string
    source_order_id: number | null; included_awards: SupplementAward[]; verified_by: string
    lesson: { date: string; start_time: string; name: string; order_number: string } | null
  }[]
}

export async function fetchCourseSupplements(statement: number) {
  return (await adminApi.get(`/payroll-statements/${statement}/course-supplements/`) as unknown as DetailResponse<PayrollCourseSupplements>).data
}

export async function verifyCourseSupplement(statement: number, data: { booking_id: number; amount: number; note: string; verified: boolean; award_keys: string[]; fees_only: boolean }) {
  return (await adminApi.post(`/payroll-statements/${statement}/course-supplements/`, data) as unknown as DetailResponse<{ id: number }>).data
}

export interface PayrollDocument { title: string; body: string; coach_name: string; campus_name: string; period_start: string; period_end: string; currency: string; total_amount: number; settlement?: Partial<PayrollSettlement>; lines: { line_type: string; description: string; quantity: string; unit_amount: string; total_amount: number }[] }
export interface PayrollDocumentSettings { title: string; body: string; is_active: boolean }
export const fetchPayrollDocumentSettings = async (): Promise<PayrollDocumentSettings> => (await adminApi.get('/payroll-statements/document-settings/') as unknown as DetailResponse<PayrollDocumentSettings>).data
export const savePayrollDocumentSettings = async (data: PayrollDocumentSettings): Promise<PayrollDocumentSettings> => (await adminApi.post('/payroll-statements/document-settings/',data) as unknown as DetailResponse<PayrollDocumentSettings>).data
export const generatePayrollDocument = async (id: number): Promise<PayrollStatement> => (await adminApi.post(`/payroll-statements/${id}/document/`) as unknown as DetailResponse<PayrollStatement>).data
export async function uploadPayrollSignature(id: number, file: File, name: string, digest: string, progress: (value:number)=>void): Promise<PayrollStatement> {
  const form = new FormData(); form.append('file',file); form.append('signer_name',name); form.append('document_digest',digest); form.append('accepted','true')
  return (await adminApi.post(`/coach/payroll/${id}/signature/`,form,{headers:{'Content-Type':'multipart/form-data'},onUploadProgress:e=>progress(e.total?Math.min(99,Math.round(e.loaded*100/e.total)):0)}) as unknown as DetailResponse<PayrollStatement>).data
}

export interface StaffBookingLink {
  id: number; campus: number; title: string; url: string; expires_at: string
  token: string
  is_active: boolean; is_available: boolean; created_by_name: string
  can_edit: boolean; cart_snapshot: CartItem[]; snapshot_version: number
  has_lesson_fee_snapshot?: boolean
  capacity_holds: {
    id: number; template_name: string; resort_name: string; date: string
    start_time: string; end_time: string; expires_at: string
  }[]
}

export interface StaffBookingGroupPrice {
  lessons: number
  course_fee: number | null
  coach_fee: number | null
  lesson_coach_fees?: { date: string; start?: string; amount: number }[]
  language_fee: number | null
  equipment_fee: number | null
  subtotal: number | null
}

// 每組新舊費用：old 來自連結原本儲存的內容，new 是伺服器目前的價格；新增的組沒有 old，移除的組沒有 new。
export interface StaffBookingPriceGroup {
  id: string | null
  resort_name: string
  course_category: string
  old: StaffBookingGroupPrice | null
  new: StaffBookingGroupPrice | null
}

export interface StaffBookingPricePreview {
  groups?: StaffBookingPriceGroup[]
  previous_subtotal: number | null
  subtotal: number
  subtotal_difference: number | null
  discount_total: number
  total: number
  previous_total: number | null
  total_difference: number | null
}

type StaffBookingLinkEdit = { cart_snapshot: CartItem[]; snapshot_version: number; hold_capacity?: boolean }

export type InsuranceProcessingStatus = 'pending' | 'checking' | 'processing' | 'insured' | 'ineligible'

export interface InsuranceExtraDay { date: string; note: string }

export interface InsuranceRecord {
  insurance_sync_pending?: { reason: string; label: string; seen: string[] } | null
  order_extra_days?: InsuranceExtraDay[]
  can_remind: boolean
  can_mark_complete: boolean
  can_process_insurance?: boolean
  insurance_id_needs_review?: boolean
  insurance_cutoff_error?: string
  insurance_qualification?: { status: 'eligible' | 'ineligible' | 'review'; reason: string; label: string } | null
  id: number; member_name: string; order_number: string; sn: string; campus_name: string; age_range: string
  order_id?: number; order_course_dates?: string[]; order_pending_count?: number; order_cutoff_missing_count?: number; order_unbuilt_count?: number
  insurance_completed_at: string | null; insurance_requires_update?: boolean; waiver_completed_at: string | null; waiver_requires_resign: boolean; course_dates: string[]
  insurance_processing_status: InsuranceProcessingStatus
  insurance_premium_amount: string | null; insurance_premium_currency: string
  insurance_processing_updated_at: string | null
}

// 授權範圍內有有效堂次的訂單；含尚未建立任何學員資料的訂單。
export interface InsuranceOrderSummary {
  order_id: number; sn: string; order_number: string; campus_name: string
  order_course_dates: string[]; order_pending_count: number; order_cutoff_missing_count: number
  order_unbuilt_count: number; order_learner_count: number
  order_extra_days?: InsuranceExtraDay[]; order_addable_days?: string[]; order_extra_days_locked?: boolean
}

export interface InsuranceRecordDetail extends InsuranceRecord {
  premium_policy?: {
    enabled: boolean; can_edit: boolean; currency: string; correction_required: boolean
    deduction_reversed: boolean; retained_deduction: boolean
    has_unreversed_deduction: boolean; legacy_premium: boolean
  }
  insurance_eligibility?: { can_mark: boolean; can_restore: boolean }
  insurance_document?: { version: number; can_correct: boolean; locked: boolean } | null
  member_email: string
  insurance_data: Record<string, string>
  waiver_signature: string; waiver_document_version: string; waiver_document_snapshot: string
  media_consent: string
  pre_course_answers?: PreCourseFormSnapshot
  online_signatures?: {
    id: number; signer_name: string; signer_role: 'self' | 'guardian'; signed_at: string;
    document_version: string; document_snapshot: string; media_consent: string; strokes: [number, number][][];
    form_snapshot?: PreCourseFormSnapshot
  }[]
  document_history: { id:number; created_at:string; reason:string; version:number; snapshot: {
    waiver_signature:string; waiver_document_version:string; waiver_document_snapshot:string; waiver_completed_at:string|null;
    insurance_processing_status:string; insurance_premium_amount:string|null; insurance_premium_currency:string;
    previous_courses:{date:string}[]
  } }[]
}

export interface PreCourseFormSnapshot {
  title?: string
  insurance?: {questions:{key:string;title:string}[];answers:Record<string,string|string[]>}
  waiver?: {questions:{key:string;title:string}[];answers:Record<string,string|string[]>}
}

export interface InsuranceReminderPreview { field:'insurance'|'waiver'; recipient_email:string; subject:string; message:string; action_url:string; local_test:boolean }
export const fetchInsuranceReminder = async(id:number,field:'insurance'|'waiver'):Promise<InsuranceReminderPreview> =>
  (await adminApi.get(`/insurance-records/${id}/reminder/?field=${field}`) as unknown as DetailResponse<InsuranceReminderPreview>).data
export const sendInsuranceReminder = async(id:number,data:{field:'insurance'|'waiver';recipient_email:string;request_key:string}):Promise<{code:number;msg:string}> =>
  await adminApi.post(`/insurance-records/${id}/reminder/`,data) as unknown as {code:number;msg:string}

const list = async <T>(path: string): Promise<T[]> => {
  const response = await adminApi.get(path) as unknown as ListResponse<T>
  return response.data?.list || []
}

export const fetchNotificationTemplates = () => list<NotificationTemplate>('/notification-templates/')
export const fetchNotificationCourseOptions = () =>
  list<{ id: number; name: string; category_name: string; resort_names: string[] }>('/notification-templates/course-options/')
export const fetchNotificationDeliveries = () => list<NotificationDelivery>('/notification-deliveries/')
export interface ManualNotificationDraft {
  kind: 'order' | 'member'; target_id: number; audience: 'owner' | 'participants'; subject: string; body: string
}
export interface ManualNotificationPreview {
  target_label: string; subject: string; body: string; count: number; recipients: { id: number; name: string }[]
}
export const fetchNotificationTargets = (kind: 'order' | 'member', query: string) =>
  list<{ id: number; label: string }>(`/notification-deliveries/targets/?kind=${kind}&q=${encodeURIComponent(query)}`)
export const previewManualNotification = async (data: ManualNotificationDraft): Promise<ManualNotificationPreview> =>
  (await adminApi.post('/notification-deliveries/preview/', data) as unknown as DetailResponse<ManualNotificationPreview>).data
export const sendManualNotification = async (data: ManualNotificationDraft & { request_key: string; expected_recipient_ids: number[] }): Promise<{ count: number; duplicate: boolean }> =>
  (await adminApi.post('/notification-deliveries/send/', data) as unknown as DetailResponse<{ count: number; duplicate: boolean }>).data
export const fetchPayRules = () => list<PayRule>('/coach-pay-rules/')
export interface StaffIncentiveRule {
  id: number; user: number; user_name: string; campus: number; campus_name: string
  completed_order_percent: string; is_active: boolean
  monthly_salary: number; employment_start: string | null; employment_end: string | null
}
export interface StaffIncentiveOptions {
  employees: { id: number; name: string; campus_ids: number[] }[]
  campuses: { id: number; name: string }[]
}
export const fetchStaffIncentiveRules = () => list<StaffIncentiveRule>('/staff-incentive-rules/')
export const fetchStaffIncentiveOptions = async (): Promise<StaffIncentiveOptions> =>
  (await adminApi.get('/staff-incentive-rules/employees/') as unknown as DetailResponse<StaffIncentiveOptions>).data
export const saveStaffIncentiveRule = async (data: Partial<StaffIncentiveRule>): Promise<StaffIncentiveRule> =>
  await (data.id ? adminApi.patch(`/staff-incentive-rules/${data.id}/`, data) : adminApi.post('/staff-incentive-rules/', data)) as unknown as StaffIncentiveRule
export const fetchPayrollCoaches = (includeReferrals = false) => list<PayrollCoach>(
  `/coach-pay-rules/coaches/${includeReferrals ? '?include_referrals=1' : ''}`,
)
export interface StaffIncentiveStatement {
  id: number; user: number; user_name: string; campus: number; campus_name: string; month: string
  percent: string; currency: string; revenue: number; earned_amount: number; refund_deduction: number
  monthly_salary_amount: number
  includes_archived_lines?: boolean
  monthly_salary_snapshot: Partial<{ monthly_salary: number; employed_days: number; month_days: number; start: string | null; end: string | null }>
  adjustment: number; adjustment_note: string; total_amount: number; status: 'draft' | 'confirmed' | 'paid'
  confirmed_at: string | null; paid_at: string | null; updated_at: string
  lines: { id: number; line_type: 'earning' | 'refund'; order_number: string; event_date: string; base_amount: number; percent: string; amount: number }[]
}
export const fetchStaffIncentiveStatements = () => list<StaffIncentiveStatement>('/staff-incentive-statements/')
export const calculateStaffIncentive = async (data: { user: number; campus: number; month: string }): Promise<StaffIncentiveStatement> =>
  (await adminApi.post('/staff-incentive-statements/calculate/', data) as unknown as DetailResponse<StaffIncentiveStatement>).data
export const updateStaffIncentive = async (id: number, action: 'recalculate' | 'adjust' | 'confirm' | 'record-paid', data: object = {}): Promise<StaffIncentiveStatement> =>
  (await adminApi.post(`/staff-incentive-statements/${id}/${action}/`, data) as unknown as DetailResponse<StaffIncentiveStatement>).data
export const deleteStaffIncentiveDraft = async (id: number): Promise<void> => { await adminApi.delete(`/staff-incentive-statements/${id}/`) }
export const fetchPayrollStatements = () => list<PayrollStatement>('/payroll-statements/')
export interface EvaluationDateFilters {
  date_field: 'ordered' | 'lesson'
  date_from: string | null
  date_to: string | null
}

export interface EvaluationPage {
  list: Evaluation[]
  total?: number
  page?: number
  total_pages?: number
  date_filters?: EvaluationDateFilters | null
}

export const fetchEvaluations = async (params: Partial<EvaluationDateFilters> & { booking?: string; search?: string; page: number }): Promise<EvaluationPage> =>
  (await adminApi.get('/evaluations/', { params }) as unknown as DetailResponse<EvaluationPage>).data
export const fetchCoachEvaluations = () => list<Evaluation>('/coach/evaluations/')
export async function fetchStaffBookingLinks() {
  const { data } = await adminApi.get('/staff-booking-links/') as unknown as DetailResponse<{
    list: StaffBookingLink[]; can_create_hold: boolean; can_release_hold: boolean; can_adjust_lesson_fee?: boolean
  }>
  return data
}
export interface InsuranceDayCounts { total: number; missing: number; filled: number; outstanding: number; insured: number; ineligible: number }
export interface InsuranceRecordQuery {
  status: string; includeIneligible: boolean; processingStatus: string; courseDate: string; search: string; page: number
}
export const INSURANCE_PAGE_SIZE = 20
export const insuranceRecordParams = (query: InsuranceRecordQuery) => ({
  status: query.status,
  include_ineligible: query.includeIneligible ? '1' : undefined,
  processing_status: query.processingStatus === 'all' ? undefined : query.processingStatus,
  course_date: query.courseDate || undefined,
  search: query.search.trim() || undefined,
  page: query.page,
  page_size: INSURANCE_PAGE_SIZE,
})
export async function fetchInsuranceRecords(query: InsuranceRecordQuery) {
  const { data } = await adminApi.get('/insurance-records/', {
    params: insuranceRecordParams(query),
    timeout: 30_000,
  }) as unknown as DetailResponse<{
    list: InsuranceRecord[]; insurance_eligibility_enabled?: boolean; total?: number; page?: number; total_pages?: number
    base_total?: number; calendar?: Record<string, InsuranceDayCounts>
    order_summaries?: InsuranceOrderSummary[]; can_manage_extra_days?: boolean; listed_order_ids?: number[]; day_order_ids?: number[]
  }>
  const rows = data?.list ?? []
  return {
    rows, eligibilityEnabled: data?.insurance_eligibility_enabled === true,
    total: data?.total ?? rows.length, page: data?.page ?? query.page, totalPages: data?.total_pages ?? 1,
    baseTotal: data?.base_total ?? rows.length, calendar: data?.calendar ?? {},
    orders: data?.order_summaries ?? [], canManageExtraDays: data?.can_manage_extra_days === true, listedOrderIds: data?.listed_order_ids ?? [], dayOrderIds: data?.day_order_ids ?? [],
  }
}

export async function saveInsuranceExtraDay(data: { order_id: number; date: string; selected: boolean }) {
  await adminApi.post('/insurance-records/extra-days/', data)
}

// 只結束承辦畫面上看到的標記（seen）；之後新增的標記仍留在待處理。
export async function resolveInsuranceSyncPending(id: number, seen: string[]) {
  const { data } = await adminApi.post(`/insurance-records/${id}/sync-reviewed/`, { seen }) as unknown as DetailResponse<{ has_new_markers?: boolean }>
  return { hasNewMarkers: data?.has_new_markers === true }
}

export async function exportInsuranceRecords(status: string, includeIneligible: boolean, processingStatus: string, date: string, search: string) {
  return await adminApi.get('/insurance-records/', {
    params: {
      status, include_ineligible: includeIneligible ? '1' : undefined,
      processing_status: processingStatus, course_date: date, search, export: 'csv',
    },
    responseType: 'blob',
  }) as unknown as Blob
}

export async function saveInsuranceProcessing(id: number, data: {
  status: InsuranceRecord['insurance_processing_status']; premium_amount: string | null; currency: string
  expected_updated_at: string | null; confirm_insured: boolean
  idempotency_key?: string; correction_note?: string
}) {
  await adminApi.post(`/insurance-records/${id}/processing/`, data)
}
export const fetchInsuranceRecord = async (id: number): Promise<InsuranceRecordDetail> =>
  await adminApi.get(`/insurance-records/${id}/`) as unknown as InsuranceRecordDetail

export const fetchInsuranceDocumentNumber = async (id: number): Promise<{ id_number: string }> =>
  await adminApi.get(`/insurance-records/${id}/document-number/`) as unknown as { id_number: string }

export async function correctInsuranceDocument(id: number, data: {
  id_type: string; id_number: string; expected_version: number; reason: string
}) {
  await adminApi.post(`/insurance-records/${id}/correct-document/`, data)
}

export async function saveNotificationTemplate(data: Partial<NotificationTemplate>) {
  const response = data.id
    ? await adminApi.patch(`/notification-templates/${data.id}/`, data)
    : await adminApi.post('/notification-templates/', data)
  return (response as unknown as DetailResponse<NotificationTemplate>).data
}

export async function savePayRule(data: Partial<PayRule>) {
  const response = data.id
    ? await adminApi.patch(`/coach-pay-rules/${data.id}/`, data)
    : await adminApi.post('/coach-pay-rules/', data)
  return (response as unknown as DetailResponse<PayRule>).data
}

export async function calculatePayroll(data: PayrollPeriod & { coach: number; allow_empty_draft?: true }) {
  const response = await adminApi.post('/payroll-statements/calculate/', data, { timeout: 60_000 })
  return (response as unknown as DetailResponse<PayrollStatement>).data
}

type PayrollPeriod = { campus: number; period_start: string; period_end: string }
type PayrollRestoreConfirmation = { coach_id: number; token: string }
export type PayrollRestoreCandidate = PayrollRestoreConfirmation & { name: string }
export type PayrollBatchInput =
  | (PayrollPeriod & { mode: 'coaches'; coach_ids: number[]; restore_confirmations?: PayrollRestoreConfirmation[] })
  | { mode: 'drafts'; campus: number; statement_ids: number[] }

export interface PayrollBatchResult {
  status: 'calculated' | 'skipped_locked' | 'missing_rule' | 'not_accessible' | 'no_work' | 'failed'
    | 'restore_confirmation_required' | 'archive_blocked'
  restored?: boolean
  statement_id?: number | null
  statement_status?: string
  coach_id?: number
  coach_name?: string
  period_start?: string
  period_end?: string
  unfinished_lesson_count?: number
  reason?: string
}

export type PayrollUnfinishedCoach = { id: number; name: string; count: number }

export async function fetchPayrollCandidates(period: PayrollPeriod) {
  const response = await adminApi.get('/payroll-statements/batch-candidates/', { params: period }) as unknown as
    DetailResponse<{
      list: { id: number; name: string }[]
      locked_coach_ids: number[]
      paid_coach_ids?: number[]
      restore_candidates?: PayrollRestoreCandidate[]
      blocked_archive_coach_ids?: number[]
      overlapping_archived_draft_coach_ids?: number[]
      unfinished: PayrollUnfinishedCoach[]
    }>
  return response.data
}

export async function calculatePayrollBatch(input: PayrollBatchInput) {
  const response = await adminApi.post('/payroll-statements/batch-calculate/', input, { timeout: 60_000 }) as unknown as {
    data: { results: PayrollBatchResult[]; statements: PayrollStatement[] }
  }
  return response.data
}

export async function addPayrollAdjustment(id: number, data: { description: string; amount: number }) {
  const response = await adminApi.post(`/payroll-statements/${id}/adjustments/`, data)
  return (response as unknown as DetailResponse<PayrollStatement>).data
}

export async function editPayrollAdjustment(id: number, lineId: number, data: { description: string; amount: number }) {
  const response = await adminApi.post(`/payroll-statements/${id}/adjustments/${lineId}/edit/`, data)
  return (response as unknown as DetailResponse<PayrollStatement>).data
}

export async function removePayrollAdjustment(id: number, lineId: number) {
  await adminApi.post(`/payroll-statements/${id}/adjustments/${lineId}/remove/`)
}

export async function deletePayrollDraft(id: number) {
  await adminApi.delete(`/payroll-statements/${id}/`)
}

export const fetchCoachPayroll = () => list<PayrollStatement>('/coach/payroll/')
export async function payrollReviewAction(id: number, action: 'publish' | 'withdraw' | 'confirm', data: Record<string, unknown> = {}) {
  const path = action === 'confirm' ? 'coach/payroll' : 'payroll-statements'
  const response = await adminApi.post(`/${path}/${id}/${action}/`, data)
  return (response as unknown as DetailResponse<PayrollStatement>).data
}

type NewStaffBookingLink = {
  campus: number; title: string; expires_at: string; cart_snapshot: CartItem[]; hold_capacity?: boolean
  expected_quote?: { subtotal: number; total: number }
}

export async function previewNewStaffBookingLink(data: NewStaffBookingLink): Promise<StaffBookingPricePreview> {
  return await adminApi.post('/staff-booking-links/preview-new/', data) as unknown as StaffBookingPricePreview
}

export async function createStaffBookingLink(data: NewStaffBookingLink) {
  return await adminApi.post('/staff-booking-links/', data) as unknown as StaffBookingLink
}

export async function deactivateStaffBookingLink(id: number) {
  return await adminApi.patch(`/staff-booking-links/${id}/`, { is_active: false }) as unknown as StaffBookingLink
}

export async function releaseStaffBookingLinkHold(id: number) {
  return await adminApi.post(`/staff-booking-links/${id}/release-hold/`) as unknown as StaffBookingLink
}

export async function previewStaffBookingLink(id: number, data: StaffBookingLinkEdit): Promise<StaffBookingPricePreview> {
  return await adminApi.post(`/staff-booking-links/${id}/preview/`, data) as unknown as StaffBookingPricePreview
}

export async function updateStaffBookingLink(id: number, data: StaffBookingLinkEdit, preview: StaffBookingPricePreview): Promise<StaffBookingLink> {
  return await adminApi.patch(`/staff-booking-links/${id}/`, {
    ...data, expected_quote: { subtotal: preview.subtotal, total: preview.total },
  }) as unknown as StaffBookingLink
}

export async function completeInsuranceRecord(id: number, field: 'insurance' | 'waiver') {
  await adminApi.post(`/insurance-records/${id}/complete/`, { field })
}

type EvaluationUpdate = Partial<Evaluation> & {
  new_media?: { media_type: 'photo' | 'video'; url: string; is_public: boolean }
  skill_review?: { revision: string; entries: SkillEntries }
}

export async function updateEvaluation(id: number, data: EvaluationUpdate, coachView = false) {
  await adminApi.patch(`/${coachView ? 'coach/' : ''}evaluations/${id}/`, data)
}

export async function savePendingEvaluation(booking: number, member: number, data: EvaluationUpdate) {
  await adminApi.patch(`/coach/evaluations/lesson-assessment/${booking}/${member}/`, data)
}

export async function saveEvaluationDisplayName(member: number, value: string, coachView: boolean) {
  await adminApi.patch(`/${coachView ? 'coach/' : ''}evaluations/display-name/${member}/`, {
    evaluation_display_name: value,
  })
}

export async function addEvaluationMedia(id: number, data: { media_type: 'photo' | 'video'; url: string; caption?: string; is_public?: boolean }) {
  await adminApi.post(`/evaluations/${id}/media/`, data)
}

export interface CourseUploadLimits { photo_limit_bytes: number; video_limit_bytes: number; formats: string[] }

export async function fetchCourseUploadLimits(id: number, coachView: boolean) {
  const response = await adminApi.get(`/${coachView ? 'coach/' : ''}evaluations/${id}/upload/`) as unknown as DetailResponse<CourseUploadLimits>
  return response.data
}

export async function uploadCourseFile(id: number, file: File, coachView: boolean, onProgress: (percent: number) => void) {
  const form = new FormData()
  form.append('file', file)
  await adminApi.patch(`/${coachView ? 'coach/' : ''}evaluations/${id}/upload/`, form, {
    headers: { 'Content-Type': undefined }, timeout: 180000,
    onUploadProgress: event => { if (event.total) onProgress(Math.round(event.loaded * 100 / event.total)) },
  })
}

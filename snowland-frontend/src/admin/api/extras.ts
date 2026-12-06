/**
 * 雜項 API：訂單寄信、客戶權限、雪場批量、教練自身視角
 */
import adminApi from './axios'

interface Resp { code: number; msg: string; data?: any }

// ==================== 訂單寄信 ====================
export async function fetchOrderEmailMode(orderId: number): Promise<{ local_test: boolean }> {
  const response = await adminApi.get(`/orders/${orderId}/send-email/`) as unknown as Resp
  return response.data
}
export async function sendOrderEmail(
  orderId: number,
  payload: { recipient_email: string; subject: string; message: string; request_key?: string }
): Promise<Resp> {
  const res = (await adminApi.post(`/orders/${orderId}/send-email/`, payload)) as unknown as Resp
  return res
}

// ==================== 客戶權限 ====================
export async function updateCustomerPermission(
  userId: number,
  payload: { is_superuser: boolean } | { position_ids: number[]; vehicle_petty_cash_apply?: boolean }
): Promise<Resp> {
  const res = (await adminApi.post(`/customers/${userId}/permission/`, payload)) as unknown as Resp
  return res
}

// ==================== 員工權限管理 ====================
export interface StaffMember {
  id: number
  username: string
  email: string
  name: string
  is_member?: boolean
  reservation_count?: number
  is_superuser: boolean
  is_manager: boolean
  is_coach: boolean
  vehicle_petty_cash_apply?: boolean
  permissions?: string[]
  position_ids?: number[]
  position_names?: string[]
  role?: string
  campus_ids?: number[]
  all_campuses?: boolean
  has_coach_record: boolean
  coach_id: number | null
  coach_name: string | null
  date_joined: string
  last_login: string | null
}

export async function fetchStaff(q?: string, invite = false): Promise<StaffMember[]> {
  const res = (await adminApi.get('/staff/', { params: q ? { q, ...(invite ? { invite: 1 } : {}) } : {} })) as any
  return res.data?.list || []
}

export interface StaffPositionInput {
  name: string
  role: string
  permissions: string[]
  all_campuses: boolean
  campus_ids: number[]
}

export interface StaffPosition {
  id: number
  name: string
  built_in: boolean
  settings?: StaffPositionInput
}

export async function fetchStaffPositions(): Promise<StaffPosition[]> {
  const response = await adminApi.get('/staff-positions/') as unknown as { data: StaffPosition[] }
  return response.data
}

export async function saveStaffPosition(id: number | null, data: StaffPositionInput) {
  return id === null ? adminApi.post('/staff-positions/', data) : adminApi.put(`/staff-positions/${id}/`, data)
}

export async function deleteStaffPosition(id: number) {
  return adminApi.delete(`/staff-positions/${id}/`)
}

// ==================== 雪場費用批量 ====================
export async function bulkUpdateResortFees(
  resortId: number,
  fees: { fee_type: string; price: number; is_active?: boolean; description?: string }[]
): Promise<Resp> {
  const res = (await adminApi.post(`/resorts/${resortId}/bulk-fees/`, { fees })) as unknown as Resp
  return res
}

// ==================== 教練視角 ====================
export interface CoachPendingItem {
  id: number
  group_id: number
  user_name: string
  resort: string
  course_type: string
  course_category: string
  ability_level: string
  language: string
  language_label: string
  number_of_people: number
  age_ranges: string[]
  is_preferred_coach: boolean
  bookings: { date: string; start_time: string; end_time: string }[]
}

export async function fetchCoachPending(): Promise<CoachPendingItem[]> {
  const res = (await adminApi.get('/coach/pending/')) as any
  return res.data?.list || []
}

export async function coachConfirm(reservationId: number, action: 'accept' | 'reject'): Promise<Resp> {
  const res = (await adminApi.post(`/coach/confirm/${reservationId}/`, { action })) as unknown as Resp
  return res
}

// ==================== 教練我的課程 ====================
const coachScheduleVisibilityLabels = {
  recent_10_days: '可查看過往課程及未來 10 天的課程。',
  recent_14_days: '可查看過往課程及未來 14 天的課程。',
  full: '可查看過往及全部未來課程。',
}

type CoachScheduleVisibilityMode = keyof typeof coachScheduleVisibilityLabels

type CoachSchedule<T> = {
  list: T[]
  visibility_mode: CoachScheduleVisibilityMode
}

export function coachScheduleVisibilityLabel(mode?: CoachScheduleVisibilityMode) {
  return (mode && coachScheduleVisibilityLabels[mode]) || '未來課程依教練設定顯示。'
}

export interface MyCourse {
  id: number
  shared_class_id?: number | null
  group_id: number
  user_name: string
  resort: string
  course_type: string
  course_category: string
  ability_level: string
  language: string
  language_label: string
  number_of_people: number
  age_ranges: string[]
  status: string
  is_preferred_coach?: boolean
  bookings: { id: number; date: string; start_time: string; end_time: string; is_scheduled: boolean; album_available?: boolean }[]
  mdt_add: string
}

export async function fetchMyCourses(params?: { status?: string; date_from?: string; date_to?: string }) {
  const res = await adminApi.get('/coach/my-courses/', { params }) as unknown as { data: CoachSchedule<MyCourse> }
  return res.data
}

interface CourseDisciplineTotals {
  hours: number
  specified_count: number
  specified_amount: number
}

export interface CoursePayrollTotals {
  total_hours: number
  disciplines: Record<'snowboard' | 'ski' | 'photo', CourseDisciplineTotals>
  unresolved_specified_count: number
}

type MyCourseSummary = { month: string } & (
  { mode: 'scheduled' } |
  { mode: 'payroll'; actual: CoursePayrollTotals; estimated: CoursePayrollTotals }
)

export async function fetchMyCourseSummary(month: string): Promise<MyCourseSummary> {
  const res = await adminApi.get('/coach/my-courses/summary/', { params: { month } }) as unknown as { data: MyCourseSummary }
  return res.data
}

// ==================== 教練我的月曆 ====================
export interface MyCalendarBooking {
  id: number
  reservation_id?: number
  group_id?: number
  date: string
  start_time: string
  end_time: string
  course_name: string
  course_type?: string
  course_category?: string
  ability_level?: string
  language?: string
  language_label?: string
  equipment?: string
  equipment_label?: string
  is_preferred_coach?: boolean
  coach_name?: string
  user_name: string
  resort: string
  number_of_people: number
  status: string
  is_scheduled: boolean
  event_type?: 'course' | 'equipment_assistance' | string
  equipment_assistance_time_label?: string
  linked_course_date?: string
}

type MyCalendar = CoachSchedule<MyCalendarBooking> & {
  leaves?: { start_date: string; end_date: string }[]
}

export async function fetchMyCalendar(params?: { start?: string; end?: string }) {
  const res = await adminApi.get('/coach/my-calendar/', { params }) as unknown as { data: MyCalendar }
  return res.data
}

// ==================== 教練我的請假 ====================
export interface MyLeave {
  id: number
  start_date: string
  end_date: string
  leave_days: number
  reason: string
  status: 'pending' | 'approved' | 'rejected' | 'cancelled'
  processing_result: string
  reviewed_at: string | null
  created_at: string
  affected_count: number
}

export async function fetchMyLeaves(): Promise<MyLeave[]> {
  const res = (await adminApi.get('/coach/my-leaves/')) as any
  return res.data?.list || []
}

export async function applyLeave(payload: { start_date: string; end_date: string; reason: string }): Promise<Resp> {
  const res = (await adminApi.post('/coach/apply-leave/', payload)) as unknown as Resp
  return res
}

export interface CoachLeaveRules {
  today: string
  minimum_start_date: string
  leave_advance_days: number
  leave_max_consecutive_days: number
  leave_daily_coach_limit: number
}

export async function fetchCoachLeaveRules(): Promise<CoachLeaveRules> {
  const res = await adminApi.get('/coach/apply-leave/') as unknown as { data: CoachLeaveRules }
  return res.data
}

/**
 * 排課 API
 */
import adminApi from './axios'

export interface ScheduleBooking {
  id: number
  reservation_id?: number
  group_id?: number
  order_number?: string
  sn?: string
  order_day_index?: number | null
  order_day_count?: number
  order_dates_consecutive?: boolean
  order_same_resort?: boolean
  order_dates?: string[]
  order_resort_name?: string
  date: string
  start_time: string
  end_time: string
  course_name: string
  coach_name: string
  coach_id?: number | null
  ability_level?: string
  is_preferred_coach?: boolean
  preferred_coach_unassigned?: boolean
  is_unpaid?: boolean
  user_name: string
  orderer_name?: string
  resort: string
  campus_name: string
  campus_is_active: boolean
  number_of_people: number
  is_scheduled: boolean
  status: 'scheduled' | 'pending' | string
  event_type?: 'course' | 'equipment_assistance' | 'photo' | string
  service_type?: 'ski' | 'photo' | string
  /** 課程才有：單板 snowboard／雙板 ski／未分類 unknown（後端 report_discipline） */
  discipline?: 'snowboard' | 'ski' | 'unknown'
  equipment?: string | null
  equipment_assistance_time_label?: string
  equipment_assistance_day_type?: 'same_day' | 'previous_day'
  linked_course_date?: string
  linked_course?: { booking_id: number; course_name: string; start_time: string; end_time: string }
}

export interface DailyCoachSummary {
  date: string
  total_coaches: number
  booked_coaches: number
  leave_coaches: number
  free_coaches: number
}

// 代客連結「先保留名額」：只是佔位，還不是訂單，不計入日統計與空檔教練。
export interface ScheduleHold {
  id: number
  kind?: 'coach_transfer'
  staff_link_id: number | null
  link_title: string
  campus_id: number
  date: string
  start_time: string
  end_time: string
  resort: { id: number; name: string }
  course_template_id: number | null
  course_name: string
  expires_at: string
  created_by: string
  coaches: Array<{ id: number; name: string }>
}

export interface ScheduleCalendarData {
  bookings: ScheduleBooking[]
  holds: ScheduleHold[]
  dailySummary: DailyCoachSummary[]
  coaches: Array<{ id: number; name: string }>
  leaves: ScheduleLeave[]
}

export interface ScheduleLeave {
  coach_id: number
  coach_name: string
  start_date: string
  end_date: string
}

export interface GroupCandidate {
  campus_id: number | null
  campus_name: string
  resort_id: number | null
  resort_name: string
  template_id: number
  template_name: string
  date: string
  start_time: string
  end_time: string
  ability_level: string
  shared_class_id: number | null
  shared_class_status: 'collecting' | 'ready' | 'cancelled' | null
  opening_mode?: 'school' | 'customer' | null
  minimum_students: number | null
  registered_students: number
  assigned_students: number
  paid_students?: number
  orders: Array<{ group_id: number; order_number: string; students: number; already_assigned: boolean; payment_status?: string }>
}

export interface SharedClassCoachOptions {
  shared_class_id: number
  current_coach_id: number | null
  current_coach_name: string | null
  coaches: Array<{ id: number; name: string; availability_status: 'active' | 'passive' }>
}

export interface SharedClassScheduleOptions {
  shared_class_id: number
  date: string
  start_time: string
  end_time: string
  affected_orders: number
  waiver_resign_count: number
  insurance_recheck_count: number
  sessions: Array<{ start_time: string; end_time: string }>
}

export interface SharedClassOpeningOptions {
  enabled: boolean
  campuses: Array<{ id: number; name: string; resorts: Array<{ id: number; name: string }> }>
  templates: Array<{
    id: number; name: string; resort_ids: number[]
    minimum_students: number; max_capacity: number
    sessions: Array<{ id: number; label: string }>
  }>
  levels: Array<[string, string]>
  languages: Array<[string, string]>
}

interface ListResp {
  code: number
  msg: string
  data: {
    list: ScheduleBooking[]
    total: number
    daily_summary?: DailyCoachSummary[]
    coaches?: ScheduleCalendarData['coaches']
    leaves?: ScheduleLeave[]
    holds?: ScheduleHold[]
  }
}

export async function fetchScheduleCalendar(params?: { start?: string; end?: string }): Promise<ScheduleCalendarData> {
  const res = (await adminApi.get('/bookings/', { params })) as unknown as ListResp
  return {
    bookings: res.data?.list || [],
    holds: res.data?.holds || [],
    dailySummary: res.data?.daily_summary || [],
    coaches: res.data?.coaches || [],
    leaves: res.data?.leaves || [],
  }
}

export async function fetchBookings(params?: { start?: string; end?: string }): Promise<ScheduleBooking[]> {
  const data = await fetchScheduleCalendar(params)
  return data.bookings
}

export type CoachWorkloadDiscipline = 'snowboard' | 'ski' | 'unknown'

export interface CoachWorkloadRow {
  id: number
  name: string | null
  lesson_count: number
  assigned_seconds: number
  completed_seconds: number
  pending_seconds: number
  specified_seconds: number
  discipline_seconds: Record<CoachWorkloadDiscipline, number>
  discipline_lessons: Record<CoachWorkloadDiscipline, number>
  leave_days: number | null
  settings: {
    availability: string
    auto_assignment_enabled: boolean
    customer_selectable: boolean
    is_support_coach?: boolean
    schedule_visibility: string
    languages: string[]
    assignment_score: number
    hour_ratio: string
    snowboard_share_pct: number | null
    /** 整季累計（排課用），與自動排課相同的計算；季外或無季設定時為 null */
    season_seconds: number | null
    season_adjusted_seconds: number | null
    campuses: string[]
    resorts: { id: number; name: string; priority: number; weight: number; auto_assignment_enabled: boolean }[]
    courses: { id: number; name: string; order: number; ability_levels: string[]; price_level: string }[]
  } | null
}

export interface CoachWorkloadReport {
  start: string
  end: string
  has_visible_dates: boolean
  resorts: { id: number; display_name: string }[]
  coaches: CoachWorkloadRow[]
  until_today?: boolean
  /** 排課用的季（今天所在的季，季外時為下一季）與時數差距帶 */
  scheduling_season?: { start: string; end: string; band_hours: number }
  can_export_resort_daily?: boolean
  scheduling_metrics?: { source: 'checkout' | 'console' | 'rejection'; run_count: number; average_ms: number | null }[]
}

export interface CoachWorkloadQuery { start: string; end: string; resort_id?: string; until_today?: boolean }

const coachWorkloadParams = ({ until_today, ...params }: CoachWorkloadQuery) => (
  until_today ? { ...params, until_today: '1' } : params
)

export async function fetchCoachWorkload(params: CoachWorkloadQuery): Promise<CoachWorkloadReport> {
  const response = (await adminApi.get('/bookings/coach-workload/', { params: coachWorkloadParams(params) })) as unknown as {
    data: CoachWorkloadReport
  }
  return response.data
}

export interface CoachWorkloadLesson {
  booking_id: number
  date: string
  start_time: string
  end_time: string
  seconds: number
  order_sn: string
  campus: string
  resort: string
  course_name: string
  discipline: CoachWorkloadDiscipline
  status: string
  status_label: string
  specified: boolean
  payment_status: string
  payment_status_label: string
  shared_class: boolean
  merged_rows: number
}

export interface CoachWorkloadLessons {
  coach: { id: number; name: string | null }
  start: string
  end: string
  until_today: boolean
  lessons: CoachWorkloadLesson[]
  total_seconds: number
}

export async function fetchCoachWorkloadLessons(coachId: number, params: CoachWorkloadQuery): Promise<CoachWorkloadLessons> {
  const response = (await adminApi.get(`/bookings/coach-workload/${coachId}/lessons/`, {
    params: coachWorkloadParams(params),
  })) as unknown as { data: CoachWorkloadLessons }
  return response.data
}

export interface ResortDailyQuery { start: string; end: string; resort_id?: string; include_unpaid?: boolean }

// 每日雪場堂數／人數：一次點擊下載一個檔案，不自動重試。
export async function exportResortDaily({ include_unpaid, ...params }: ResortDailyQuery, format: 'csv' | 'xlsx'): Promise<Blob> {
  return await adminApi.get('/bookings/resort-daily/', {
    params: { ...params, ...(include_unpaid ? { include_unpaid: '1' } : {}), export: format },
    responseType: 'blob',
  }) as unknown as Blob
}

export async function fetchGroupCandidates(params: { start: string; end: string }): Promise<GroupCandidate[]> {
  const res = (await adminApi.get('/bookings/group-candidates/', { params })) as unknown as {
    data: { list: GroupCandidate[] }
  }
  return res.data?.list || []
}

export async function fetchSharedClassOpeningOptions(): Promise<SharedClassOpeningOptions> {
  const res = (await adminApi.get('/bookings/shared-classes/open/')) as unknown as { data: SharedClassOpeningOptions }
  return res.data
}

export async function openSharedClass(input: {
  campus_id: number; resort_id: number; template_id: number; session_id: number
  date: string; ability_level: string; language: string; payment_timing?: 'confirmed_opening' | 'after_minimum'
}): Promise<void> {
  await adminApi.post('/bookings/shared-classes/open/', input)
}

export async function fetchSharedClassCoaches(classId: number): Promise<SharedClassCoachOptions> {
  const res = (await adminApi.get(`/bookings/shared-classes/${classId}/coach/`)) as unknown as {
    data: SharedClassCoachOptions
  }
  return res.data
}

export async function assignSharedClassCoach(classId: number, coachId: number): Promise<void> {
  await adminApi.post(`/bookings/shared-classes/${classId}/coach/`, { coach_id: coachId })
}

export async function fetchSharedClassSchedule(classId: number): Promise<SharedClassScheduleOptions> {
  const res = (await adminApi.get(`/bookings/shared-classes/${classId}/schedule/`)) as unknown as {
    data: SharedClassScheduleOptions
  }
  return res.data
}

export async function rescheduleSharedClass(classId: number, date: string, startTime: string, endTime: string): Promise<string> {
  const res = (await adminApi.post(`/bookings/shared-classes/${classId}/schedule/`, {
    date, start_time: startTime, end_time: endTime,
  })) as unknown as { msg: string }
  return res.msg
}

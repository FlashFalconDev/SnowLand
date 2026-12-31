/**
 * 教練管理 API
 *
 * 後端：API/admin_views.py CoachAdminViewSet
 * 路徑：/api/admin/<client_code>/coaches/
 */
import adminApi from './axios'

// ============== Types ==============
export type AvailabilityStatus = 'active' | 'passive' | 'unavailable'
export type ScheduleVisibility = 'ten_days' | 'fourteen_days' | 'full'
export type AbilityLevel = 'no_exp' | 'level1' | 'level2' | 'level3' | 'level4' | 'level5' | 'level6'
export type Language = 'zh' | 'en' | 'yue'
export type PriceLevel = 'Lv1' | 'Lv2' | 'Lv3' | 'director'
export type CertificationCategory = 'ski' | 'snowboard' | 'photo' | 'other'

export interface CoachCertification {
  category: CertificationCategory
  certificate: string
  level: string
  note?: string
  show_on_website: boolean
}

export interface CoachResortNested {
  resort_id: number
  resort_name: string
  resort_priority: number
  assignment_score: number
}

export interface CoachCourseLevelNested {
  course_type_id: number
  course_type_name: string
  ability_levels: AbilityLevel[]
  price_level: PriceLevel
  course_order: number
}

export interface Coach {
  id: number
  name: string
  campus_ids: number[]
  campus_assignments: { id: number; name: string; is_active: boolean }[]
  can_manage: boolean
  user_id?: number | null
  user_email?: string | null
  user_name?: string
  user_username?: string
  languages: Language[]
  availability_status: AvailabilityStatus
  employment_start: string | null
  employment_end: string | null
  auto_assignment_enabled: boolean
  customer_selectable: boolean
  is_support_coach: boolean
  schedule_visibility: ScheduleVisibility
  assignment_score: number
  /** 時數比例（字串小數，例如 "1.10"）；排課以整季時數 ÷ 比例比較 */
  hour_ratio: string
  /** 整季單板時數占比目標 0–100；null＝不套用 */
  snowboard_share_pct: number | null
  img: string
  website_enabled: boolean
  website_slug: string
  website_sort_order: number
  website_card_bio: string
  certifications: CoachCertification[]
  resorts: CoachResortNested[]
  course_levels: CoachCourseLevelNested[]
  created_at: string
}

export interface CoachWriteData {
  name: string
  campus_ids_input: number[]
  user_id?: number | null
  languages: Language[]
  availability_status: AvailabilityStatus
  employment_start?: string | null
  employment_end?: string | null
  auto_assignment_enabled: boolean
  customer_selectable: boolean
  is_support_coach: boolean
  schedule_visibility: ScheduleVisibility
  assignment_score: number
  hour_ratio: string
  snowboard_share_pct: number | null
  img: string
  website_enabled: boolean
  website_slug: string
  website_sort_order: number
  website_card_bio: string
  certifications?: CoachCertification[]
  resorts_input?: { resort_id: number; resort_priority?: number; assignment_score?: number }[]
  course_levels_input?: {
    course_type_id: number
    ability_levels: AbilityLevel[]
    price_level: PriceLevel
    course_order?: number
  }[]
}

interface ListResponse {
  code: number
  msg: string
  data: { list: Coach[]; total: number }
}

interface DetailResponse {
  code: number
  msg: string
  data: Coach
}

interface CoachDepartureLesson {
  date: string
  start_time: string
  end_time: string
  course_name: string
  resort_name: string
  order_numbers: string[]
}

export interface CoachDeparturePreview {
  lesson_count: number
  lessons: CoachDepartureLesson[]
  pending_designated_count: number
  pending_designated_lessons: CoachDepartureLesson[]
  campus_limited: boolean
}

// ============== API Calls ==============

/** 時數比例 0.10–5.00、最多兩位小數；不合格回傳 null。 */
export function parseHourRatio(value: string): string | null {
  const text = value.trim()
  if (!/^\d(\.\d{1,2})?$/.test(text)) return null
  const ratio = Number(text)
  return ratio >= 0.1 && ratio <= 5 ? ratio.toFixed(2) : null
}

/** 單板占比目標：空白＝不套用（null），否則 0–100 的整數；不合格回傳 undefined。 */
export function parseSnowboardSharePct(value: string): number | null | undefined {
  const text = value.trim()
  if (!text) return null
  if (!/^\d{1,3}$/.test(text)) return undefined
  const pct = Number(text)
  return pct <= 100 ? pct : undefined
}

export async function fetchCoaches(): Promise<Coach[]> {
  const res = (await adminApi.get('/coaches/')) as unknown as ListResponse
  return res.data?.list || []
}

export async function fetchCoach(id: number): Promise<Coach> {
  const res = (await adminApi.get(`/coaches/${id}/`)) as unknown as DetailResponse
  return res.data
}

export async function createCoach(data: CoachWriteData): Promise<Coach> {
  const res = (await adminApi.post('/coaches/', data)) as unknown as DetailResponse
  return res.data
}

export async function updateCoach(id: number, data: CoachWriteData): Promise<Coach> {
  const res = (await adminApi.patch(`/coaches/${id}/`, data)) as unknown as DetailResponse
  return res.data
}

export async function previewCoachDeparture(id: number, employmentEnd: string): Promise<CoachDeparturePreview> {
  const res = (await adminApi.post(`/coaches/${id}/employment-end-preview/`, {
    employment_end: employmentEnd,
  })) as unknown as { data: CoachDeparturePreview }
  return res.data
}

export async function deleteCoach(id: number): Promise<void> {
  await adminApi.delete(`/coaches/${id}/`)
}

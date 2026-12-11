/**
 * 排課公平性設定（整季時數）API
 *
 * 後端：API/scheduler_fairness_settings.py SchedulerFairnessSettingsView
 * 路徑：/api/admin/<client_code>/scheduler-fairness-settings/（只限總部）
 */
import adminApi from './axios'

export interface SchedulerFairnessSettings {
  /** 季開始 MM-DD */
  season_start: string
  /** 季結束 MM-DD；早於開始日表示跨年 */
  season_end: string
  /** 時數差距帶（小時），差距在此內視為平手 */
  band_hours: number
  defaults: { season_start: string; season_end: string; band_hours: number }
  /** 今天所在的季；季外為 null */
  current_season: { start: string; end: string } | null
}

export type SchedulerFairnessInput = Pick<SchedulerFairnessSettings, 'season_start' | 'season_end' | 'band_hours'>

type Result<T> = { code: number; msg?: string; data: T }
const route = '/scheduler-fairness-settings/'

export const fetchSchedulerFairnessSettings = async () =>
  (await adminApi.get(route) as unknown as Result<SchedulerFairnessSettings>).data

export const saveSchedulerFairnessSettings = async (payload: SchedulerFairnessInput) =>
  (await adminApi.put(route, payload) as unknown as Result<SchedulerFairnessSettings>).data

const MONTH_DAYS = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]

/** 與後端相同：MM-DD、不接受 02-29。 */
export function isSeasonMonthDay(value: string) {
  const match = /^(\d{2})-(\d{2})$/.exec(value)
  if (!match) return false
  const month = Number(match[1])
  const day = Number(match[2])
  return month >= 1 && month <= 12 && day >= 1 && day <= MONTH_DAYS[month - 1]
}

/** 0–24 小時、以 0.5 小時為單位；不合格回傳 null。 */
export function parseBandHours(value: string) {
  const text = value.trim()
  if (!/^\d{1,2}(\.\d+)?$/.test(text)) return null
  const hours = Number(text)
  return hours <= 24 && Number.isInteger(hours * 2) ? hours : null
}

/** 回傳第一個錯誤訊息；沒有錯誤時回傳空字串。 */
export function seasonFormError(start: string, end: string, band: string) {
  if (!isSeasonMonthDay(start)) return '季開始請用 MM-DD 格式，例如 11-01（不接受 02-29）。'
  if (!isSeasonMonthDay(end)) return '季結束請用 MM-DD 格式，例如 04-30（不接受 02-29）。'
  if (start === end) return '季結束不可與季開始同一天。'
  if (parseBandHours(band) === null) return '時數差距帶請填 0 到 24 小時，以 0.5 小時為單位。'
  return ''
}

export function schedulerFairnessError(error: unknown) {
  const data = (error as { response?: { data?: unknown } } | null)?.response?.data
  if (data && typeof data === 'object') {
    const record = data as Record<string, unknown>
    if (typeof record.msg === 'string') return record.msg
    if (typeof record.detail === 'string') return record.detail
    const messages = Object.entries(record).filter(([key]) => key !== 'code')
      .flatMap(([, value]) => (Array.isArray(value) ? value : [value]))
      .filter((value): value is string => typeof value === 'string')
    if (messages.length) return messages.join('；')
  }
  return '儲存失敗，請確認權限後再按一次儲存。'
}

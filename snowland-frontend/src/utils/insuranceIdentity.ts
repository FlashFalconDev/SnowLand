export const insuranceIdTypes = {
  national_id: '身分證字號',
  resident_certificate: '台灣居留證統一證號',
} as const
export type InsuranceIdType = keyof typeof insuranceIdTypes

export const nonResidentInsuranceOption = '非台灣居民（不提供保險）'

export const insuranceIdError = '請選擇證件類型並核對號碼格式及檢查碼。'
export const insuranceIdLocked = '此筆已投保或已有保費紀錄，請交由保險與財務核對證件'

const regionCodes = 'ABCDEFGHJKLMNPQRSTUVXYWZIO'
const weights = [8, 7, 6, 5, 4, 3, 2, 1, 1]

export function normalizeInsuranceId(value: string) {
  const number = value.trim()
  return /^[\x00-\x7f]*$/.test(number) ? number.toUpperCase() : number
}

export function isValidInsuranceId(type: string, value: string) {
  const number = normalizeInsuranceId(value)
  const pattern = type === 'national_id'
    ? /^[A-Z][12][0-9]{8}$/
    : type === 'resident_certificate' ? /^[A-Z][89A-D][0-9]{8}$/ : null
  if (!pattern?.test(number)) return false

  const region = regionCodes.indexOf(number[0]) + 10
  const second = /^[A-D]$/.test(number[1]) ? (regionCodes.indexOf(number[1]) + 10) % 10 : Number(number[1])
  const digits = [second, ...number.slice(2).split('').map(Number)]
  const total = digits.reduce((sum, digit, index) => sum + digit * weights[index], Math.floor(region / 10) + 9 * (region % 10))
  return total % 10 === 0
}

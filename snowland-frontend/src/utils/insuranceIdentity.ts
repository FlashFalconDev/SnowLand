export const insuranceIdTypes = {
  national_id: '身分證統一編號',
  resident_certificate: '居留證統一證號',
} as const
export type InsuranceIdType = keyof typeof insuranceIdTypes

export const nonResidentInsuranceOption = '非台灣居民（無台灣居留證，不提供保險）'

export const insuranceIdHints = [
  '台灣籍學員：請填寫國民身分證統一編號。',
  '持有台灣居留證之外籍學員：請填寫居留證上的統一證號。',
  '請確保填寫資料與本人有效身分證件一致，以利保險投保作業。',
] as const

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

export function inferInsuranceIdType(number: string) {
  return Object.keys(insuranceIdTypes).find(type => isValidInsuranceId(type, number))
}

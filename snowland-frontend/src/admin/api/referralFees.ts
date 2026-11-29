import adminApi from './axios'

type NamedOption = { id: number; name: string }

export interface OrderReferrer {
  referral_user_id: number | null
  referral_name: string
  blocked_reason: string
}

export interface ReferralDetail {
  date: string
  course: string
  referrer: string
  base: number
  percent: string
  amount: number
  payroll_id?: number
  payroll_status?: string
}

export interface ReferralRow {
  order_id: number
  order_number: string
  campus: string
  referrer: string
  last_date: string | null
  base: number | null
  percent: string | null
  mixed_percent: boolean
  calculated_amount: number | null
  saved_amount: number | null
  status: string
  status_label: string
  note: string
  details: ReferralDetail[]
}

interface ReferralReport {
  list: ReferralRow[]
  next_before: number | null
  options: { campuses: NamedOption[]; referrers: NamedOption[]; statuses: Record<string, string> }
}

export const referralReportKey = ['admin', 'referral-fees'] as const
export const orderReferrerKey = (id: number) => ['admin', 'order-referrer', id] as const

export async function fetchOrderReferrer(id: number) {
  const result = await adminApi.get(`/orders/${id}/referral/`) as unknown as {
    data: OrderReferrer & { candidates: NamedOption[] }
  }
  return result.data
}

export async function saveOrderReferrer(id: number, referral_user_id: number | null, reason: string) {
  return await adminApi.put(`/orders/${id}/referral/`, { referral_user_id, reason }) as unknown as {
    msg: string; data: OrderReferrer
  }
}

export async function fetchReferralReport(filters: Record<string, string>, before?: number) {
  const result = await adminApi.get('/orders/referral-fees/', { params: { ...filters, before } }) as unknown as { data: ReferralReport }
  return result.data
}

export async function downloadReferralReport(filters: Record<string, string>) {
  const file = await adminApi.get('/orders/referral-fees/', {
    params: { ...filters, export: 'csv' }, responseType: 'blob',
  }) as unknown as Blob
  const url = URL.createObjectURL(file)
  const link = document.createElement('a')
  link.href = url
  link.download = 'referral-fees.csv'
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}

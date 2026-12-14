import adminApi from './axios'

export interface BackfillRow {
  row_number: number
  order_number: string
  input_date: string
  status: 'ok' | 'overwrite' | 'unchanged' | 'error'
  code?: string
  message_zh: string
  new_value: string
  old_value: string
  overwrite: boolean
}

export interface BackfillSummary {
  total: number
  mappable: number
  will_change: number
  overwrite: number
  not_found: number
  bad_date: number
  errors: number
  file_sha256: string
}

export interface BackfillResult {
  summary: BackfillSummary
  rows: BackfillRow[]
  applied?: number
}

export async function downloadBackfillTemplate() {
  return await adminApi.get('/order-date-backfill/template/', { responseType: 'blob' }) as unknown as Blob
}

function uploadBody(file: File, extra: Record<string, string> = {}) {
  const body = new FormData()
  body.append('file', file)
  Object.entries(extra).forEach(([key, value]) => body.append(key, value))
  return body
}

export async function previewBackfill(file: File): Promise<BackfillResult> {
  const res = await adminApi.post('/order-date-backfill/preview/', uploadBody(file), {
    headers: { 'Content-Type': 'multipart/form-data' }, timeout: 60000,
  }) as any
  return res.data
}

export async function applyBackfill(file: File, confirmOverwrite: boolean): Promise<BackfillResult> {
  const res = await adminApi.post('/order-date-backfill/apply/', uploadBody(file, {
    confirm: 'true', ...(confirmOverwrite ? { confirm_overwrite: 'true' } : {}),
  }), { headers: { 'Content-Type': 'multipart/form-data' }, timeout: 60000 }) as any
  return res.data
}

export type ReportGranularity = 'month' | 'day'

export interface OrderReportRow { period: string; label: string; orders: number; participants: number; amount: number }
export interface OrderReport {
  start: string
  end: string
  granularity: ReportGranularity
  rows: OrderReportRow[]
  totals: { orders: number; participants: number; amount: number }
}

export interface OrderReportParams {
  start: string
  end: string
  granularity: ReportGranularity
  include_test?: '1'
}

export async function fetchOrderReport(params: OrderReportParams): Promise<OrderReport> {
  const res = await adminApi.get('/orders/monthly-report/', { params }) as any
  return res.data
}

export async function downloadOrderReport(params: OrderReportParams) {
  return await adminApi.get('/orders/monthly-report/', { params: { ...params, export: 'xlsx' }, responseType: 'blob' }) as unknown as Blob
}

export function saveBlob(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  link.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

/** 後端錯誤訊息（含 blob 下載失敗時的 JSON）；沒有就回 fallback。 */
export async function apiErrorText(failure: unknown, fallback: string) {
  const response = (failure as { response?: { status?: number; data?: unknown } })?.response
  if (response?.status === 403) return '目前沒有這項功能的權限，或此學校已停用。'
  const raw = response?.data
  const data = raw instanceof Blob ? await raw.text().then(value => JSON.parse(value)).catch(() => null) : raw as Record<string, unknown> | undefined
  const text = [data?.detail, data?.msg, data?.message].find((value): value is string => typeof value === 'string' && Boolean(value.trim()))
  return text || fallback
}

import adminApi from './axios'

export type BankTier = 'T1' | 'T2' | 'T3' | 'T4'
export type BankRowTier = BankTier | 'unmatched'
export type BankFlag = 'multi_order' | 'multi_bank' | 'amount_mismatch' | 'paid_date_differs' | 'paid_account_differs' | 'refunded' | 'multi_tail'
export type PaymentStatus = 'unpaid' | 'pending' | 'paid' | 'expired' | 'refunded'

/** One proposed field change; PR 4b applies these after explicit confirmation. */
export interface BankChange {
  field: 'status' | 'bank_posted_date' | 'bank_account'
  old: string | null
  new: string
}

export interface BankMatch {
  tier: BankTier
  tier_label: string
  suggest_only: boolean
  order_id: number
  order_number: string
  campus: string
  contact_name: string
  payment_id: number
  payment_status: PaymentStatus
  payment_status_label: string
  system_account: string
  system_posted_date: string | null
  expected_amount: number
  order_created_date: string
  first_lesson_date: string | null
  changes: BankChange[]
  flags: BankFlag[]
  flag_labels: string[]
}

export interface BankRow {
  row_number: number
  bank_date: string
  amount: number
  memo: string
  tails: string[]
  tier: BankRowTier
  tier_label: string
  match_total: number
  matches: BankMatch[]
  flags: BankFlag[]
  flag_labels: string[]
}

export interface UnpostedPayment {
  order_id: number
  order_number: string
  campus: string
  contact_name: string
  payment_id: number
  payment_status: PaymentStatus
  payment_status_label: string
  system_account: string
  system_posted_date: string | null
  expected_amount: number
  order_created_date: string
  first_lesson_date: string | null
  reason: string
}

export interface BankReconcilePreview {
  read_only: true
  tolerance_days: number
  columns: { date: string; amount: string; withdraw: string; memo: string[] }
  headers: string[]
  date_range: { start: string | null; end: string | null }
  summary: {
    bank_rows: number
    tiers: Record<BankRowTier, number>
    conflict_rows: number
    skipped: Record<'withdrawal' | 'fee' | 'non_positive' | 'invalid_date' | 'invalid_amount' | 'blank', number>
    skipped_total: number
    unposted: number
    candidates: number
  }
  rows: BankRow[]
  unposted: UnpostedPayment[]
}

export interface BankColumnPicks {
  date?: string
  amount?: string
  memo?: string[]
}

/** Header names the server read from the file when column detection failed (feeds the column picker). */
export function bankErrorHeaders(error: unknown): string[] {
  const headers = (error as { response?: { data?: { headers?: unknown } } })?.response?.data?.headers
  return Array.isArray(headers) ? headers.filter((name): name is string => typeof name === 'string') : []
}

/** Read-only preview. Called only from a user click; never retried automatically. */
export async function previewBankReconcile(file: File, toleranceDays: number, picks: BankColumnPicks = {}) {
  const body = new FormData()
  body.append('file', file)
  body.append('tolerance_days', String(toleranceDays))
  if (picks.date) body.append('date_column', picks.date)
  if (picks.amount) body.append('amount_column', picks.amount)
  for (const name of picks.memo || []) body.append('memo_columns', name)
  const { data } = await adminApi.post('/payments/bank-reconcile/preview/', body, {
    headers: { 'Content-Type': 'multipart/form-data' },
    timeout: 60000,
  }) as unknown as { data: BankReconcilePreview }
  return data
}

import adminApi from './axios'

export type BankTier = 'T1' | 'T2' | 'T3' | 'T4'
export type BankRowTier = BankTier | 'unmatched'
export type BankFlag = 'multi_order' | 'multi_bank' | 'amount_mismatch' | 'paid_date_differs' | 'paid_account_differs' | 'refunded' | 'multi_tail'
export type PaymentStatus = 'unpaid' | 'pending' | 'paid' | 'expired' | 'refunded'

/** One proposed field change; applied only after the user ticks the row and presses 套用. */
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
  blocked_reasons?: { code: string; detail: string }[]
  flags: BankFlag[]
  flag_labels: string[]
  /** A non-reverted apply of this exact bank row (date + amount + row number) already exists on the payment. */
  applied: boolean
  /**
   * Other bank rows (same date + amount) already applied to this payment and not reverted. A hint only: the row may be
   * a second deposit (re-uploaded file) or the same deposit in an overlapping file whose row numbers shifted.
   */
  applied_other_rows: number[]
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

export interface PaymentValues {
  status: PaymentStatus
  bank_account: string
  bank_posted_date: string | null
}

/** One explicit row to apply: the values seen in the preview and the exact changes to write. */
export interface BankApplyItem {
  payment_id: number
  bank: { row_number: number; date: string; amount: number; tails: string[]; flags: BankFlag[] }
  expected: PaymentValues
  changes: { field: BankChange['field']; new: string }[]
  confirm_suggestion: boolean
  confirm_overwrite: boolean
}

export type BankApplyRejectCode =
  | 'invalid_row' | 'duplicate' | 'not_found' | 'test_order' | 'not_latest' | 'changed_since_preview'
  | 'not_candidate' | 'no_longer_matches' | 'needs_confirmation' | 'nothing_to_apply' | 'changes_differ'
  | 'status_path_rejected'

export type BankApplyResult = { payment_id: number | null; bank_row: number | null } & (
  | { status: 'applied'; entry_id: string; tier: BankTier; before: PaymentValues; after: PaymentValues;
      order_id: number; order_number: string; restore_expired_courses: boolean }
  | { status: 'rejected'; code: BankApplyRejectCode; detail: string }
)

export interface BankApplyResponse {
  applied: number
  rejected: number
  results: BankApplyResult[]
}

export interface BankRevertResponse {
  status: 'reverted'
  entry_id: string
  restored: PaymentValues
  notes: string[]
}

export interface BankAppliedEntry {
  entry_id: string
  payment_id: number
  order_id: number
  order_number: string
  campus: string
  applied_at: string
  applied_by: string
  bank_row: number
  bank_date: string
  amount: number
  tier: BankTier
  before: PaymentValues
  after: PaymentValues
  current: PaymentValues
  reverted_at: string | null
  reverted_by: string
  can_revert: boolean
  blocked_reason: string
}

/** Writes only the listed rows in one transaction. Called only from a user click; never retried automatically. */
export async function applyBankReconcile(rows: BankApplyItem[], toleranceDays: number) {
  const { data } = await adminApi.post('/payments/bank-reconcile/apply/', { rows, tolerance_days: toleranceDays },
    { timeout: 60000 }) as unknown as { data: BankApplyResponse }
  return data
}

/** Restores one applied row; the server refuses when the payment changed after the apply. */
export async function revertBankReconcile(paymentId: number, entryId: string) {
  const { data } = await adminApi.post('/payments/bank-reconcile/revert/', { payment_id: paymentId, entry_id: entryId }) as
    unknown as { data: BankRevertResponse }
  return data
}

export async function fetchRecentBankApplies(limit = 50) {
  const { data } = await adminApi.get('/payments/bank-reconcile/applied/', { params: { limit } }) as
    unknown as { data: { entries: BankAppliedEntry[] } }
  return data.entries
}

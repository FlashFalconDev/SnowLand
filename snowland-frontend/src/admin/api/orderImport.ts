import adminApi from './axios'

export type OrderImportType = 'general' | 'photo'

export interface ImportIssue {
  row_number: number
  order_row_number?: number
  group_key: string
  level: 'ok' | 'warning' | 'error'
  code: string
  message_zh: string
  columns: string[]
}

export interface ImportOrderResult {
  row_number: number
  group_key: string
  status: 'ready' | 'error' | 'full' | 'created' | 'skipped' | 'failed'
  review_required?: boolean
  source_row_numbers?: number[]
  reviewed_by_id?: number
  reviewed_at?: string
  discarded?: boolean
  member?: ImportIssue
  member_choices?: { ref: string; label: string }[] | null
  can_defer_assignment?: boolean
  review_token?: string
  field_values?: Record<number, Record<string, string>>
  lesson_details?: {
    row_number: number
    date: string
    start: string
    end: string
    course: string
    resort: string
    coach: string | null
    duration_hours?: number
    course_fee?: number
    group?: number
    /** 匯入檔的「客人指定教練」欄有值：客人指定，與一般人工排定不同。 */
    designated?: boolean
    requested_coach?: string | null
  }[]
  lessons?: number
  amount?: number | null
  reported_amount?: number | null
  amount_difference?: number | null
  balance_amount?: number | null
  price_gap?: { expected_amount: number; balance_amount: number }
  lesson_amounts?: {
    row_number: number
    amount: number | null
    expected_amount: number | null
    balance_amount: number | null
    course_fee: number | null
    coach_fee: number | null
    addon_fee: number | null
  }[]
  issues: ImportIssue[]
  order_id?: number
  order_number?: string
  photo_mode?: 'attach' | 'standalone'
  booking_id?: number
  booking_date?: string
  booking_start_time?: string
  booking_end_time?: string
  booking_resort?: string
  main_addon_fee?: number | null
  expected_amount?: number | null
  overbooked?: boolean
  scheduling?: {
    row_number: number
    status: 'assigned' | 'pending_confirmation' | 'manual'
    reason?: string
  }[]
}

export interface ImportBatch {
  batch_id: number
  file_sha256: string
  status: 'previewed' | 'committed' | 'partial' | 'failed'
  summary: {
    import_type?: OrderImportType
    staging_version?: number
    pending?: number
    orders: number
    lessons: number
    amount: number
    errors: number
    full: number
    closed: number
    skipped_examples: number
    committable: number
    warning_orders: number
    blocked_orders: number
    skipped_full: number
    already_imported: number
    full_amount: number
    created?: number
    skipped?: number
    failed?: number
    expired?: boolean
  }
  row_results: ImportIssue[]
  order_results: ImportOrderResult[]
  commit_results?: ImportOrderResult[]
}

export async function downloadOrderImportTemplate(importType: OrderImportType) {
  return await adminApi.get('/order-import/template/', {
    params: { import_type: importType }, responseType: 'blob',
  }) as unknown as Blob
}

export async function previewOrderImport(file: File, importType: OrderImportType) {
  const body = new FormData()
  body.append('file', file)
  body.append('import_type', importType)
  const { data } = await adminApi.post('/order-import/preview/', body, {
    headers: { 'Content-Type': 'multipart/form-data' },
    timeout: 60000,
  }) as unknown as { data: ImportBatch }
  return data
}

export async function commitOrderImport(batchId: number, allowOverbook: boolean, reason: string) {
  const { data } = await adminApi.post('/order-import/commit/', {
    batch_id: batchId, confirm: true, allow_overbook: allowOverbook, overbook_reason: reason,
  }, { timeout: 180000 }) as unknown as { data: ImportBatch }
  return data
}

export type ImportEdit = { row_number: number; column: string; value: string; clear?: true }
export type ImportReview = {
  operation: 'edit' | 'confirm' | 'discard'
  row_number?: number
  edits?: ImportEdit[]
  allow_overbook?: boolean
  overbook_reason?: string
  member_choice?: string
  defer_assignment?: boolean
  review_token?: string
}

export async function reviewOrderImport(batchId: number, review: ImportReview) {
  const { data } = await adminApi.post('/order-import/review/', {
    batch_id: batchId, ...review,
  }, { timeout: 180000 }) as unknown as { data: ImportBatch }
  return data
}

export async function fetchPendingOrderImports() {
  const { data } = await adminApi.get('/order-import/pending/') as unknown as {
    data: { id: number; filename: string; created_at: string }[]
  }
  return data
}

export async function fetchOrderImport(batchId: number) {
  const { data } = await adminApi.get('/order-import/' + batchId + '/') as unknown as { data: ImportBatch }
  return data
}

export async function fetchOrderImportFields(batchId: number, rowNumber: number) {
  const { data } = await adminApi.get('/order-import/' + batchId + '/fields/', {
    params: { row_number: rowNumber },
  }) as unknown as { data: Record<number, Record<string, string>> }
  return data
}

export type ReconcileGrade =
  'confirmed' | 'key_mismatch' | 'likely_created' | 'needs_review' | 'name_only' | 'missing' | 'archived_only' | 'invalid'
export type ReconcileRole = 'key' | 'name' | 'date'
export type ReconcileColumns = Record<ReconcileRole, number | null>

export interface ReconcileOrder {
  id: number
  display_number: string
  order_number: string
  campus: string
  contact_name: string
  source_numbers: string[]
  dates: string[]
  cancelled_dates: string[]
  status: 'active' | 'partly_cancelled' | 'cancelled' | 'archived' | 'no_lessons'
  status_label: string
  archived: boolean
}

export interface ReconcileItem {
  grade: ReconcileGrade
  grade_label: string
  row_number: number
  row_numbers: number[]
  source_number: string
  name: string
  dates: string[]
  flags: 'cancelled'[]
  note: string
  orders: ReconcileOrder[]
}

export interface ReconcileResult {
  summary: { rows: number; orders: number; grades: Record<ReconcileGrade, number>; system_only: number }
  grade_labels: Record<ReconcileGrade, string>
  results: ReconcileItem[]
  system_only: ReconcileOrder[]
  system_only_truncated: boolean
  date_range: [string, string] | null
  columns: string[]
  used_columns: ReconcileColumns
  header_row: number | null
}

export type ReconcileInput = { file: File } | { text: string }

/** 唯讀：比對檔案或貼上的清單，不寫入任何資料。 */
export async function reconcileOrders(input: ReconcileInput, options: { columns?: ReconcileColumns | null; year?: number | null } = {}) {
  const body = new FormData()
  if ('file' in input) body.append('file', input.file)
  else body.append('text', input.text)
  if (options.columns) body.append('columns', JSON.stringify(options.columns))
  if (options.year) body.append('year', String(options.year))
  const { data } = await adminApi.post('/order-import/reconcile/', body, {
    headers: { 'Content-Type': 'multipart/form-data' },
    timeout: 120000,
  }) as unknown as { data: ReconcileResult }
  return data
}

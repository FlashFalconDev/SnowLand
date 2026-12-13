import adminApi from './axios'

export type ResetTextKey = 'subject' | 'intro' | 'button' | 'fallback_hint' | 'validity_line' | 'footer'
export type CopyEventKey = 'order_created' | 'payment_confirmed' | 'amendment_notice'

export type EmailPolicy = {
  texts: Record<ResetTextKey, string>
  defaults: Record<ResetTextKey, string>
  limits: Record<ResetTextKey, number>
  labels: Record<ResetTextKey, string>
  copy_emails: string[]
  copy_events: Record<CopyEventKey, boolean>
  copy_event_labels: Record<CopyEventKey, string>
  max_copy_emails: number
  updated_at: string | null
}

type Result<T> = { code: number; msg?: string; data: T }
const route = '/email-policy/'

export const resetTextKeys: ResetTextKey[] = ['subject', 'intro', 'button', 'fallback_hint', 'validity_line', 'footer']

export const fetchEmailPolicy = async () =>
  (await adminApi.get(route) as unknown as Result<EmailPolicy>).data

export const saveEmailPolicy = async (payload: Partial<Pick<EmailPolicy, 'texts' | 'copy_emails' | 'copy_events'>>) =>
  (await adminApi.put(route, payload) as unknown as Result<EmailPolicy>).data

export const previewEmailPolicy = async (texts: Partial<Record<ResetTextKey, string>>) =>
  (await adminApi.post(route + 'preview/', { texts }) as unknown as Result<{ subject: string; html: string }>).data

export const restoreEmailPolicy = async (key?: ResetTextKey) =>
  (await adminApi.post(route + 'restore/', key ? { key } : {}) as unknown as Result<EmailPolicy>).data

export function emailPolicyError(error: unknown) {
  const response = (error as { response?: { data?: { msg?: string } } } | null)?.response
  return response?.data?.msg || '操作結果未確認，請重新整理後再試。'
}

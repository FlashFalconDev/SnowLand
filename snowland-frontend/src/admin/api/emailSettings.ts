import adminApi from './axios'

export interface EmailSenderFields {
  from_email: string
  from_display_name: string
  smtp_host: string
  smtp_port: number
  smtp_mode: 'starttls' | 'ssl'
  smtp_user: string
}

export interface EmailSettingsStatus extends EmailSenderFields {
  enabled: boolean
  configured: boolean
  runtime_ready: boolean
  password_set: boolean
  tested: boolean
  updated_at: string | null
}

type EmailCandidate = EmailSenderFields & { updated_at: string | null; smtp_password?: string }
type EmailPatch = Partial<EmailCandidate> & { updated_at: string | null; enabled?: boolean; clear_password?: boolean }
type Result<T> = { code: number; msg?: string; data: T }
const route = '/email-settings/'

export const fetchEmailSettings = async () =>
  (await adminApi.get(route) as unknown as Result<EmailSettingsStatus>).data

export const saveEmailSettings = async (payload: EmailPatch) =>
  (await adminApi.patch(route, payload) as unknown as Result<EmailSettingsStatus>).data

export const testEmailSettings = (candidate: EmailCandidate) =>
  adminApi.post(route + 'test/', candidate, { timeout: 35000 }) as unknown as Promise<Result<{ updated_at: string }>>

export function emailSettingsError(error: unknown) {
  const response = (error as { response?: { status?: number; data?: { msg?: string } } } | null)?.response
  return {
    conflict: response?.status === 409,
    message: response?.data?.msg || '操作結果未確認，請查看收件匣或重新載入設定。',
  }
}
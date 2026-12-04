import { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { currentClientCode } from '@/utils/tenant'
import {
  emailSettingsError, fetchEmailSettings, saveEmailSettings, testEmailSettings,
  type EmailSenderFields, type EmailSettingsStatus,
} from '../api/emailSettings'

const field = 'block min-h-11 w-full rounded-lg border border-gray-300 bg-white px-3 dark:border-gray-600 dark:bg-gray-900'
const secondary = 'min-h-11 rounded-lg border border-gray-300 px-4 py-2 font-medium disabled:opacity-50 dark:border-gray-600'
const primary = 'min-h-11 rounded-lg bg-violet-600 px-4 py-2 font-semibold text-white hover:bg-violet-700 disabled:opacity-50'

function senderFields(status: EmailSettingsStatus): EmailSenderFields {
  const { from_email, from_display_name, smtp_host, smtp_port, smtp_mode, smtp_user } = status
  return { from_email, from_display_name, smtp_host, smtp_port, smtp_mode, smtp_user }
}

function EmailSettingsForm({
  initial, onSaved, reload,
}: {
  initial: EmailSettingsStatus
  onSaved: (data: EmailSettingsStatus) => void
  reload: () => void
}) {
  const [saved, setSaved] = useState(initial)
  const [draft, setDraft] = useState(senderFields(initial))
  const [password, setPassword] = useState('')
  const [enabled, setEnabled] = useState(initial.enabled)
  const [version, setVersion] = useState(initial.updated_at)
  const [draftTested, setDraftTested] = useState(false)
  const [busy, setBusy] = useState<'test' | 'save' | 'clear' | null>(null)
  const [feedback, setFeedback] = useState<{ message: string; error?: boolean; conflict?: boolean }>()
  const [confirmClear, setConfirmClear] = useState(false)

  const hasPassword = /[^ ]/.test(password)
  const changed = Object.entries(draft).some(([key, value]) => saved[key as keyof EmailSenderFields] !== value)
    || hasPassword
  const canEnable = saved.runtime_ready && (draftTested || (!changed && saved.tested))
  const dirty = changed || enabled !== saved.enabled
  const activeState = !saved.configured ? '尚未設定' : saved.enabled ? '已啟用' : '已停用'
  const candidate = { ...draft, updated_at: version, ...(hasPassword ? { smtp_password: password } : {}) }

  function invalidateTest() {
    setDraftTested(false)
    setFeedback(undefined)
  }
  function updateDraft(fields: Partial<EmailSenderFields>) {
    setDraft({ ...draft, ...fields })
    setEnabled(false)
    invalidateTest()
  }

  async function submit(action: 'test' | 'save' | 'clear') {
    setBusy(action)
    setFeedback(undefined)
    try {
      if (action === 'test') {
        const result = await testEmailSettings(candidate)
        setVersion(result.data.updated_at)
        setDraftTested(true)
        setFeedback({ message: result.msg || 'SMTP 已接受，請查收' })
      } else {
        const result = await saveEmailSettings(action === 'clear'
          ? { updated_at: version, clear_password: true }
          : { ...candidate, enabled })
        setSaved(result)
        onSaved(result)
        setDraft(senderFields(result))
        setVersion(result.updated_at)
        setPassword('')
        setEnabled(result.enabled)
        setDraftTested(false)
        setConfirmClear(false)
        setFeedback({ message: action === 'clear' ? '密碼已清除，寄件已停用。' : '寄件設定已儲存。' })
      }
    } catch (error) {
      setFeedback({ ...emailSettingsError(error), error: true })
    } finally {
      setBusy(null)
    }
  }

  return <form
    className="space-y-5 rounded-xl border border-gray-200 bg-white p-4 text-sm dark:border-gray-700 dark:bg-gray-800 sm:p-6"
    onSubmit={event => { event.preventDefault(); if (dirty && !busy && !feedback?.conflict) void submit('save') }}
  >
    <div className="space-y-1">
      <p className="font-semibold">目前寄件狀態　{activeState}</p>
      {!saved.runtime_ready && <p role="alert" className="text-amber-800 dark:text-amber-300">寄件服務設定尚未就緒，請聯絡管理員</p>}
    </div>

    <fieldset disabled={Boolean(busy || feedback?.conflict)} className="grid gap-4 sm:grid-cols-2">
      <label className="space-y-1">寄件信箱
        <input className={field} type="email" autoComplete="off" maxLength={254} value={draft.from_email}
          onChange={event => updateDraft({ from_email: event.target.value })} />
        <span className="block text-gray-500 dark:text-gray-400">請填 Google 登入信箱或 Workspace 已授權的別名。</span>
      </label>
      <label className="space-y-1">寄件者顯示名稱
        <input className={field} maxLength={120} value={draft.from_display_name}
          onChange={event => updateDraft({ from_display_name: event.target.value })} />
      </label>
      <label className="space-y-1">SMTP 主機
        <input className={field} maxLength={253} autoComplete="off" value={draft.smtp_host}
          onChange={event => updateDraft({ smtp_host: event.target.value })} />
      </label>
      <div className="grid grid-cols-2 gap-3">
        <label className="space-y-1">加密方式
          <select className={field} value={draft.smtp_mode} onChange={event => {
            const smtp_mode = event.target.value === 'ssl' ? 'ssl' : 'starttls'
            updateDraft({ smtp_mode, smtp_port: smtp_mode === 'ssl' ? 465 : 587 })
          }}>
            <option value="starttls">STARTTLS</option>
            <option value="ssl">SSL</option>
          </select>
        </label>
        <label className="space-y-1">連接埠
          <input className={field} type="number" min={1} max={65535} step={1} value={draft.smtp_port || ''}
            onChange={event => updateDraft({ smtp_port: Number(event.target.value) })} />
        </label>
      </div>
      <label className="space-y-1">SMTP 登入帳號
        <input className={field} type="email" autoComplete="off" maxLength={254} value={draft.smtp_user}
          onChange={event => updateDraft({ smtp_user: event.target.value })} />
      </label>
      <label className="space-y-1">SMTP 密碼
        <input className={field} type="password" autoComplete="new-password" maxLength={512} value={password}
          placeholder={saved.password_set ? '已設定' : undefined} onChange={event => {
            setPassword(event.target.value)
            setEnabled(false)
            invalidateTest()
          }} />
        <span className="block text-gray-500 dark:text-gray-400">
          {saved.password_set && '已設定，留白會沿用。變更連線設定或帳號時請重新輸入。'}
          請使用 16 碼應用程式密碼，不要貼到聊天。
        </span>
      </label>
      <div className="space-y-2 border-t border-gray-200 pt-4 dark:border-gray-700 sm:col-span-2">
        <label className="flex min-h-8 items-center gap-2 font-medium">
          <input type="checkbox" role="switch" className="h-4 w-4 accent-violet-600"
            checked={enabled} disabled={!enabled && !canEnable}
            onChange={event => setEnabled(event.target.checked)} />
          啟用租戶寄件
        </label>
        <p className="text-gray-500 dark:text-gray-400">{canEnable ? '目前設定已通過測試。' : '請先用目前設定完成測試寄送。'}</p>
        <p className="break-all">測試信收件對象　{draft.from_email.trim() || '請先填寫寄件信箱'}</p>
        <p className="text-gray-500 dark:text-gray-400">測試後請查收。儲存後才會套用寄件設定。</p>
        {saved.enabled && !enabled && <p role="status" className="font-medium text-amber-800 dark:text-amber-300">
          {canEnable ? '儲存後將停用寄件。如要保持啟用，請先勾選「啟用租戶寄件」。'
            : '儲存後將停用寄件，需重新測試才能再啟用。'}
        </p>}
        <div className="flex flex-wrap gap-2">
          <button className={secondary} type="button" disabled={!saved.runtime_ready || !draft.from_email.trim()}
            onClick={() => void submit('test')}>{busy === 'test' ? '寄送中…' : '測試寄送'}</button>
          <button type="submit" className={primary} disabled={!dirty}>
            {busy === 'save' ? '儲存中…' : '儲存設定'}
          </button>
          {saved.password_set && <button className={secondary} type="button" onClick={() => setConfirmClear(true)}>
            清除密碼
          </button>}
        </div>
        {confirmClear && <div className="space-y-2 rounded-lg bg-amber-50 p-3 dark:bg-amber-950">
          <p>清除已存密碼後，租戶寄件會立即停用。</p>
          <div className="flex flex-wrap gap-2">
            <button className={secondary} type="button" onClick={() => setConfirmClear(false)}>取消</button>
            <button className={secondary} type="button" onClick={() => void submit('clear')}>
              {busy === 'clear' ? '清除中…' : '確認清除'}
            </button>
          </div>
        </div>}
      </div>
    </fieldset>
    {feedback && <p role={feedback.error ? 'alert' : 'status'}
      className={feedback.error ? 'text-red-700 dark:text-red-300' : 'text-emerald-700 dark:text-emerald-300'}>
      {feedback.message}
    </p>}
    {feedback?.conflict && <button type="button" className={secondary} onClick={reload}>重新載入設定</button>}
  </form>
}

export default function EmailSettingsPage() {
  const tenant = currentClientCode()
  const key = ['admin', tenant, 'email-settings']
  const cache = useQueryClient()
  const [revision, setRevision] = useState(0)
  const query = useQuery({ queryKey: key, queryFn: fetchEmailSettings, retry: false, gcTime: 0, refetchOnWindowFocus: false })

  async function reload() {
    const result = await query.refetch()
    if (result.isSuccess) setRevision(previous => previous + 1)
  }

  return <div className="max-w-4xl space-y-4 text-gray-900 dark:text-gray-100">
    <h1 className="text-2xl font-bold">寄件信箱設定</h1>
    {query.isPending && <p role="status">讀取寄件設定…</p>}
    {query.isError && <div className="space-y-2">
      <p role="alert">無法讀取寄件設定，請確認登入及職位權限。</p>
      <button className={secondary} type="button" onClick={() => void reload()}>重新載入設定</button>
    </div>}
    {query.isSuccess && <EmailSettingsForm key={tenant + ':' + revision} initial={query.data}
      onSaved={data => cache.setQueryData(key, data)} reload={() => void reload()} />}
  </div>
}
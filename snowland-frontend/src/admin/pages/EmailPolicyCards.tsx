import { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { currentClientCode } from '@/utils/tenant'
import {
  emailPolicyError, fetchEmailPolicy, previewEmailPolicy, resetTextKeys, restoreEmailPolicy, saveEmailPolicy,
  type CopyEventKey, type EmailPolicy, type ResetTextKey,
} from '../api/emailPolicy'

const card = 'space-y-4 rounded-xl border border-gray-200 bg-white p-4 text-sm dark:border-gray-700 dark:bg-gray-800 sm:p-6'
const field = 'block min-h-11 w-full rounded-lg border border-gray-300 bg-white px-3 dark:border-gray-600 dark:bg-gray-900'
const secondary = 'min-h-11 rounded-lg border border-gray-300 px-4 py-2 font-medium disabled:opacity-50 dark:border-gray-600'
const primary = 'min-h-11 rounded-lg bg-violet-600 px-4 py-2 font-semibold text-white hover:bg-violet-700 disabled:opacity-50'

type Feedback = { message: string; error?: boolean }

function Feedback({ value }: { value?: Feedback }) {
  if (!value) return null
  return <p role={value.error ? 'alert' : 'status'}
    className={value.error ? 'text-red-700 dark:text-red-300' : 'text-emerald-700 dark:text-emerald-300'}>{value.message}</p>
}

export function ResetTextCard({ policy, onSaved }: { policy: EmailPolicy; onSaved: (next: EmailPolicy) => void }) {
  const [texts, setTexts] = useState<Record<ResetTextKey, string>>(policy.texts)
  const [busy, setBusy] = useState<string | null>(null)
  const [feedback, setFeedback] = useState<Feedback>()
  const [preview, setPreview] = useState<{ subject: string; html: string }>()

  async function run(action: string, job: () => Promise<void>) {
    setBusy(action)
    setFeedback(undefined)
    try { await job() } catch (error) { setFeedback({ message: emailPolicyError(error), error: true }) } finally { setBusy(null) }
  }
  const apply = (next: EmailPolicy) => { setTexts(next.texts); onSaved(next) }

  return <section aria-label="忘記密碼信文字" className={card}>
    <div className="space-y-1">
      <h2 className="text-lg font-semibold">忘記密碼信文字</h2>
      <p className="text-gray-500 dark:text-gray-400">
        只能改下列純文字。可用變數：{'{brand}'}（品牌名稱）、{'{validity}'}（有效期限）。留空使用預設；不可含網址、換行或 &lt; &gt;。
        問候語、重設連結與信件版面由系統控制。
      </p>
    </div>
    <div className="space-y-4">
      {resetTextKeys.map(key => <div key={key} className="space-y-1">
        <label className="block font-medium" htmlFor={`reset-text-${key}`}>{policy.labels[key]}</label>
        <div className="flex flex-wrap gap-2">
          <input id={`reset-text-${key}`} className={`${field} flex-1`} maxLength={policy.limits[key]} value={texts[key]}
            placeholder={policy.defaults[key]} onChange={event => setTexts({ ...texts, [key]: event.target.value })} />
          <button type="button" className={secondary} disabled={Boolean(busy)}
            onClick={() => void run('restore-' + key, async () => {
              apply(await restoreEmailPolicy(key)); setFeedback({ message: `「${policy.labels[key]}」已還原預設。` })
            })}>還原預設</button>
        </div>
        {key === 'validity_line' && <span className="block text-gray-500 dark:text-gray-400">必須保留 {'{validity}'}。</span>}
      </div>)}
    </div>
    <div className="flex flex-wrap gap-2">
      <button type="button" className={secondary} disabled={Boolean(busy)}
        onClick={() => void run('preview', async () => { setPreview(await previewEmailPolicy(texts)) })}>
        {busy === 'preview' ? '產生中…' : '預覽（不寄信）'}</button>
      <button type="button" className={primary} disabled={Boolean(busy)}
        onClick={() => void run('save', async () => {
          apply(await saveEmailPolicy({ texts })); setFeedback({ message: '忘記密碼信文字已儲存。' })
        })}>{busy === 'save' ? '儲存中…' : '儲存文字'}</button>
      <button type="button" className={secondary} disabled={Boolean(busy)}
        onClick={() => void run('restore-all', async () => {
          apply(await restoreEmailPolicy()); setFeedback({ message: '已全部還原預設。' })
        })}>全部還原預設</button>
    </div>
    <Feedback value={feedback} />
    {preview && <div className="space-y-1">
      <p className="font-medium">預覽標題：{preview.subject}</p>
      <iframe title="忘記密碼信預覽" sandbox="" srcDoc={preview.html}
        className="h-[560px] w-full rounded-lg border border-gray-300 bg-white dark:border-gray-600" />
    </div>}
  </section>
}

export function CopyRecipientsCard({ policy, onSaved }: { policy: EmailPolicy; onSaved: (next: EmailPolicy) => void }) {
  const max = policy.max_copy_emails
  const slots = (list: string[]) => Array.from({ length: max }, (_, index) => list[index] ?? '')
  const [emails, setEmails] = useState(slots(policy.copy_emails))
  const [events, setEvents] = useState(policy.copy_events)
  const [busy, setBusy] = useState(false)
  const [feedback, setFeedback] = useState<Feedback>()

  async function save() {
    setBusy(true)
    setFeedback(undefined)
    try {
      const next = await saveEmailPolicy({ copy_emails: emails.map(item => item.trim()).filter(Boolean), copy_events: events })
      setEmails(slots(next.copy_emails))
      setEvents(next.copy_events)
      onSaved(next)
      setFeedback({ message: '副本收件信箱已儲存。' })
    } catch (error) {
      setFeedback({ message: emailPolicyError(error), error: true })
    } finally { setBusy(false) }
  }

  return <section aria-label="副本收件信箱" className={card}>
    <div className="space-y-1">
      <h2 className="text-lg font-semibold">副本收件信箱</h2>
      <p className="text-gray-500 dark:text-gray-400">
        以密件副本（BCC）寄出，客人看不到這些信箱。最多 {max} 個；副本內容可能含訂單與付款連結，請只填可信任的信箱。
        忘記密碼信、課前提醒與後台手動寄信不會有副本。
      </p>
    </div>
    <div className="grid gap-3 sm:grid-cols-3">
      {emails.map((value, index) => <label key={index} className="space-y-1">副本信箱 {index + 1}
        <input className={field} type="email" autoComplete="off" maxLength={200} value={value}
          onChange={event => setEmails(emails.map((item, at) => at === index ? event.target.value : item))} />
      </label>)}
    </div>
    <fieldset className="space-y-1">
      <legend className="font-medium">哪些信要寄副本</legend>
      {(Object.keys(policy.copy_event_labels) as CopyEventKey[]).map(key => <label key={key} className="flex min-h-11 items-center gap-3">
        <input type="checkbox" checked={events[key]} onChange={event => setEvents({ ...events, [key]: event.target.checked })} />
        {policy.copy_event_labels[key]}
      </label>)}
    </fieldset>
    <div><button type="button" className={primary} disabled={busy} onClick={() => void save()}>
      {busy ? '儲存中…' : '儲存副本設定'}</button></div>
    <Feedback value={feedback} />
  </section>
}

export default function EmailPolicyCards() {
  const tenant = currentClientCode()
  const key = ['admin', tenant, 'email-policy']
  const cache = useQueryClient()
  const query = useQuery({ queryKey: key, queryFn: fetchEmailPolicy, retry: false, gcTime: 0, refetchOnWindowFocus: false })
  const onSaved = (next: EmailPolicy) => cache.setQueryData(key, next)

  if (query.isPending) return <p role="status">讀取信件文字與副本設定…</p>
  if (query.isError) return <div className="space-y-2">
    <p role="alert">無法讀取信件文字與副本設定，請確認登入及職位權限。</p>
    <button className={secondary} type="button" onClick={() => void query.refetch()}>重新載入</button>
  </div>
  return <div className="space-y-4">
    <ResetTextCard key={tenant} policy={query.data} onSaved={onSaved} />
    <CopyRecipientsCard key={tenant} policy={query.data} onSaved={onSaved} />
  </div>
}

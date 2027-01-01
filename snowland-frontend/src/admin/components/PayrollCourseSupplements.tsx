import { useState } from 'react'
import type { AxiosError } from 'axios'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { fetchCourseSupplements, verifyCourseSupplement } from '../api/operations'

const awardLabels = { specified: '指定費', assistance: '裝備協助費' } as const
const awardKinds = ['specified', 'assistance'] as const

export default function PayrollCourseSupplements({ statementId }: { statementId: number }) {
  const cache = useQueryClient()
  const key = ['admin', 'payroll-course-supplements', statementId]
  const { data, isPending, isError, refetch } = useQuery({ queryKey: key, queryFn: () => fetchCourseSupplements(statementId) })
  const [booking, setBooking] = useState('')
  const [amount, setAmount] = useState('')
  const [note, setNote] = useState('')
  const [verified, setVerified] = useState(false)
  const [awardKeys, setAwardKeys] = useState<string[]>([])
  const lesson = data?.bookings.find(row => String(row.id) === booking)
  const options = lesson?.award_options ?? []
  const included = options.filter(award => awardKeys.includes(award.key))
  const awardsChanged = awardKeys.length !== included.length
  const minimum = (lesson?.hourly_amount ?? 0) + included.reduce((sum, award) => sum + award.amount, 0)
  const feesOnly = lesson?.fees_only === true
  const excluded = awardKinds.filter(kind => !included.some(award => award.kind === kind)).map(kind => awardLabels[kind])
  const save = useMutation({
    mutationFn: () => verifyCourseSupplement(statementId, { booking_id: Number(booking), amount: Number(amount), note: note.trim(), verified, award_keys: awardKeys, fees_only: feesOnly }),
    onSuccess: async () => {
      setBooking(''); setAmount(''); setNote(''); setVerified(false); setAwardKeys([])
      await cache.invalidateQueries({ queryKey: key })
    },
    onError: async error => {
      if ((error as AxiosError).response?.status === 409) await cache.invalidateQueries({ queryKey: key })
    },
  })
  const error = save.error as AxiosError<{ msg?: string }> | null
  const inputClass = 'mt-1 min-h-11 w-full rounded border border-gray-300 bg-transparent px-2 dark:border-gray-600'
  return <section className="my-3 space-y-3 rounded-lg border border-gray-200 p-3 dark:border-gray-700" aria-label="原期補計核對">
    <h3 className="text-sm font-semibold">原期補計核對</h3>
    <p className="text-sm text-gray-600 dark:text-gray-300">財務核對後保留補計紀錄，發放與帳務由財務另行處理。</p>
    {isPending && <p role="status" className="text-sm">載入補計紀錄…</p>}
    {isError && <p role="alert" className="text-sm text-red-700">無法載入補計紀錄。<button type="button" className="min-h-11 underline" onClick={() => void refetch()}>重試</button></p>}
    {data?.records && data.records.length > 0 && <ul className="space-y-2 text-sm">{data.records.map(record => <li key={record.id} className="break-words border-b border-gray-200 py-2 dark:border-gray-700">
      {record.lesson ? `${record.lesson.date} ${record.lesson.start_time.slice(0, 5)} · ${record.lesson.name || `堂次 ${record.booking_id}`} · ${record.lesson.order_number}` : `堂次 ${record.booking_id}`} · NT$ {record.amount.toLocaleString()} · 核對人員 {record.verified_by || record.verified_by_id} · {new Date(record.verified_at).toLocaleString('zh-TW', { timeZone: 'Asia/Taipei' })}
      <p>{record.note}</p>
      {!!record.included_awards?.length && <ul aria-label="已含的一次性費用">{record.included_awards.map(award =>
        <li key={award.key}>{awardLabels[award.kind]} NT$ {award.amount.toLocaleString()}</li>,
      )}</ul>}
    </li>)}</ul>}
    {data && (data.bookings.length ? <form className="space-y-2" onSubmit={event => { event.preventDefault(); save.mutate() }}>
      <label className="block text-sm">原期未列薪的堂次<select className={inputClass} value={booking} disabled={save.isPending} onChange={e => { setBooking(e.target.value); setAwardKeys([]) }}>
        <option value="">選擇堂次</option>{data.bookings.map(lesson => <option key={lesson.id} value={lesson.id}>{lesson.date} {lesson.start_time.slice(0, 5)} · {lesson.name || `堂次 ${lesson.id}`} · {lesson.order_number}{lesson.fees_only ? '（只補費用）' : ''}</option>)}
      </select></label>
      {!!options.length && <fieldset className="space-y-1 rounded border border-gray-200 p-2 text-sm dark:border-gray-700">
        <legend>原期未列入的一次性費用</legend>
        {options.map(award => <label key={award.key} className="flex min-h-11 flex-wrap items-center gap-x-2">
          <input type="checkbox" checked={included.some(item => item.key === award.key)} disabled={save.isPending}
            onChange={event => setAwardKeys(keys => event.target.checked ? [...keys, award.key] : keys.filter(key => key !== award.key))} />
          {awardLabels[award.kind]} NT$ {award.amount.toLocaleString()}，已加進這次補計金額
        </label>)}
      </fieldset>}
      {feesOnly && <p className="text-sm text-gray-600 dark:text-gray-300">本堂時薪已核對，本次只補勾選的費用。</p>}
      {!feesOnly && lesson?.hourly_amount != null && <p className="text-sm">時薪參考額 NT$ {lesson.hourly_amount.toLocaleString()}</p>}
      {!!lesson && !!excluded.length && <p className="text-sm text-gray-600 dark:text-gray-300">這次不含{excluded.join('／')}。</p>}
      {included.length < options.length && <p className="text-sm text-gray-600 dark:text-gray-300">沒勾的費用登記後會留在這張清單，可再選「只補費用」登記。</p>}
      {awardsChanged && <p role="alert" className="text-sm text-red-700 dark:text-red-300">
        可補計費用已變更，請重新選取並核對總額。
        <button type="button" className="ml-2 min-h-11 underline" onClick={() => { setAwardKeys([]); setAmount('') }}>重新核對</button>
      </p>}
      <label className="block text-sm">補計金額（NT$）<input className={inputClass} type="number" min={1} max={10000000} step={1} value={amount} disabled={save.isPending} onChange={e => setAmount(e.target.value)} /></label>
      {!!included.length && Number(amount) > 0 && Number(amount) < minimum &&
        <p role="status" className="text-sm text-amber-800 dark:text-amber-300">補計總額低於{lesson?.hourly_amount != null ? '時薪與' : ''}勾選項目的合計 NT$ {minimum.toLocaleString()}，請再核對。</p>}
      <label className="block text-sm">財務核對說明<input className={inputClass} maxLength={200} value={note} disabled={save.isPending} onChange={e => setNote(e.target.value)} /></label>
      <label className="flex min-h-11 items-center gap-2 text-sm"><input type="checkbox" checked={verified} disabled={save.isPending} onChange={e => setVerified(e.target.checked)} />已核對原薪資與本堂補計金額</label>
      <button type="submit" disabled={save.isPending || !verified || !lesson || (feesOnly && !included.length) || awardsChanged || !Number.isInteger(Number(amount)) || Number(amount) < 1 || Number(amount) > 10000000 || !note.trim()}
        className="min-h-11 rounded bg-violet-700 px-3 text-sm font-semibold text-white disabled:opacity-40">{save.isPending ? '儲存中…' : '登記補計核對'}</button>
    </form> : <p className="text-sm">這張薪資單沒有可登記的未列薪堂次。</p>)}
    {save.isSuccess && <p role="status" className="text-sm text-emerald-700">補計核對已登記。</p>}
    {error && <p role="alert" className="text-sm text-red-700">{error.response?.data?.msg || '補計核對未登記，請重新核對後再試。'}</p>}
  </section>
}

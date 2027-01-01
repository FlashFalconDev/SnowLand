import { useState } from 'react'
import type { AxiosError } from 'axios'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { fetchCourseSupplements, verifyCourseSupplement } from '../api/operations'

export default function PayrollCourseSupplements({ statementId }: { statementId: number }) {
  const cache = useQueryClient()
  const key = ['admin', 'payroll-course-supplements', statementId]
  const { data, isPending, isError, refetch } = useQuery({ queryKey: key, queryFn: () => fetchCourseSupplements(statementId) })
  const [booking, setBooking] = useState('')
  const [amount, setAmount] = useState('')
  const [note, setNote] = useState('')
  const [verified, setVerified] = useState(false)
  const save = useMutation({
    mutationFn: () => verifyCourseSupplement(statementId, { booking_id: Number(booking), amount: Number(amount), note: note.trim(), verified }),
    onSuccess: async () => {
      setBooking(''); setAmount(''); setNote(''); setVerified(false)
      await cache.invalidateQueries({ queryKey: key })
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
      堂次 {record.booking_id} · NT$ {record.amount.toLocaleString()} · 核對人員 {record.verified_by_id} · {new Date(record.verified_at).toLocaleString('zh-TW', { timeZone: 'Asia/Taipei' })}
      <p>{record.note}</p>
    </li>)}</ul>}
    {data && (data.bookings.length ? <form className="space-y-2" onSubmit={event => { event.preventDefault(); save.mutate() }}>
      <p className="text-sm text-gray-600 dark:text-gray-300">整組課都在已結算月份才補登時，清單只列堂次。指定費與裝備協助費不會自動計入，請財務核對後自行加到補計金額。</p>
      <label className="block text-sm">原期未列薪的堂次<select className={inputClass} value={booking} disabled={save.isPending} onChange={e => setBooking(e.target.value)}>
        <option value="">選擇堂次</option>{data.bookings.map(lesson => <option key={lesson.id} value={lesson.id}>{lesson.date} {lesson.start_time.slice(0, 5)} · {lesson.name || `堂次 ${lesson.id}`}</option>)}
      </select></label>
      <label className="block text-sm">補計金額（NT$）<input className={inputClass} type="number" min={1} max={10000000} step={1} value={amount} disabled={save.isPending} onChange={e => setAmount(e.target.value)} /></label>
      <label className="block text-sm">財務核對說明<input className={inputClass} maxLength={200} value={note} disabled={save.isPending} onChange={e => setNote(e.target.value)} /></label>
      <label className="flex min-h-11 items-center gap-2 text-sm"><input type="checkbox" checked={verified} disabled={save.isPending} onChange={e => setVerified(e.target.checked)} />已核對原薪資與本堂補計金額</label>
      <button type="submit" disabled={save.isPending || !verified || !booking || !Number.isInteger(Number(amount)) || Number(amount) < 1 || Number(amount) > 10000000 || !note.trim()}
        className="min-h-11 rounded bg-violet-700 px-3 text-sm font-semibold text-white disabled:opacity-40">{save.isPending ? '儲存中…' : '登記補計核對'}</button>
    </form> : <p className="text-sm">這張薪資單沒有可登記的未列薪堂次。</p>)}
    {save.isSuccess && <p role="status" className="text-sm text-emerald-700">補計核對已登記。</p>}
    {error && <p role="alert" className="text-sm text-red-700">{error.response?.data?.msg || '補計核對未登記，請重新核對後再試。'}</p>}
  </section>
}

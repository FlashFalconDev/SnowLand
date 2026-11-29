import { useId, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { isAxiosError } from 'axios'
import { fetchOrderReferrer, orderReferrerKey, referralReportKey, saveOrderReferrer, type OrderReferrer } from '../api/referralFees'
import { useNotification } from '../context'

export default function OrderReferrerPanel({ orderId, referral }: { orderId: number; referral: OrderReferrer }) {
  const queryClient = useQueryClient()
  const notify = useNotification()
  const selectId = useId()
  const reasonId = useId()
  const [selected, setSelected] = useState<string | null>(null)
  const [reason, setReason] = useState('')
  const choices = useQuery({
    queryKey: orderReferrerKey(orderId), queryFn: () => fetchOrderReferrer(orderId), enabled: !referral.blocked_reason,
  })
  const current = referral.blocked_reason ? referral : choices.data ?? referral
  const savedId = String(current.referral_user_id ?? '')
  const value = selected ?? savedId
  const save = useMutation({
    mutationFn: () => saveOrderReferrer(orderId, value ? Number(value) : null, reason.trim()),
    onSuccess: async response => {
      if (choices.data) queryClient.setQueryData(orderReferrerKey(orderId), { ...choices.data, ...response.data })
      setSelected(null)
      setReason('')
      notify.success(response.msg)
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['admin', 'orders'] }),
        queryClient.invalidateQueries({ queryKey: ['admin', 'payroll'] }),
        queryClient.invalidateQueries({ queryKey: ['admin', 'payroll-coaches'] }),
        queryClient.invalidateQueries({ queryKey: referralReportKey }),
        queryClient.invalidateQueries({ queryKey: orderReferrerKey(orderId) }),
      ])
    },
  })
  const feedback = isAxiosError<{ msg?: string; detail?: string | string[] }>(save.error) ? save.error.response?.data : undefined
  const error = feedback?.msg || (Array.isArray(feedback?.detail) ? feedback.detail.join(' ') : feedback?.detail)
  const blocked = current.blocked_reason
  const candidates = choices.data?.candidates ?? []
  const field = 'min-h-11 w-full rounded-lg border border-gray-300 bg-white px-3 py-2 text-sm dark:border-gray-600 dark:bg-gray-800'

  return <section className="mt-3 space-y-2 border-t border-gray-200 pt-3 dark:border-gray-600">
    <h3 className="font-medium">教練現金介紹費</h3>
    <p className="text-xs text-gray-600 dark:text-gray-300">介紹人領取的現金介紹費由薪資結算。會員推薦紅利另由會員制度處理。</p>
    <p>目前介紹人：{current.referral_name || '未登記'}</p>
    {blocked ? <p role="status" className="text-sm text-amber-700 dark:text-amber-300">{blocked}</p>
      : <div className="space-y-2" aria-busy={choices.isPending || save.isPending}>
        {choices.isError && <p role="alert">無法載入合資格教練。 <button type="button" className="underline" onClick={() => choices.refetch()}>重試</button></p>}
        <label className="block" htmlFor={selectId}>介紹人</label>
        <select id={selectId} className={field} value={value} disabled={choices.isPending || choices.isError || save.isPending}
          onChange={event => { setSelected(event.target.value); save.reset() }}>
          <option value="">未登記</option>
          {savedId && !candidates.some(candidate => String(candidate.id) === savedId) &&
            <option value={savedId} disabled>{current.referral_name}（待核對資格）</option>}
          {candidates.map(candidate => <option key={candidate.id} value={candidate.id}>{candidate.name}</option>)}
        </select>
        {value !== savedId && <>
          <label className="block" htmlFor={reasonId}>變更原因（必填）</label>
          <textarea id={reasonId} className={field} rows={2} maxLength={500} value={reason} disabled={save.isPending}
            onChange={event => { setReason(event.target.value); save.reset() }} />
          <button type="button" disabled={!reason.trim() || save.isPending || choices.isError} onClick={() => save.mutate()}
            className="min-h-11 rounded-lg bg-violet-600 px-4 text-sm font-medium text-white disabled:opacity-50">
            {save.isPending ? '儲存中…' : '儲存介紹人'}
          </button>
        </>}
        {save.isError && <p role="alert" className="text-sm text-red-700 dark:text-red-300">{error || '介紹人儲存失敗，請重試。'}</p>}
      </div>}
  </section>
}

import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { campusScopeKey, currentClientCode } from '@/utils/tenant'
import adminApi from '../api/axios'

type Result<T> = { data: T }
export type RecipientNameState = {
  name: string; address: string; address_source: string; can_confirm: boolean
  confirmed: boolean; needs_reconfirm: boolean; confirmed_at: string | null; confirmed_by: string
  copy_recipients_present: boolean
  version: string
}
const button = 'min-h-11 rounded-lg border border-violet-300 px-3 py-2 text-sm font-semibold text-violet-700 disabled:opacity-50 dark:text-violet-300'
const errorMessage = (error: unknown) => {
  const response = (error as { response?: { data?: { msg?: string; detail?: string } } } | null)?.response
  return response?.data?.msg || response?.data?.detail || '操作失敗，請重新整理後再試。'
}

/** Per order, staff confirm the shown name belongs to whoever actually receives the payment Email. Never preselected. */
export function PaymentRecipientNamePanel({ orderId }: { orderId: number }) {
  const cache = useQueryClient()
  const client = currentClientCode()
  const campus = localStorage.getItem(campusScopeKey(client)) || 'all'
  const key = ['admin', client, 'payment-recipient-name', campus, orderId]
  const route = `/orders/${orderId}/payment-recipient-name/`
  const [checked, setChecked] = useState('')
  const query = useQuery({
    queryKey: key, retry: false, gcTime: 0, staleTime: 0,
    queryFn: async () => (await adminApi.get(route) as unknown as Result<RecipientNameState>).data,
  })
  const done = (data?: RecipientNameState) => { setChecked(''); if (data) cache.setQueryData(key, data) }
  const confirm = useMutation({
    mutationFn: async (shown: RecipientNameState) =>
      (await adminApi.put(route, { name: shown.name, address: shown.address, version: shown.version, confirm: true }) as unknown as Result<RecipientNameState>).data,
    onSuccess: done,
    onError: () => { setChecked(''); void cache.invalidateQueries({ queryKey: key }) },
  })
  const withdraw = useMutation({
    mutationFn: async () => (await adminApi.delete(route) as unknown as Result<RecipientNameState>).data,
    onSuccess: done,
  })
  const data = query.data
  // The box belongs to exactly the name, address and recipient version on screen; any change on reload clears it.
  const token = data ? `${data.name}|${data.address}|${data.version}` : ''
  const ticked = !!data && checked === token
  // The API exposes one optional recipient-name confirmation per order.
  const awaitingSelection = !query.isLoading && !query.isError && data?.can_confirm && !data.confirmed
  const content = <>
    {query.isLoading ? <p role="status">讀取中…</p> : query.isError ? <p role="alert">無法讀取本單的收件人資料。</p> : data && <>
      <p>要確認的姓名：<strong>{data.name || '（此訂單帳號沒有姓名）'}</strong></p>
      <p>實際收件地址：<strong>{data.address || '（沒有有效的收件地址）'}</strong>{data.address_source && <span>（來源：{data.address_source}）</span>}</p>
      <p className="text-gray-500">只有你確認此姓名就是這個地址的收件本人，範本勾選「顯示姓名」時才會寫入信件。相同電郵、帳號或自填資料都不會自動確認。</p>
      {data.copy_recipients_present && <p role="note">此學校設有副本收件人，同一封信不會顯示姓名。</p>}
      {data.confirmed ? <>
        <p role="status">已確認{data.confirmed_by && `（${data.confirmed_by}）`}。姓名或收件地址一有變動就需要重新確認。</p>
        <button type="button" className={button} disabled={withdraw.isPending} onClick={() => withdraw.mutate()}>撤銷確認</button>
      </> : data.can_confirm ? <>
        {data.needs_reconfirm && <p role="alert">姓名或收件地址已變動，先前的確認已失效，信件暫不顯示姓名。請重新確認。</p>}
        <label className="flex items-start gap-2">
          <input type="checkbox" className="mt-1 h-5 w-5" checked={ticked} onChange={event => setChecked(event.target.checked ? token : '')} />
          <span>我確認「{data.name}」是會收到寄往「{data.address}」付款完成 Email 的本人</span>
        </label>
        <button type="button" className={button} disabled={!ticked || confirm.isPending} onClick={() => confirm.mutate(data)}>確認收件人姓名</button>
      </> : <p>目前沒有可確認的姓名或有效收件地址，信件不會顯示姓名。</p>}
    </>}
    {(confirm.isError || withdraw.isError) && <p role="alert">{errorMessage(confirm.error || withdraw.error)}</p>}
  </>

  return <div className="space-y-2 border-t border-gray-200 pt-3 text-sm dark:border-gray-600" data-testid="payment-recipient-name">
    {awaitingSelection ? (
      <details>
        <summary className="min-h-11 cursor-pointer rounded-sm py-3 font-medium text-gray-900 focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet-600 dark:text-white">
          付款完成信收件人姓名（1 封待選，不選也照寄）
        </summary>
        <div className="mt-2 space-y-2">{content}</div>
      </details>
    ) : (
      <>
        <p className="font-medium text-gray-900 dark:text-white">付款完成 Email 的收件人姓名</p>
        {content}
      </>
    )}
  </div>
}

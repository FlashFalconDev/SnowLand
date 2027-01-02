import { useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { correctCompletedCourseResort, fetchCompletedResortOptions, type CompletedResortOption } from '../api/orders'
import { useNotification } from '../context'

// 已完課的單組更正實際授課雪場：只改雪場，完課、付款與金額維持原樣。
// 選單只在使用者按下按鈕時載入一次；失敗時顯示提示，由使用者自己再按。
// 先更新已載入的地點，再重抓這張單的明細，讓後續改派使用最新的訂單版本。
export function applyCorrectedResort<T>(cached: T, orderId: number, reservationId: number, resortName: string): T {
  if (Array.isArray(cached)) {
    const rows = cached.map(item => applyCorrectedResort(item, orderId, reservationId, resortName))
    return rows.some((row, index) => row !== cached[index]) ? rows as unknown as T : cached
  }
  if (!cached || typeof cached !== 'object') return cached
  const record = cached as Record<string, unknown>
  if (record.id === orderId && Array.isArray(record.reservations)) {
    return { ...record, reservations: record.reservations.map(item => {
      const row = item as Record<string, unknown>
      return row.id === reservationId ? { ...row, resort: resortName } : row
    }) } as unknown as T
  }
  let changed = false
  const next: Record<string, unknown> = {}
  for (const [key, value] of Object.entries(record)) {
    const updated = key === 'items' || key === 'results' || key === 'data' || key === 'orders'
      ? applyCorrectedResort(value, orderId, reservationId, resortName) : value
    if (updated !== value) changed = true
    next[key] = updated
  }
  return changed ? next as T : cached
}

export function canCorrectCompletedResort(canEdit: boolean, status: string, sharedClassId?: number | null) {
  return canEdit && status === 'completed' && !sharedClassId
}

const field = 'mt-1 w-full min-h-11 rounded-lg border border-gray-300 bg-white px-3 py-2 text-sm text-gray-900 dark:border-gray-600 dark:bg-gray-900 dark:text-white'

export default function CompletedResortCorrection({ orderId, reservationId, resortName }: {
  orderId: number; reservationId: number; resortName?: string
}) {
  const qc = useQueryClient()
  const notify = useNotification()
  const [open, setOpen] = useState(false)
  const [options, setOptions] = useState<CompletedResortOption[]>([])
  const [resortId, setResortId] = useState('')
  const [reason, setReason] = useState('')
  const [loadError, setLoadError] = useState('')
  const [savedResortName, setSavedResortName] = useState('')

  const load = useMutation({
    mutationFn: () => fetchCompletedResortOptions(orderId, reservationId),
    onSuccess: result => {
      // 外幣單、未付清或有待收款的單不能更正（後端回原因，例如「請先收完款再更正」）：不開表單，直接在按鈕下寫出原因。
      if (result.blocked_reason) { setLoadError(result.blocked_reason); return }
      setOptions(result.resorts); setLoadError(''); setOpen(true)
    },
    onError: (error: any) => setLoadError(error?.response?.data?.msg || error?.response?.data?.detail || '無法取得雪場清單，請再按一次「更正實際授課雪場」'),
  })
  const save = useMutation({
    mutationFn: () => correctCompletedCourseResort(orderId, { reservation_id: reservationId, resort_id: Number(resortId), reason: reason.trim() }),
    onSuccess: async response => {
      const name = response.data.resort.name
      setOpen(false); setResortId(''); setReason(''); setSavedResortName(name)
      qc.setQueriesData({ queryKey: ['admin', 'orders'] }, (cached: unknown) =>
        applyCorrectedResort(cached, orderId, response.data.reservation_id, name))
      await Promise.all([
        qc.invalidateQueries({ queryKey: ['admin', 'orders', 'detail', orderId] }),
        qc.invalidateQueries({ queryKey: ['admin', 'orders', orderId], exact: true }),
      ])
      notify.success(response.msg)
    },
    onError: (error: any) => notify.error(error?.response?.data?.msg || error?.response?.data?.detail || '更正雪場失敗'),
  })

  if (!open) {
    return <div className="mt-3">
      <button type="button" onClick={() => load.mutate()} disabled={load.isPending}
        className="min-h-11 rounded-lg border border-emerald-300 px-3 py-2 text-sm font-medium text-emerald-900 hover:bg-emerald-50 disabled:opacity-40 dark:border-emerald-700 dark:text-emerald-100 dark:hover:bg-emerald-900/30">
        {load.isPending ? '載入中…' : '更正實際授課雪場'}
      </button>
      {loadError && <p role="alert" className="mt-2 text-sm text-red-700 dark:text-red-300">{loadError}</p>}
      {savedResortName && <p role="status" className="mt-2 rounded-lg bg-emerald-50 px-3 py-2 text-sm text-emerald-900 dark:bg-emerald-900/20 dark:text-emerald-100">
        實際授課雪場已更正為 {savedResortName}。如果每日報表已提供給雪場，請自行通知雪場更正。
      </p>}
    </div>
  }
  return <form className="mt-3 space-y-3 rounded-lg border border-emerald-300 bg-white p-3 text-sm dark:border-emerald-700 dark:bg-gray-800"
    aria-label="更正實際授課雪場"
    onSubmit={event => { event.preventDefault(); if (!save.isPending) save.mutate() }}>
    <p className="leading-6 text-gray-700 dark:text-gray-200">目前記錄的雪場：<strong>{savedResortName || resortName || '未填'}</strong>。只記錄這一組實際上課的雪場（可選您有權限的其他校區雪場）；訂單校區、價格、付款、帳務、薪資、教練與其他組都不會變，客人看到的收款帳戶也維持原單，並會留下修改紀錄。</p>
    {options.length === 0
      ? <p role="status" className="text-amber-800 dark:text-amber-200">沒有其他您有權限可選的雪場。共用或外校區的雪場請總部處理。</p>
      : <label className="block">實際授課雪場
        <select required value={resortId} onChange={event => setResortId(event.target.value)} className={field}>
          <option value="">請選擇雪場</option>
          {options.map(option => <option key={option.id} value={option.id}>{option.campus_names?.length ? `${option.name}（${option.campus_names.join('、')}）` : option.name}</option>)}
        </select>
      </label>}
    <label className="block">更正原因（必填）
      <input required maxLength={200} value={reason} onChange={event => setReason(event.target.value)} placeholder="例如：實際改在另一個雪場上課" className={field} />
    </label>
    <div className="flex flex-wrap gap-2">
      <button type="button" onClick={() => setOpen(false)} disabled={save.isPending}
        className="min-h-11 rounded-lg border border-gray-300 px-3 py-2 disabled:opacity-40 dark:border-gray-600">取消</button>
      <button type="submit" disabled={save.isPending || !resortId || !reason.trim()}
        className="min-h-11 rounded-lg bg-emerald-600 px-3 py-2 font-semibold text-white disabled:opacity-40">
        {save.isPending ? '處理中…' : '確認更正雪場'}
      </button>
    </div>
  </form>
}

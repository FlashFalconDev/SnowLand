import { useEffect, useState } from 'react'
import { useLocation } from 'react-router-dom'
import { RequestTimeoutError, requestJsonWithDeadline } from '@/utils/requestDeadline'
import { clientCodeFromPath } from '@/utils/tenant'

interface ClientInfo {internal_code: string; name: string; logo_url: string; google_client_id?: string; booking_enabled?: boolean; hny_order_lesson_dates?: boolean}
export function useClientInfo() {
  const {pathname} = useLocation()
  const clientCode = clientCodeFromPath(pathname)
  const [clientInfo, setClientInfo] = useState<ClientInfo | null>(null)
  const [isLoading, setIsLoading] = useState(true)
  const [error, setError] = useState('')
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    const controller = new AbortController()
    setClientInfo(null); setError(''); setIsLoading(Boolean(clientCode))
    if (!clientCode) return () => controller.abort()
    let cancelled = false
    requestJsonWithDeadline(`/booking/${encodeURIComponent(clientCode)}/api/client-info/`, {}, controller)
      .then(({ response, data }) => {
        if (!response.ok) throw new Error('找不到此學校或目前未開放')
        if (data.internal_code !== clientCode) throw new Error('學校資料不一致，請重新載入')
        if (!cancelled) setClientInfo(data)
      }).catch(error => {
        if (!cancelled) setError(error instanceof RequestTimeoutError ? '學校設定載入逾時，請重試。' : '無法載入學校設定，請重試。')
      }).finally(() => { if (!cancelled) setIsLoading(false) })
    return () => { cancelled = true; controller.abort() }
  }, [attempt, clientCode])
  const current = clientInfo?.internal_code === clientCode ? clientInfo : null
  return {clientCode, clientName:current?.name || '滑雪預約系統', clientInfo:current, isLoading, error, refetch: () => setAttempt(value => value + 1)}
}

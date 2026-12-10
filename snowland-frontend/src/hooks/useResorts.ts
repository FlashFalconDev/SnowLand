import { useEffect, useState } from 'react'
import { fetchResorts } from '@/api/booking'
import type { Resort } from '@/types/booking'
import { withRetry } from '@/utils/requestRetry'

export type ResortLoadStatus = 'loading' | 'ready' | 'error'

export default function useResorts(enabled: boolean) {
  const [attempt, setAttempt] = useState(0)
  const [result, setResult] = useState<{ status: ResortLoadStatus | 'idle'; resorts: Resort[] }>({ status: 'idle', resorts: [] })
  const loaded = result.status === 'ready'
  useEffect(() => {
    if (!enabled || loaded) return
    let active = true
    setResult({ status: 'loading', resorts: [] })
    withRetry(fetchResorts).then(data => {
      if (active) setResult({ status: 'ready', resorts: Array.isArray(data) ? data : [] })
    }).catch(() => {
      if (active) setResult({ status: 'error', resorts: [] })
    })
    return () => { active = false }
  }, [enabled, loaded, attempt])
  return {
    resorts: result.resorts,
    status: (result.status === 'idle' ? 'loading' : result.status) as ResortLoadStatus,
    retry: () => setAttempt(value => value + 1),
  }
}

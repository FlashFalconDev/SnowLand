import { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { currentClientCode } from '@/utils/tenant'
import {
  fetchSchedulerFairnessSettings, parseBandHours, saveSchedulerFairnessSettings, schedulerFairnessError,
  seasonFormError, type SchedulerFairnessSettings,
} from '../api/schedulerFairness'

const field = 'mt-1 block min-h-11 w-full rounded-lg border border-gray-300 bg-white px-3 dark:border-gray-600 dark:bg-gray-900'
const secondary = 'min-h-11 rounded-lg border border-gray-300 px-4 py-2 text-sm font-medium disabled:opacity-50 dark:border-gray-600'
const primary = 'min-h-11 rounded-lg bg-violet-600 px-4 py-2 text-sm font-semibold text-white hover:bg-violet-700 disabled:opacity-50'

export function SchedulerFairnessForm({ initial, onSaved }: {
  initial: SchedulerFairnessSettings
  onSaved: (data: SchedulerFairnessSettings) => void
}) {
  const [start, setStart] = useState(initial.season_start)
  const [end, setEnd] = useState(initial.season_end)
  const [band, setBand] = useState(String(initial.band_hours))
  const [saving, setSaving] = useState(false)
  const [feedback, setFeedback] = useState<{ message: string; error?: boolean }>()
  const dirty = start !== initial.season_start || end !== initial.season_end || band !== String(initial.band_hours)

  async function submit() {
    const problem = seasonFormError(start, end, band)
    if (problem) {
      setFeedback({ message: problem, error: true })
      return
    }
    setSaving(true)
    setFeedback(undefined)
    try {
      const saved = await saveSchedulerFairnessSettings({
        season_start: start, season_end: end, band_hours: parseBandHours(band) as number,
      })
      onSaved(saved)
      setStart(saved.season_start)
      setEnd(saved.season_end)
      setBand(String(saved.band_hours))
      setFeedback({ message: '排課公平性設定已儲存，之後的自動排課會套用。' })
    } catch (error) {
      setFeedback({ message: schedulerFairnessError(error), error: true })
    } finally {
      setSaving(false)
    }
  }

  return <form className="space-y-3" onSubmit={event => { event.preventDefault(); if (!saving) void submit() }}>
    <fieldset disabled={saving} className="grid gap-3 sm:grid-cols-3">
      <label className="text-sm">季開始（MM-DD）
        <input className={field} inputMode="numeric" maxLength={5} placeholder="11-01" value={start}
          onChange={event => setStart(event.target.value)} />
      </label>
      <label className="text-sm">季結束（MM-DD）
        <input className={field} inputMode="numeric" maxLength={5} placeholder="04-30" value={end}
          onChange={event => setEnd(event.target.value)} />
      </label>
      <label className="text-sm">時數差距帶（小時）
        <input className={field} type="number" min={0} max={24} step={0.5} value={band}
          onChange={event => setBand(event.target.value)} />
      </label>
    </fieldset>
    <p className="text-xs text-gray-500 dark:text-gray-400">
      結束日早於開始日表示跨年（例如 11-01 到 04-30）。每堂課以上課日期所在的季累計，季外的課照原本的週時數排。
      目前{initial.current_season ? `為 ${initial.current_season.start} 至 ${initial.current_season.end}` : '不在季內'}。
      預設 {initial.defaults.season_start} 至 {initial.defaults.season_end}、差距帶 {initial.defaults.band_hours} 小時。
    </p>
    <button type="submit" className={primary} disabled={!dirty || saving}>{saving ? '儲存中…' : '儲存設定'}</button>
    {feedback && <p role={feedback.error ? 'alert' : 'status'}
      className={feedback.error ? 'text-sm text-red-700 dark:text-red-300' : 'text-sm text-emerald-700 dark:text-emerald-300'}>
      {feedback.message}
    </p>}
  </form>
}

export default function SchedulerFairnessSettingsCard() {
  const key = ['admin', currentClientCode(), 'scheduler-fairness-settings']
  const cache = useQueryClient()
  const query = useQuery({
    queryKey: key, queryFn: fetchSchedulerFairnessSettings, retry: false, refetchOnWindowFocus: false,
  })
  return <details className="rounded-xl border border-gray-200 bg-white p-4 text-gray-900 dark:border-gray-700 dark:bg-gray-800 dark:text-white">
    <summary className="min-h-8 cursor-pointer font-semibold">排課公平性設定（整季時數，總部）</summary>
    <div className="mt-3 space-y-3 text-sm">
      <p className="text-gray-600 dark:text-gray-300">
        自動排課先比整季時數（教練時數 ÷ 時數比例，含已上完與未來已排），差距在差距帶內視為相同，再看單板占比、接課順序，最後才看分派權重。
        同一張單的連續天盡量同一位教練，只有這位教練超出差距帶時才換人。
      </p>
      {query.isPending && <p role="status">讀取排課設定…</p>}
      {query.isError && <div className="space-y-2">
        <p role="alert" className="text-red-700 dark:text-red-300">無法讀取排課設定，請確認總部權限。</p>
        <button type="button" className={secondary} onClick={() => void query.refetch()}>重試</button>
      </div>}
      {query.isSuccess && <SchedulerFairnessForm initial={query.data} onSaved={data => cache.setQueryData(key, data)} />}
    </div>
  </details>
}

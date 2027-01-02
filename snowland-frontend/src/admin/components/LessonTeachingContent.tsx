import { useState } from 'react'
import type { AxiosError } from 'axios'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { fetchLessonContent, saveLessonContent, type CompletionEvidenceMode } from '../api/operations'

export const completionEvidenceLabels: Record<CompletionEvidenceMode, string> = {
  legacy: '沿用原完課方式',
  evidence: '完課需各堂教學內容、至少一張照片及適用評量',
  mixed: '只有適用新規則的堂次需要教學內容、照片及評量',
}

export function LessonTeachingContent({ client, booking, coachView, initial, canEdit = true }: {
  client: string; booking: number; coachView: boolean; initial: string; canEdit?: boolean
}) {
  const cache = useQueryClient()
  const [content, setContent] = useState(initial)
  const [saved, setSaved] = useState(initial)
  const save = useMutation({
    mutationFn: () => saveLessonContent(booking, coachView, content),
    onSuccess: async response => {
      setContent(response.teaching_content)
      setSaved(response.teaching_content)
      cache.setQueryData(['lesson-content', client, coachView, booking], response)
      await cache.invalidateQueries({ queryKey: ['coach', 'course-completion', client] })
    },
  })
  const error = save.error as AxiosError<{ msg?: string; teaching_content?: string[] }> | null
  return <section className="space-y-2 rounded-lg border border-gray-200 p-3 dark:border-gray-700" aria-label="本堂教學內容">
    {canEdit ? <>
      <label className="block text-sm font-semibold">本堂教學內容
        <textarea className="mt-1 block min-h-24 w-full rounded-md border border-gray-300 bg-transparent p-2 text-base dark:border-gray-600"
          value={content} maxLength={4000} disabled={save.isPending} onChange={event => { setContent(event.target.value); save.reset() }} />
      </label>
      <button type="button" disabled={save.isPending || content.trim() === saved} onClick={() => save.mutate()}
        className="min-h-11 rounded-md border border-violet-300 px-3 text-sm font-semibold text-violet-700 disabled:opacity-40 dark:text-violet-300">
        {save.isPending ? '儲存中…' : '儲存教學內容'}
      </button>
      {save.isSuccess && <p role="status" className="text-sm text-emerald-700 dark:text-emerald-300">本堂教學內容已儲存。</p>}
      {error && <p role="alert" className="text-sm text-red-700 dark:text-red-300">
        {error.response?.data?.msg || error.response?.data?.teaching_content?.[0] || '教學內容未儲存，請稍後重試。'}
      </p>}
    </> : <><h3 className="text-sm font-semibold">本堂教學內容</h3><p className="whitespace-pre-wrap break-words text-sm">{saved || '尚無本堂教學內容。'}</p></>}
  </section>
}

export function ScopedLessonTeachingContent({ client, booking, coachView, readOnly = false }: {
  client: string; booking: number; coachView: boolean; readOnly?: boolean
}) {
  const content = useQuery({ queryKey: ['lesson-content', client, coachView, booking], queryFn: () => fetchLessonContent(booking, coachView) })
  if (!coachView && !content.data?.completion_enabled) return null
  if (content.isError) return <p role="alert" className="text-sm text-red-700 dark:text-red-300">無法載入本堂教學內容。</p>
  if (!content.data) return <p role="status" className="text-sm">載入本堂教學內容…</p>
  if (!content.data.evidence_required && !content.data.teaching_content) return null
  return <LessonTeachingContent key={booking} client={client} booking={booking} coachView={coachView}
    initial={content.data.teaching_content} canEdit={!readOnly && content.data.can_edit} />
}

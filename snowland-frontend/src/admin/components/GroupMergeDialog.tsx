import { useState } from 'react'
import type { GroupMergeTarget } from '../api/orders'
import { useAdminDialog } from '../hooks/useAdminDialog'
import { GROUP_MERGE_CONFIRM_LINES, eligibleGroupMergeTargets } from '../groupMerge'

interface Props {
  sourceLabel: string
  targets: GroupMergeTarget[]
  busy: boolean
  error: string
  onConfirm: (targetId: number) => void
  onClose: () => void
}

/** 併入同組：選目標 → 看後果 → 手動確認。不自動送出、不自動重試。 */
export default function GroupMergeDialog({ sourceLabel, targets, busy, error, onConfirm, onClose }: Props) {
  const dialog = useAdminDialog(true, busy, onClose)
  const [targetId, setTargetId] = useState<number | null>(null)
  const eligible = eligibleGroupMergeTargets(targets)
  return (
    <div className="fixed inset-0 z-[70] flex items-center justify-center bg-black/40 p-4">
      <section ref={node => { dialog.current = node }} role="dialog" aria-modal="true" aria-labelledby="group-merge-title"
        aria-busy={busy} tabIndex={-1}
        className="max-h-[90vh] w-full max-w-lg overflow-y-auto rounded-xl bg-white p-5 shadow-xl dark:bg-gray-800 dark:text-gray-100">
        <h2 id="group-merge-title" className="text-base font-semibold">併入同組：{sourceLabel}</h2>
        <p className="mt-1 text-sm text-gray-600 dark:text-gray-300">選擇要併入的目標課程（只列同訂單內的課程）。</p>
        <ul className="mt-3 space-y-2">
          {targets.map(target => (
            <li key={target.id} className="rounded-lg border border-gray-200 p-3 text-sm dark:border-gray-700">
              <label className="flex items-start gap-2">
                <input type="radio" name="group-merge-target" disabled={!target.eligible || busy}
                  checked={targetId === target.id} onChange={() => setTargetId(target.id)} className="mt-1" />
                <span>
                  {target.label}{target.coach ? `（教練：${target.coach}）` : '（未排教練）'}
                  {!target.eligible && <span className="block text-xs text-red-700 dark:text-red-300">不能併入：{target.reason}</span>}
                </span>
              </label>
            </li>
          ))}
        </ul>
        {eligible.length === 0 && <p className="mt-3 text-sm text-amber-800 dark:text-amber-200">這張訂單沒有可併入的課程。</p>}
        {targetId !== null && <ul className="mt-3 list-disc space-y-1 pl-5 text-xs leading-5 text-gray-700 dark:text-gray-200">
          {GROUP_MERGE_CONFIRM_LINES.map(line => <li key={line}>{line}</li>)}
        </ul>}
        {error && <p role="alert" className="mt-3 rounded-lg bg-red-50 p-3 text-sm text-red-800 dark:bg-red-900/30 dark:text-red-100">{error}</p>}
        <div className="mt-4 flex justify-end gap-2">
          <button type="button" disabled={busy} onClick={onClose}
            className="min-h-11 rounded-lg border border-gray-300 px-4 text-sm dark:border-gray-600 disabled:opacity-50">取消</button>
          <button type="button" disabled={busy || targetId === null} onClick={() => targetId !== null && onConfirm(targetId)}
            className="min-h-11 rounded-lg bg-blue-600 px-4 text-sm font-medium text-white disabled:opacity-50">
            {busy ? '處理中…' : '確認併入同組'}
          </button>
        </div>
      </section>
    </div>
  )
}

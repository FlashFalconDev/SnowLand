import { useState } from 'react'
import type { GroupMergeTarget, GroupMemberPair, GroupMemberReconcilePreview } from '../api/orders'
import GroupMemberReconcilePanel from './GroupMemberReconcilePanel'
import { useAdminDialog } from '../hooks/useAdminDialog'
import {
  GROUP_MERGE_CONFIRM_LINES, SAME_COACH_CONFIRM_LINES, eligibleGroupMergeTargets, groupMergeTargetOk, groupMergeTargetReason,
  type GroupMergeChoice,
} from '../groupMerge'

interface Props {
  sourceLabel: string
  targets: GroupMergeTarget[]
  busy: boolean
  error: string
  onConfirm: (targetId: number, mode: GroupMergeChoice) => void
  reconcilePreview?: GroupMemberReconcilePreview
  onPreviewReconcile?: (targetId: number) => void
  onConfirmReconcile?: (preview: GroupMemberReconcilePreview, pairs: GroupMemberPair[]) => void
  /** 切換模式時通知外層清掉上一個模式留下的錯誤訊息。 */
  onClearError: () => void
  onClose: () => void
}

/** 併入同組：選目標 → 看後果 → 手動確認。不自動送出、不自動重試。 */
export default function GroupMergeDialog({ sourceLabel, targets, busy, error, onConfirm, onClearError, onClose, reconcilePreview, onPreviewReconcile, onConfirmReconcile }: Props) {
  const dialog = useAdminDialog(true, busy, onClose)
  const [targetId, setTargetId] = useState<number | null>(null)
  const [mode, setMode] = useState<GroupMergeChoice>('merge')
  const eligible = eligibleGroupMergeTargets(targets, mode)
  const chooseMode = (next: GroupMergeChoice) => { setMode(next); setTargetId(null); onClearError() }
  const modeButton = (value: GroupMergeChoice, label: string) => (
    <button type="button" disabled={busy} aria-pressed={mode === value} onClick={() => chooseMode(value)}
      className={`min-h-11 flex-1 rounded-lg border px-3 text-sm disabled:opacity-50 ${mode === value ? 'border-blue-600 bg-blue-50 font-medium text-blue-800 dark:bg-blue-900/30 dark:text-blue-100' : 'border-gray-300 dark:border-gray-600'}`}>{label}</button>
  )
  return (
    <div className="fixed inset-0 z-[70] flex items-center justify-center bg-black/40 p-4">
      <section ref={node => { dialog.current = node }} role="dialog" aria-modal="true" aria-labelledby="group-merge-title"
        aria-busy={busy} tabIndex={-1}
        className={`max-h-[90vh] w-full ${reconcilePreview ? 'max-w-2xl' : 'max-w-lg'} overflow-y-auto rounded-xl bg-white p-5 shadow-xl dark:bg-gray-800 dark:text-gray-100`}>
        <h2 id="group-merge-title" className="text-base font-semibold">{mode === 'merge' ? '併入同組' : '只統一教練'}：{sourceLabel}</h2>
        <div className="mt-3 flex gap-2">
          {modeButton('merge', '併入同組')}
          {modeButton('same_coach', '只統一教練（不併組）')}
        </div>
        <p className="mt-2 text-sm text-gray-600 dark:text-gray-300">
          {mode === 'merge'
            ? '選擇要併入的目標課程（只列同訂單內的課程）。'
            : '人數不同的課程不能併成一組，但可以讓來源改由目標的教練上課；兩組各自保留。請選要沿用教練的目標課程。'}
        </p>
        <ul className="mt-3 space-y-2">
          {targets.map(target => (
            <li key={target.id} className="rounded-lg border border-gray-200 p-3 text-sm dark:border-gray-700">
              <label className="flex items-start gap-2">
                <input type="radio" name="group-merge-target" disabled={!groupMergeTargetOk(target, mode) || busy}
                  checked={targetId === target.id} onChange={() => { setTargetId(target.id); onClearError() }} className="mt-1" />
                <span>
                  {target.label}{target.coach ? `（教練：${target.coach}）` : '（未排教練）'}
                  {!groupMergeTargetOk(target, mode) && <span className="block text-xs text-red-700 dark:text-red-300">{mode === 'merge' ? '不能併入' : '不能統一教練'}：{groupMergeTargetReason(target, mode)}</span>}
                </span>
              </label>
              {mode === 'merge' && target.reconcile_required && onPreviewReconcile && <button type="button" disabled={busy}
                onClick={() => { setTargetId(null); onPreviewReconcile(target.id) }} className="mt-2 min-h-11 rounded-lg border border-blue-600 px-3 font-medium text-blue-700 disabled:opacity-50 dark:text-blue-200">核對學員</button>}
            </li>
          ))}
        </ul>
        {eligible.length === 0 && !targets.some(target => mode === 'merge' && target.reconcile_required) && <p className="mt-3 text-sm text-amber-800 dark:text-amber-200">{mode === 'merge' ? '這張訂單沒有可併入的課程。' : '這張訂單沒有可統一教練的課程。'}</p>}
        {mode === 'merge' && reconcilePreview && onPreviewReconcile && onConfirmReconcile && <GroupMemberReconcilePanel key={reconcilePreview.token} preview={reconcilePreview} busy={busy}
          onPreview={() => onPreviewReconcile(reconcilePreview.groups[1].reservation_id)} onConfirm={pairs => onConfirmReconcile(reconcilePreview, pairs)} />}
        {targetId !== null && <ul className="mt-3 list-disc space-y-1 pl-5 text-xs leading-5 text-gray-700 dark:text-gray-200">
          {(mode === 'merge' ? GROUP_MERGE_CONFIRM_LINES : SAME_COACH_CONFIRM_LINES).map(line => <li key={line}>{line}</li>)}
        </ul>}
        {error && <p role="alert" className="mt-3 rounded-lg bg-red-50 p-3 text-sm text-red-800 dark:bg-red-900/30 dark:text-red-100">{error}</p>}
        <div className="mt-4 flex justify-end gap-2">
          <button type="button" disabled={busy} onClick={onClose}
            className="min-h-11 rounded-lg border border-gray-300 px-4 text-sm dark:border-gray-600 disabled:opacity-50">取消</button>
          <button type="button" disabled={busy || targetId === null} onClick={() => targetId !== null && onConfirm(targetId, mode)}
            className="min-h-11 rounded-lg bg-blue-600 px-4 text-sm font-medium text-white disabled:opacity-50">
            {busy ? '處理中…' : mode === 'merge' ? '確認併入同組' : '確認統一教練'}
          </button>
        </div>
      </section>
    </div>
  )
}

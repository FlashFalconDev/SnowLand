import { useState } from 'react'
import type { GroupMergeTarget, GroupMemberPair, GroupMemberReconcilePreview, OrderReservation } from '../api/orders'
import GroupMemberReconcilePanel from './GroupMemberReconcilePanel'
import { useAdminDialog } from '../hooks/useAdminDialog'
import {
  GROUP_MERGE_CONFIRM_LINES, SAME_COACH_CONFIRM_LINES, eligibleGroupMergeTargets, groupMergeTargetOk, groupMergeTargetReason,
  type GroupMergeChoice,
} from '../groupMerge'

interface Props {
  sourceLabel: string
  sourceId: number
  reservations: OrderReservation[]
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

function CourseSummary({ reservation }: { reservation?: OrderReservation }) {
  if (!reservation) return <span className="block text-xs text-gray-500">未取得課程明細，請重新載入訂單。</span>
  const category = reservation.course_category_name || '未設定'
  const type = reservation.course_type_id == null
    ? (reservation.course_type || '未設定')
    : `${reservation.course_type || '未命名'}（類型 ID ${reservation.course_type_id}）`
  return <span className="mt-1 block space-y-1 break-words text-xs text-gray-600 dark:text-gray-300">
    <span className="block">課程大類：{category}{reservation.course_category_id != null ? `（ID ${reservation.course_category_id}）` : ''}</span>
    <span className="block">課程類型：{type}{reservation.course_type_id == null && reservation.course_type ? '（未取得類型 ID）' : ''}</span>
    <span className="block">各堂模板：</span>
    {reservation.bookings.length === 0 && <span className="block">未記錄堂次</span>}
    {reservation.bookings.map(booking => <span className="block" key={booking.id}>
      {booking.date} {booking.start_time.slice(0, 5)}–{booking.end_time.slice(0, 5)} · {booking.course_template_id != null
        ? `${booking.course_template_name || '未取得模板名稱'}（模板 ID ${booking.course_template_id}）`
        : `每堂模板未記錄${reservation.course_template ? `（組別模板：${reservation.course_template}）` : ''}`}
    </span>)}
  </span>
}

/** 併入同組：選目標 → 看後果 → 手動確認。不自動送出、不自動重試。 */
export default function GroupMergeDialog({ sourceLabel, sourceId, reservations, targets, busy, error, onConfirm, onClearError, onClose, reconcilePreview, onPreviewReconcile, onConfirmReconcile }: Props) {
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
        {mode === 'merge' && <div className="mt-3 rounded-lg border border-blue-200 bg-blue-50 p-3 text-sm dark:border-blue-800 dark:bg-blue-900/20">
          <span className="font-medium">來源：{sourceLabel}</span>
          <CourseSummary reservation={reservations.find(row => row.id === sourceId)} />
          <p className="mt-2 text-xs text-gray-600 dark:text-gray-300">兩組都需設定課程類型，且類型 ID 必須一致。不同日期、全天或半天模板可在其他條件符合時併組。</p>
        </div>}
        <ul className="mt-3 space-y-2">
          {targets.map(target => (
            <li key={target.id} className="rounded-lg border border-gray-200 p-3 text-sm dark:border-gray-700">
              <label className="flex items-start gap-2">
                <input type="radio" name="group-merge-target" disabled={!groupMergeTargetOk(target, mode) || busy}
                  checked={targetId === target.id} onChange={() => { setTargetId(target.id); onClearError() }} className="mt-1" />
                <span className="min-w-0">
                  {target.label}{target.coach ? `（教練：${target.coach}）` : '（未排教練）'}
                  {mode === 'merge' && <CourseSummary reservation={reservations.find(row => row.id === target.id)} />}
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

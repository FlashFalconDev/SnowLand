import type { GroupMemberOrigin } from '../api/orders'
import { useAdminDialog } from '../hooks/useAdminDialog'
import { groupMemberEvidenceLabel } from '../groupMerge'

const statusLabels: Record<string, string> = {
  pending: '尚未投保', checking: '對資料中', processing: '處理中', insured: '已投保完成', ineligible: '不符投保資格',
}

export default function GroupMemberOriginsDialog({ rows, onClose }: { rows: GroupMemberOrigin[]; onClose: () => void }) {
  const dialog = useAdminDialog(true, false, onClose)
  return <div className="fixed inset-0 z-[70] flex items-center justify-center bg-black/40 p-4">
    <section ref={node => { dialog.current = node }} role="dialog" aria-modal="true" aria-labelledby="group-origins-title" tabIndex={-1}
      className="max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-xl bg-white p-5 shadow-xl dark:bg-gray-800 dark:text-gray-100">
      <h2 id="group-origins-title" className="text-base font-semibold">逐堂學員來源</h2>
      {!rows.length && <p className="mt-3 text-sm text-gray-600 dark:text-gray-300">這組課程尚無人工核對的逐堂來源紀錄。</p>}
      <ul className="mt-3 space-y-2">
        {rows.map(row => <li key={`${row.booking_id}-${row.logical_member_id}`} className="rounded-lg border border-gray-200 p-3 text-sm dark:border-gray-700">
          <p className="font-medium">{row.date} · 堂次 #{row.booking_id} · 名額 #{row.logical_member_id}</p>
          <p className="mt-1">原組 #{row.original_reservation_id} · 原始學員 #{row.original_member_id} · 核對版本 {row.version} · {groupMemberEvidenceLabel(row.evidence_kind)}{row.archived ? '（已封存）' : ''}</p>
          {row.selected_source && <p className="mt-1">新增堂次核對來源：{row.selected_source.date} · 原組 #{row.selected_source.reservation_id} · 原始學員 #{row.selected_source.member_id}</p>}
          <p className="mt-1 text-xs leading-5 text-gray-600 dark:text-gray-300">
            {statusLabels[row.insurance_status] || row.insurance_status} · 投保資料{row.insurance_requires_update ? '須核對' : row.insurance_completed ? '已完成' : '待補'} · 聲明{row.waiver_resign_required ? '須重簽' : row.waiver_completed ? '已完成' : '待補'}<br />
            保費 {row.insurance_premium_amount ?? '未記錄'} {row.insurance_premium_currency} · 帳本 {row.ledger_count} 筆 · 簽署 {row.signature_count} 筆 · 歷程 {row.document_history_count} 筆 · 評量 {row.evaluation_count} 筆
          </p>
        </li>)}
      </ul>
      <div className="mt-4 flex justify-end"><button type="button" onClick={onClose} className="min-h-11 rounded-lg border border-gray-300 px-4 text-sm dark:border-gray-600">關閉</button></div>
    </section>
  </div>
}

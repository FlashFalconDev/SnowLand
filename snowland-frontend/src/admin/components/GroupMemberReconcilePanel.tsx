import { useState } from 'react'
import type { GroupMemberPair, GroupMemberReconcilePreview, GroupMemberReview } from '../api/orders'
import { GROUP_MERGE_CONFIRM_LINES, groupMemberEvidenceLabel } from '../groupMerge'

const insuranceStatus: Record<string, string> = {
  pending: '尚未投保', checking: '對資料中', processing: '處理中', insured: '已投保完成', ineligible: '不符投保資格',
}

function Member({ member }: { member: GroupMemberReview }) {
  return <div className="min-w-0 rounded-lg border border-gray-200 p-3 dark:border-gray-600">
    <p className="break-words font-medium">{member.name}（名額 #{member.id}）</p>
    <p className="mt-1 text-xs text-gray-600 dark:text-gray-300">{insuranceStatus[member.insurance_status] || member.insurance_status} · 投保資料{member.insurance_completed ? '已完成' : '待補'} · 聲明{member.waiver_completed ? '已完成' : '待補'}</p>
  </div>
}

export default function GroupMemberReconcilePanel({ preview, busy, onConfirm, onPreview }: {
  preview: GroupMemberReconcilePreview; busy: boolean;
  onConfirm: (pairs: GroupMemberPair[]) => void; onPreview: () => void;
}) {
  const [confirmed, setConfirmed] = useState<number[]>([])
  const [source, target] = preview.groups
  const pairs = preview.pairs.map(({ source_member_id, target_member_id }) => ({ source_member_id, target_member_id }))
  const allConfirmed = pairs.length > 0 && pairs.every(pair => confirmed.includes(pair.source_member_id))
  return <div className="mt-4 space-y-3 text-sm">
    <h3 className="font-semibold">核對學員與逐堂來源</h3>
    <p className="text-gray-600 dark:text-gray-300">逐一確認可信身分證據的配對。每堂課保留原名額的投保、聲明及相關紀錄。</p>
    <div className="grid grid-cols-2 gap-2 text-xs font-medium">
      {[source, target].map((group, index) => <div key={group.reservation_id} className="rounded-lg bg-gray-100 p-3 dark:bg-gray-700">
        <p>{index === 0 ? '來源組' : '目標組'} #{group.reservation_id}</p>
        <p className="mt-1 break-words font-normal">{group.dates.join('、')}</p>
      </div>)}
    </div>
    {preview.pairs.map(pair => {
      const from = source.members.find(member => member.id === pair.source_member_id)
      const to = target.members.find(member => member.id === pair.target_member_id)
      if (!from || !to) return null
      return <div key={pair.source_member_id} className="space-y-2 rounded-lg border border-gray-200 p-2 dark:border-gray-600">
        <div className="grid grid-cols-2 gap-2"><Member member={from} /><Member member={to} /></div>
        <label className="flex min-h-11 items-center gap-2 px-1 text-sm">
          <input type="checkbox" disabled={busy} checked={confirmed.includes(pair.source_member_id)}
            onChange={event => setConfirmed(current => event.target.checked ? [...current, pair.source_member_id] : current.filter(id => id !== pair.source_member_id))} />
          {pair.evidence_kind === 'current_place' ? '確認沿用同一原始名額' : '確認是同一位學員'}（{groupMemberEvidenceLabel(pair.evidence_kind)}）
        </label>
      </div>
    })}
    <ul className="list-disc space-y-1 pl-5 text-xs leading-5 text-gray-700 dark:text-gray-200">
      {GROUP_MERGE_CONFIRM_LINES.filter((_, index) => index !== 1).map(line => <li key={line}>{line}</li>)}
      <li>來源組會封存，保留原始學員及其逐堂紀錄。</li>
    </ul>
    <div className="flex flex-wrap justify-end gap-2">
      <button type="button" disabled={busy} onClick={onPreview} className="min-h-11 rounded-lg border border-gray-300 px-4 disabled:opacity-50 dark:border-gray-600">重新預覽</button>
      <button type="button" disabled={busy || !allConfirmed} onClick={() => onConfirm(pairs)} className="min-h-11 rounded-lg bg-blue-600 px-4 font-medium text-white disabled:opacity-50">{busy ? '處理中…' : '確認配對並併組'}</button>
    </div>
  </div>
}

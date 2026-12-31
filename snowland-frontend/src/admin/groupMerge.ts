import type { GroupMergeTarget } from './api/orders'

export const GROUP_MERGE_CONFIRM_LINES = [
  '來源課程的所有堂次會移到目標課程，金額加總，訂單總額與總堂數不變，不會產生補收或退款差額。',
  '來源課程和多出的純空白學員名額會封存，並留下訂單修改紀錄。',
  '目標有教練：併入的堂次沿用目標教練，會先做教練衝突檢查；不通過就整個擋下，不會變更任何資料。',
  '兩組都沒教練：維持待排課，自動排課會把它當成同一組處理。',
  '已開課、已有評量、或有未結清修改差額的訂單不能併組。這個動作沒有「復原」按鈕。',
]

export const SAME_COACH_CONFIRM_LINES = [
  '兩組課程都會保留：各自的人數、金額、學員與堂次完全不變，不會產生補收或退款差額。',
  '只把來源課程的教練改成目標課程的教練；會先做教練資格、請假與時段衝突檢查，不通過就整個擋下，不會變更任何資料。',
  '已開課、已有評量、或有未結清修改差額的訂單不能操作。這個動作沒有「復原」按鈕，要改回請到訂單編輯重新指定教練。',
]

export type GroupMergeChoice = 'merge' | 'same_coach'

export const groupMergeTargetOk = (target: GroupMergeTarget, mode: GroupMergeChoice) =>
  mode === 'same_coach' ? Boolean(target.same_coach_eligible) : target.eligible

export const groupMergeTargetReason = (target: GroupMergeTarget, mode: GroupMergeChoice) =>
  mode === 'same_coach' ? (target.same_coach_reason || '') : target.reason

export const eligibleGroupMergeTargets = (targets: GroupMergeTarget[], mode: GroupMergeChoice = 'merge') =>
  targets.filter(target => groupMergeTargetOk(target, mode))

export function groupMergeErrorMessage(error: unknown): string {
  const body = (error as { response?: { data?: { msg?: string } } })?.response?.data
  return body?.msg || '無法確認伺服器結果，請重新載入訂單確認後再操作，請勿連續重按。'
}

export function groupMemberEvidenceLabel(kind: string): string {
  switch (kind) {
    case 'insurance_document': return '原始證件與生日'
    case 'learner_profile': return '學員檔案'
    case 'current_place': return '同一原始名額（逐堂來源）'
    default: return '未辨識的來源證據'
  }
}

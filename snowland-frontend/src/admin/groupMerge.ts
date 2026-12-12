import type { GroupMergeTarget } from './api/orders'

export const GROUP_MERGE_CONFIRM_LINES = [
  '來源課程的所有堂次會移到目標課程，金額加總，訂單總額與總堂數不變，不會產生補收或退款差額。',
  '來源課程會被封存（軟刪除），並留下訂單修改紀錄。',
  '目標有教練：併入的堂次沿用目標教練，會先做教練衝突檢查；不通過就整個擋下，不會變更任何資料。',
  '兩組都沒教練：維持待排課，自動排課會把它當成同一組處理。',
  '已開課、已有評量、或有未結清修改差額的訂單不能併組。這個動作沒有「復原」按鈕。',
]

export const eligibleGroupMergeTargets = (targets: GroupMergeTarget[]) => targets.filter(target => target.eligible)

export function groupMergeErrorMessage(error: unknown): string {
  const body = (error as { response?: { data?: { msg?: string } } })?.response?.data
  return body?.msg || '無法確認伺服器結果，請重新載入訂單確認後再操作，請勿連續重按。'
}

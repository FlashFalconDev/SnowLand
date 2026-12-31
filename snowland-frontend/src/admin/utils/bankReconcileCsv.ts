import type { BankChange, BankReconcilePreview, BankRow, BankRowTier } from '../api/bankReconcile'

export type BankTierFilter = 'all' | 'conflict' | BankRowTier

export const bankTierLabels: Record<BankRowTier, string> = {
  T1: 'T1 對上',
  T2: 'T2 建議補／更正入帳日',
  T3: 'T3 建議補／更正後五碼',
  T4: 'T4 只是建議',
  unmatched: '銀行有、系統對不到',
}

export const bankFieldLabels: Record<BankChange['field'], string> = {
  status: '付款狀態',
  bank_posted_date: '入帳日',
  bank_account: '後五碼',
}

const statusLabels: Record<string, string> = {
  unpaid: '未付款', pending: '待確認付款', paid: '已付款', expired: '付款時間已過期', refunded: '已退款',
}

export function describeChange(change: BankChange) {
  const show = (value: string | null) => value == null || value === ''
    ? '（空白）'
    : change.field === 'status' ? statusLabels[value] || value : value
  return `${bankFieldLabels[change.field]}：${show(change.old)} → ${show(change.new)}`
}

export function filterBankRows(rows: BankRow[], filter: BankTierFilter) {
  if (filter === 'all') return rows
  if (filter === 'conflict') return rows.filter(row => row.flags.length > 0)
  return rows.filter(row => row.tier === filter)
}

export function bankFilterCounts(rows: BankRow[]): Record<BankTierFilter, number> {
  const counts: Record<BankTierFilter, number> = { all: rows.length, conflict: 0, T1: 0, T2: 0, T3: 0, T4: 0, unmatched: 0 }
  for (const row of rows) {
    counts[row.tier] += 1
    if (row.flags.length) counts.conflict += 1
  }
  return counts
}

function cell(value: string | number | null | undefined) {
  let text = value == null ? '' : String(value)
  // Spreadsheet apps execute cells starting with these characters.
  if (typeof value === 'string' && /^[=+\-@\t\r]/.test(text)) text = `'${text}`
  return /[",\r\n]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text
}

/**
 * Excel turns a bare 00123 into the number 123. A visible word in front keeps the cell as text
 * (and leading zeros intact) without a ="00123" formula or invisible characters that break copy/search.
 */
export function accountText(label: '末五碼' | '後五碼', value: string | null | undefined) {
  const text = (value || '').trim()
  return text ? `${label} ${text}` : ''
}

export const BANK_CSV_HEADER = [
  '區塊', '銀行列號', '銀行日期', '銀行存入金額', '銀行末五碼候選', '銀行摘要／備註', '分級', '需人工判斷',
  '訂單編號', '訂單 ID', '付款 ID', '校區', '聯絡人', '系統付款狀態', '系統後五碼', '系統入帳日', '應收金額',
  '建議變更', '旗標說明', '已套用',
]

/**
 * Full reconciliation sheet: every bank row (unmatched ones marked) plus the unposted-order list.
 * 「已套用」 is 是 when the preview saw an earlier apply or this session applied the pair (`row:payment` keys).
 */
export function buildBankReconcileCsv(preview: BankReconcilePreview, appliedKeys: ReadonlySet<string> = new Set()) {
  const lines: (string | number | null)[][] = [BANK_CSV_HEADER]
  for (const row of preview.rows) {
    const bank = [row.row_number, row.bank_date, row.amount, accountText('末五碼', row.tails.join(' ')), row.memo]
    if (!row.matches.length) {
      lines.push(['銀行入帳', ...bank, '金額待確認（系統對不到）', '是', '', '', '', '', '', '', '', '', '', '', '', ''])
      continue
    }
    for (const match of row.matches) {
      lines.push([
        '銀行入帳', ...bank, `${match.tier} ${match.tier_label}`, match.suggest_only || match.blocked_reasons?.length ? '是' : '否',
        match.order_number, match.order_id, match.payment_id, match.campus, match.contact_name,
        match.payment_status_label, accountText('後五碼', match.system_account), match.system_posted_date,
        match.expected_amount,
        match.changes.map(describeChange).join('；'),
        [...new Set([...match.flag_labels, ...(match.blocked_reasons ?? []).map(reason => reason.detail)])].join('；'),
        match.applied || appliedKeys.has(`${row.row_number}:${match.payment_id}`) ? '是' : '否',
      ])
    }
    if (row.match_total > row.matches.length) {
      lines.push(['銀行入帳', ...bank, `另有 ${row.match_total - row.matches.length} 張候選訂單未列出`, '是',
        '', '', '', '', '', '', '', '', '', '', '', ''])
    }
  }
  for (const item of preview.unposted) {
    lines.push([
      '系統未入帳', '', '', '', '', '', item.reason, '是', item.order_number, item.order_id, item.payment_id,
      item.campus, item.contact_name, item.payment_status_label, accountText('後五碼', item.system_account),
      item.system_posted_date,
      item.expected_amount, '', '', '',
    ])
  }
  return '﻿' + lines.map(line => line.map(cell).join(',')).join('\r\n') + '\r\n'
}

import type { BankApplyItem, BankChange, BankMatch, BankRow } from '../api/bankReconcile'

/** One tickable (bank row, order) pair. */
export function selectionKey(row: Pick<BankRow, 'row_number'>, match: Pick<BankMatch, 'payment_id'>) {
  return `${row.row_number}:${match.payment_id}`
}

/** Values the server overwrites on an already-paid payment only when the user ticks 「確認覆蓋」. */
export function overwriteChanges(row: BankRow, match: BankMatch): BankChange[] {
  if (match.blocked_reasons?.length || match.payment_status !== 'paid'
      || match.flags.includes('refunded') || match.flags.includes('amount_mismatch')) return []
  const changes: BankChange[] = []
  if (match.system_posted_date && match.system_posted_date !== row.bank_date
      && !match.changes.some(change => change.field === 'bank_posted_date')) {
    changes.push({ field: 'bank_posted_date', old: match.system_posted_date, new: row.bank_date })
  }
  return changes
}

export function plannedChanges(row: BankRow, match: BankMatch, overwrite: boolean): BankChange[] {
  if (match.blocked_reasons?.length) return []
  const changes = match.payment_status === 'paid'
    ? match.changes.filter(change => change.field === 'bank_posted_date') : match.changes
  return overwrite ? [...changes, ...overwriteChanges(row, match)] : changes
}

/** Rows with any flag, T3 or T4 are suggestions: tickable one by one after a confirmation, never by 全選. */
export function needsConfirmation(row: BankRow, match: BankMatch) {
  return match.suggest_only || match.tier === 'T3' || match.tier === 'T4' || match.flags.length > 0 || row.flags.length > 0
}

/**
 * 「全選可安全套用的列」: unflagged T1/T2 with something to write and not applied yet. A pair whose payment already
 * carries the same date + amount from another bank row stays tickable one by one, but is never bulk-selected.
 */
export function isBulkSafe(row: BankRow, match: BankMatch, applied: ReadonlySet<string> = new Set()) {
  return (match.tier === 'T1' || match.tier === 'T2') && !needsConfirmation(row, match)
    && plannedChanges(row, match, false).length > 0 && !match.applied && !applied.has(selectionKey(row, match))
    && !(match.applied_other_rows?.length)
}

/** 「第 N 列已套用到此單」: same date + amount applied to this order from another bank row; a hint, never a lock. */
export function appliedElsewhereHint(match: Pick<BankMatch, 'applied_other_rows'>) {
  const others = match.applied_other_rows ?? []
  return others.length ? `第 ${others.join('、')} 列已套用到此單（同日同額已套用，請確認不是同一筆入帳）` : ''
}

export function bulkSafeKeys(rows: BankRow[], applied: ReadonlySet<string> = new Set()) {
  return rows.flatMap(row => row.matches.filter(match => isBulkSafe(row, match, applied)).map(match => selectionKey(row, match)))
}

export interface BankSelection {
  overwrite: boolean
  confirmed: boolean
}

export function buildApplyItem(row: BankRow, match: BankMatch, selection: BankSelection): BankApplyItem {
  return {
    payment_id: match.payment_id,
    bank: {
      row_number: row.row_number, date: row.bank_date, amount: row.amount, tails: row.tails,
      flags: [...new Set([...match.flags, ...row.flags])],
    },
    expected: { status: match.payment_status, bank_account: match.system_account, bank_posted_date: match.system_posted_date },
    changes: plannedChanges(row, match, selection.overwrite).map(change => ({ field: change.field, new: change.new })),
    confirm_suggestion: selection.confirmed,
    confirm_overwrite: selection.overwrite,
  }
}

export interface SelectedPair {
  key: string
  row: BankRow
  match: BankMatch
  selection: BankSelection
}

/** Selected pairs in bank-row order (the order they are shown and sent). */
export function selectedPairs(rows: BankRow[], selected: Record<string, BankSelection>): SelectedPair[] {
  return rows.flatMap(row => row.matches.flatMap(match => {
    const key = selectionKey(row, match)
    const selection = selected[key]
    return selection && plannedChanges(row, match, selection.overwrite).length ? [{ key, row, match, selection }] : []
  }))
}

/**
 * One bank deposit pays one order: once another order on the same bank row is ticked or applied, this pair is
 * locked (the server also rejects a second order for the same bank row). `applied` uses the server's key (date +
 * amount + row number); a same-date same-amount apply on another row (`applied_other_rows`) never locks.
 */
export function rowTakenByOther(row: BankRow, match: Pick<BankMatch, 'payment_id'>,
  selected: Record<string, BankSelection>, applied: ReadonlySet<string> = new Set()) {
  return row.matches.some(other => other.payment_id !== match.payment_id
    && (!!selected[selectionKey(row, other)] || other.applied || applied.has(selectionKey(row, other))))
}

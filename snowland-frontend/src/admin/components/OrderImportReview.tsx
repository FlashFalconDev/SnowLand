import { useState } from 'react'
import { fetchOrderImportFields } from '../api/orderImport'
import type { ImportBatch, ImportEdit, ImportOrderResult, ImportReview } from '../api/orderImport'

const secondary = 'min-h-11 rounded-lg border border-gray-300 px-4 text-sm font-medium dark:border-gray-600 disabled:opacity-50'
const primary = 'min-h-11 rounded-lg bg-violet-700 px-4 text-sm font-semibold text-white disabled:opacity-50'
const fieldClass = 'min-h-11 rounded-lg border border-gray-300 bg-white px-3 dark:border-gray-600 dark:bg-gray-900'
const fields = [
  '匯入訂單編號', '客人指定教練', '指定教練', '校區', '雪場', '課程代碼或名稱',
  '上課日期', '開始時間', '結束時間', '學員人數', '學員程度', '學員姓名',
  '聯絡人姓名', '聯絡電話', '聯絡信箱', '本堂已付金額', '已收款金額',
  '原價', '折扣金額', '指定費金額（台幣）', '加購金額（台幣）', '協助狀況',
]
const currency = new Intl.NumberFormat('zh-TW', { style: 'currency', currency: 'TWD', maximumFractionDigits: 0 })

function PendingOrder({ batchId, order, busy, review }: {
  batchId: number
  order: ImportOrderResult
  busy: boolean
  review: (operation: ImportReview) => Promise<boolean>
}) {
  const [editing, setEditing] = useState(false)
  const [loadingFields, setLoadingFields] = useState(false)
  const [fieldError, setFieldError] = useState('')
  const [editFields, setEditFields] = useState<ImportOrderResult['field_values']>()
  const [row, setRow] = useState(order.row_number)
  const [column, setColumn] = useState('')
  const [draft, setDraft] = useState<string>()
  const [edits, setEdits] = useState<ImportEdit[]>([])
  const [overbookReason, setOverbookReason] = useState('')
  const [memberChoice, setMemberChoice] = useState('')
  const columns = Array.from(new Set([...order.issues.flatMap(issue => issue.columns), ...fields]))
  const field = column || columns[0]
  const rows = order.source_row_numbers ?? [order.row_number]
  const full = order.issues.some(issue => issue.code === 'full')
  const blocked = order.issues.some(issue => issue.level === 'error')
  const currentValue = editFields?.[row]?.[field] ?? ''
  const queuedValue = edits.find(item => item.row_number === row && item.column === field)?.value
  const value = draft ?? queuedValue ?? currentValue
  const changed = Boolean(draft?.trim()) && draft !== (queuedValue ?? currentValue)
  const withEdit = (clear = false): ImportEdit[] => [
    ...edits.filter(item => item.row_number !== row || item.column !== field),
    { row_number: row, column: field, value: clear ? '' : value, ...(clear ? { clear: true } : {}) },
  ]
  const validChoice = memberChoice === 'new' || order.member_choices?.some(choice => choice.ref === memberChoice)
  const cannotConfirm = busy || (full && !overbookReason.trim()) || Boolean(order.member_choices && !validChoice)
  function confirm(deferAssignment = false) {
    void review({
      operation: 'confirm', row_number: order.row_number, allow_overbook: full, overbook_reason: overbookReason.trim(),
      member_choice: order.member_choices ? memberChoice : undefined, defer_assignment: deferAssignment,
      review_token: order.review_token,
    })
  }
  function cancelEdit() {
    setEditing(false)
    setEditFields(undefined)
    setEdits([])
    setDraft(undefined)
  }
  async function openEditor() {
    setLoadingFields(true)
    setFieldError('')
    try {
      setEditFields(await fetchOrderImportFields(batchId, order.row_number))
      setEditing(true)
    } catch {
      setFieldError('無法取得待確認欄位，請重新開啟批次。')
    } finally {
      setLoadingFields(false)
    }
  }
  return <article className={'space-y-2 rounded-lg border p-4 text-sm ' + (order.review_required
    ? 'border-red-300 bg-red-50 dark:border-red-800 dark:bg-red-950/50'
    : 'border-gray-200 dark:border-gray-700')}>
    <h3 className="font-semibold">第 {order.row_number} 列 {order.group_key && '· ' + order.group_key}
      {' · '}{order.review_required ? '須逐筆確認' : '可通過'}{order.lessons != null && ' · ' + order.lessons + ' 堂'}</h3>
    {order.amount != null && <p>Excel 實收 {currency.format(order.amount)}
      {order.expected_amount != null && ' · 議定應收 ' + currency.format(order.expected_amount)}</p>}
    {order.member && !order.member_choices && <p>{order.member.message_zh}</p>}
    <ul className="space-y-1">
      {order.lesson_details?.length ? order.lesson_details.map(lesson => <li key={lesson.row_number}>
        {lesson.group != null && order.lesson_details!.length > 1 && `第 ${lesson.group} 組 · `}
        第 {lesson.row_number} 列 · {lesson.date} {lesson.start}–{lesson.end} · {lesson.course}
        {lesson.duration_hours != null && `（${lesson.duration_hours} 小時）`}
        {lesson.course_fee != null && ' · 課程費 ' + currency.format(lesson.course_fee)} · {lesson.resort}
        {' · '}預定教練 {lesson.coach ?? '待安排'}
        {lesson.designated && <span className="ml-2 rounded-full bg-purple-100 px-2 py-0.5 text-xs font-medium text-purple-900 dark:bg-purple-900/40 dark:text-purple-100">
          客人指定{lesson.requested_coach ? `：${lesson.requested_coach}` : ''}</span>}
      </li>) : Object.entries(order.field_values ?? {}).map(([number, values]) => <li key={number}>
        第 {number} 列 · {values['上課日期'] || '日期待核對'} {values['開始時間'] || '—'}–{values['結束時間'] || '—'}
        {' · '}{values['課程代碼或名稱'] || '課程待核對'} · {values['雪場'] || '雪場待核對'} · 預定教練待安排
      </li>)}
    </ul>
    {order.lesson_amounts && order.lesson_amounts.length > 1 && <details>
      <summary className="cursor-pointer">逐堂金額</summary>
      <ul className="mt-1 space-y-1">{order.lesson_amounts.map(lesson => <li key={lesson.row_number}>
        第 {lesson.row_number} 列
        {lesson.amount != null && ' · 實收 ' + currency.format(lesson.amount)}
        {lesson.expected_amount != null && ' · 應收 ' + currency.format(lesson.expected_amount)}
      </li>)}</ul>
    </details>}
    {order.issues.length > 0 && <ul className="space-y-1">{order.issues.map((issue, index) => <li key={index}>
      第 {issue.row_number} 列{issue.columns.length > 0 && ` · 欄位：${issue.columns.join('、')}`} · {issue.message_zh}
    </li>)}</ul>}
    {editing ? <div className="space-y-2">
      <div className="flex flex-wrap items-end gap-2">
        <label className="grid gap-1">列號<select className={fieldClass} value={row} disabled={busy}
          onChange={event => { setRow(Number(event.target.value)); setDraft(undefined) }}>{rows.map(number => <option key={number}>{number}</option>)}</select></label>
        <label className="grid gap-1">欄位<select className={fieldClass} value={field} disabled={busy}
          onChange={event => { setColumn(event.target.value); setDraft(undefined) }}>{columns.map(name => <option key={name}>{name}</option>)}</select></label>
        <label className="grid flex-1 gap-1">欄位內容<input className={fieldClass} value={value} maxLength={2000}
          disabled={busy} onChange={event => setDraft(event.target.value)} /></label>
      </div>
      <p className="break-words">目前內容：{currentValue || '空白'}</p>
      {edits.length > 0 && <p>另有 {edits.length} 項修改待儲存。</p>}
      <div className="flex flex-wrap gap-2">
        <button type="button" className={secondary} disabled={busy || !changed}
          onClick={() => { setEdits(withEdit()); setDraft(undefined) }}>加入欄位修改</button>
        <button type="button" className={secondary} disabled={busy || !currentValue}
          onClick={() => { setEdits(withEdit(true)); setDraft(undefined) }}>清除此欄</button>
        <button type="button" className={primary} disabled={busy || (!edits.length && !changed)} onClick={async () => {
          if (await review({ operation: 'edit', row_number: order.row_number, edits: changed ? withEdit() : edits })) cancelEdit()
        }}>儲存並重新核對</button>
        <button type="button" className={secondary} disabled={busy} onClick={cancelEdit}>取消修改</button>
      </div>
    </div> : <>
      {order.member_choices && <label className="grid max-w-lg gap-1">訂單所屬帳號
        <select className={fieldClass} value={validChoice ? memberChoice : ''} disabled={busy}
          onChange={event => setMemberChoice(event.target.value)}>
          <option value="">請核對後選擇</option>
          {order.member_choices.map(choice => <option key={choice.ref} value={choice.ref}>接回既有帳號（{choice.label}）</option>)}
          <option value="new">另建帳號</option>
        </select>
      </label>}
      {full && <label className="grid max-w-lg gap-1">超賣原因（逐筆確認時必填）
        <input className={fieldClass} value={overbookReason} disabled={busy} maxLength={1000} onChange={e => setOverbookReason(e.target.value)} />
      </label>}
      <div className="flex flex-wrap gap-2">
        <button type="button" className={primary} disabled={cannotConfirm} onClick={() => confirm()}>
          {blocked ? '重新核對並嘗試確認' : '確認這張訂單'}
        </button>
        {order.can_defer_assignment && <button type="button" className={secondary} disabled={cannotConfirm}
          onClick={() => confirm(true)}>先建單，待人工排課</button>}
        <button type="button" className={secondary} disabled={busy || loadingFields}
          onClick={() => void openEditor()}>{loadingFields ? '讀取欄位中…' : '修改欄位'}</button>
        <button type="button" className={secondary} disabled={busy}
          onClick={() => void review({ operation: 'discard', row_number: order.row_number })}>剔除</button>
      </div>
      {fieldError && <p role="alert">{fieldError}</p>}
    </>}
  </article>
}

export default function OrderImportReview({ batch, busy, bulk, review }: {
  batch: ImportBatch
  busy: boolean
  bulk: () => Promise<void>
  review: (operation: ImportReview) => Promise<boolean>
}) {
  const processed = new Set(batch.commit_results?.map(order => order.row_number))
  const pending = batch.order_results.filter(order => !processed.has(order.row_number))
  return <section className="rounded-xl border border-gray-200 bg-white p-5 dark:border-gray-700 dark:bg-gray-800"
    aria-labelledby="pending-review">
    <h2 id="pending-review" className="text-lg font-semibold">待確認區</h2>
    <p className="mt-2 text-sm" role="status">待確認 {pending.length} 張 · 可全部通過 {batch.summary.committable} 張。
      待確認列保留 24 小時，逾期自動結案。確認後才建立訂單。</p>
    {pending.length > 0 && <div className="my-4 flex flex-wrap gap-2">
      <button type="button" className={primary} onClick={() => void bulk()}
        disabled={busy || !batch.summary.committable}>全部通過</button>
      <button type="button" className={secondary} disabled={busy} onClick={() => {
        if (window.confirm('剔除這批所有尚未確認的訂單？')) void review({ operation: 'discard' })
      }}>剔除本批待確認單</button>
    </div>}
    <div className="space-y-3">{pending.map(order =>
      <PendingOrder key={order.row_number} batchId={batch.batch_id} order={order} busy={busy} review={review} />)}
    </div>
  </section>
}

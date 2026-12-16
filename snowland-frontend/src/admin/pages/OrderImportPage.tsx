import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import OrderImportReview from '../components/OrderImportReview'
import OrderReconcileCard from '../components/OrderReconcileCard'
import { Link } from 'react-router-dom'
import { CheckCircle2, Download, Upload } from 'lucide-react'
import { currentClientCode } from '@/utils/tenant'
import {
  commitOrderImport, downloadOrderImportTemplate, fetchOrderImport, fetchPendingOrderImports, previewOrderImport,
  reviewOrderImport, type ImportBatch, type ImportIssue, type ImportReview, type OrderImportType,
} from '../api/orderImport'

const card = 'rounded-xl border border-gray-200 bg-white p-5 dark:border-gray-700 dark:bg-gray-800'
const primary = 'inline-flex min-h-11 items-center justify-center gap-2 rounded-lg bg-violet-700 px-4 py-2 text-sm font-semibold text-white hover:bg-violet-800 disabled:cursor-not-allowed disabled:opacity-50'
const secondary = 'inline-flex min-h-11 items-center justify-center gap-2 rounded-lg border border-gray-300 px-4 py-2 text-sm font-medium dark:border-gray-600 disabled:opacity-50'
const money = new Intl.NumberFormat('zh-TW', { style: 'currency', currency: 'TWD', maximumFractionDigits: 0 })
const formatAmount = (value: number | null | undefined, missing = '待核對') => value == null ? missing : money.format(value)
const previewLabels = {
  ready: '可匯入（請核對）',
  error: '請改檔後重傳',
  full: '滿堂預設跳過',
  skipped: '已匯入，本次跳過',
  failed: '匯入失敗',
  created: '匯入成功',
} as const
const filters = [['all', '全部'], ['ready', previewLabels.ready], ['error', previewLabels.error], ['full', previewLabels.full]] as const
const importTypes = [['general', '一般課程'], ['photo', '雪地攝影']] as const
type Filter = typeof filters[number][0]

function errorMessage(error: unknown, fallback: string) {
  const response = error as { response?: { data?: { detail?: unknown }, status?: number } }
  const detail = response?.response?.data?.detail
  if (response?.response?.status === 403) return '目前沒有匯入權限，或此學校已停用匯入。'
  return typeof detail === 'string' ? detail : fallback
}

function IssueBadge({ issue }: { issue: ImportIssue }) {
  if (issue.level === 'error') return <span className="font-semibold text-red-700 dark:text-red-300">錯誤</span>
  if (issue.code === 'full') return <span className="font-semibold text-amber-800 dark:text-amber-300">已滿堂</span>
  if (issue.code === 'closed') return <span className="font-semibold text-orange-800 dark:text-orange-300">停收</span>
  if (issue.level === 'warning') return <span className="font-semibold text-amber-800 dark:text-amber-300">請核對</span>
  return <span className="text-gray-600 dark:text-gray-300">{issue.code === 'already_imported' ? '已匯入' : '通過'}</span>
}

function PreviewDetails({ batch }: { batch: ImportBatch }) {
  const [filter, setFilter] = useState<Filter>('all')
  const { summary } = batch
  const photo = summary.import_type === 'photo'
  const orderStatus = new Map(batch.order_results.map(order => [order.row_number, order.status]))
  const statusFor = (issue: ImportIssue) => orderStatus.get(issue.order_row_number ?? issue.row_number) ?? 'error'
  const visible = batch.row_results.filter(issue => filter === 'all' || filter === statusFor(issue))
  const empty = summary.lessons === 0 ? '這份檔案沒有正式資料列。' : '沒有符合篩選條件的資料。'
  return <section className={card} aria-labelledby="import-preview">
    <h2 id="import-preview" className="text-lg font-semibold">預覽匯入內容</h2>
    {!photo && <p className="mt-2 text-sm text-gray-600 dark:text-gray-300">試算表共辨識 {summary.orders} 張訂單。請核對下方每張單的堂數。</p>}
    <dl className="mt-4 grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6">
      {[
        [photo ? '預設可處理' : '預設可建單', `${summary.committable} 筆`], ['有警告', `${summary.warning_orders} 筆`],
        ['請改檔後重傳', `${summary.blocked_orders} 張`], ['滿堂預設跳過', `${summary.skipped_full} 張`],
        ['已匯入，本次跳過', `${summary.already_imported} 張`], ['預設可匯入實收', money.format(summary.amount)],
      ].map(([label, value]) => <div key={label} className="rounded-lg bg-gray-50 p-3 dark:bg-gray-900">
        <dt className="text-sm text-gray-600 dark:text-gray-300">{label}</dt><dd className="mt-1 text-lg font-semibold">{value}</dd>
      </div>)}
    </dl>
    {summary.skipped_examples > 0 && <p className="mt-3 text-sm text-gray-600 dark:text-gray-300">已跳過 {summary.skipped_examples} 列範例。</p>}
    <div className="my-4 flex flex-wrap gap-2" role="group" aria-label="篩選預覽">
      {filters.map(([value, label]) => <button key={value} type="button" aria-pressed={filter === value}
        onClick={() => setFilter(value)} className={filter === value ? primary : secondary}>{label}</button>)}
    </div>
    <ul aria-label="逐列驗證結果" className="max-h-[32rem] space-y-2 overflow-y-auto sm:hidden">
      {visible.map((issue, index) => <li key={index} className="space-y-1 break-words rounded-lg border border-gray-200 p-3 text-sm dark:border-gray-700">
        <p className="font-medium">第 {issue.row_number} 列{issue.group_key && ` · ${issue.group_key}`}</p>
        <p><IssueBadge issue={issue} /> · {previewLabels[statusFor(issue)]}</p>
        {issue.columns.length > 0 && <p className="text-gray-600 dark:text-gray-300">{issue.columns.join('、')}</p>}
        <p>{issue.message_zh}</p>
      </li>)}
      {visible.length === 0 && <li className="p-3 text-sm text-gray-600 dark:text-gray-300">{empty}</li>}
    </ul>
    <div className="hidden max-h-[32rem] overflow-auto rounded-lg border border-gray-200 dark:border-gray-700 sm:block">
      <table className="w-full min-w-[36rem] text-left text-sm">
        <thead className="sticky top-0 bg-gray-50 dark:bg-gray-900"><tr>
          {['列號', photo ? '訂單編號' : '匯入訂單編號', '狀態', '欄位', '處理結果與下一步'].map(label => <th key={label} scope="col" className="whitespace-nowrap px-3 py-2">{label}</th>)}
        </tr></thead>
        <tbody className="divide-y divide-gray-200 dark:divide-gray-700">
          {visible.map((issue, index) => <tr key={index}>
            <td className="px-3 py-2 align-top">{issue.row_number}</td>
            <td className="max-w-40 break-words px-3 py-2 align-top">{issue.group_key || '—'}</td>
            <td className="min-w-28 px-3 py-2 align-top">
              <IssueBadge issue={issue} />
              <span className="mt-1 block text-xs text-gray-600 dark:text-gray-300">{previewLabels[statusFor(issue)]}</span>
            </td>
            <td className="px-3 py-2 align-top">{issue.columns.join('、') || '—'}</td>
            <td className="px-3 py-2 align-top">{issue.message_zh}</td>
          </tr>)}
          {visible.length === 0 && <tr><td colSpan={5} className="p-4 text-center text-gray-600 dark:text-gray-300">
            {empty}
          </td></tr>}
        </tbody>
      </table>
    </div>
    {batch.order_results.length > 0 && <details open className="mt-4">
      <summary className="min-h-11 cursor-pointer py-2 font-medium">{photo ? '掛回主堂與獨立攝影金額' : '逐單金額與會員綁定'}</summary>
      <ul className="max-h-64 space-y-2 overflow-auto text-sm">
        {batch.order_results.map(order => <li key={order.row_number} className="break-words">
          第 {order.row_number} 列 · {order.group_key} · {previewLabels[order.status]}
          {order.photo_mode === 'attach' ? <> · 掛回主課{order.order_number &&
            ` · ${order.order_number} · ${order.booking_date
              ? `${order.booking_date} ${order.booking_start_time ?? ''}–${order.booking_end_time ?? ''}`
                + `${order.booking_resort ? ` ${order.booking_resort}` : ''}（主堂 ID ${order.booking_id}）`
              : `堂次 #${order.booking_id}`}`
            + ` · 主堂加購 ${formatAmount(order.main_addon_fee, '未知')}`}</> :
            order.photo_mode === 'standalone' ? <> · 獨立攝影訂單{order.expected_amount != null && order.amount != null &&
              ` · 應收 ${money.format(order.expected_amount)} · 實收 ${money.format(order.amount)}`}</> :
            <>{order.lessons != null && ` · ${order.lessons} 堂`} · 各堂 Q 實收加總 {formatAmount(order.amount)}
              {' · 首列 AB 整單實收 '}{formatAmount(order.reported_amount, '未填或無效')}
              {' · Q 加總－AB '}{formatAmount(order.amount_difference)}
              {' · 整單應收 '}{formatAmount(order.expected_amount ?? order.price_gap?.expected_amount)}
              {' · 整單應收－實收 '}{formatAmount(order.balance_amount ?? order.price_gap?.balance_amount)}
            </>}
          {order.member && <> · {order.member.message_zh}</>}
          {order.price_gap && order.amount != null && <p className="mt-1 font-medium text-amber-800 dark:text-amber-200">
            應收 {money.format(order.price_gap.expected_amount)} · 實收 {money.format(order.amount)} · {
              order.price_gap.balance_amount === 0
                ? '各堂差額互抵'
                : `${order.price_gap.balance_amount > 0 ? '待補款' : '待退款'} ${money.format(Math.abs(order.price_gap.balance_amount))}`
            }
          </p>}
          {!order.photo_mode && order.lesson_amounts?.length ? <ul className="mt-1 space-y-1 text-gray-600 dark:text-gray-300">
            {order.lesson_amounts.map(lesson => <li key={lesson.row_number}>
              第 {lesson.row_number} 列 · Q 實收 {formatAmount(lesson.amount)} · Y−Z 應收 {formatAmount(lesson.expected_amount)} ·
              {' '}應收－實收 {formatAmount(lesson.balance_amount)} · 課程基礎費 {formatAmount(lesson.course_fee)} ·
              {' '}指定費 {formatAmount(lesson.coach_fee, '未知')} · 加購 {formatAmount(lesson.addon_fee, '未知')}
            </li>)}
          </ul> : null}
        </li>)}
      </ul>
    </details>}
  </section>
}

function CommitResults({ batch, clientCode }: { batch: ImportBatch, clientCode: string }) {
  const { summary } = batch
  const schedulingLabels = { assigned: '已排課', pending_confirmation: '待教練確認', manual: '需人工安排' } as const
  const ungrouped = batch.row_results.filter(issue => !issue.group_key && issue.level === 'error')
  return <section className={card} aria-labelledby="import-result">
    <h2 id="import-result" className="flex items-center gap-2 text-lg font-semibold"><CheckCircle2 size={20} />匯入結果</h2>
    <p role="status" className="mt-2">成功 {summary.created ?? 0} 張，跳過 {summary.skipped ?? 0} 張，失敗 {summary.failed ?? 0} 張。</p>
    <ul className="mt-4 space-y-3 text-sm">
      {batch.commit_results?.map(order => <li key={order.row_number} className="break-words rounded-lg bg-gray-50 p-3 dark:bg-gray-900">
        <p className="font-semibold">第 {order.row_number} 列 · {order.group_key} · {
          order.discarded ? '已剔除' : order.status === 'created' ? '匯入成功' : order.status === 'skipped' ? '已跳過' : '匯入失敗'
        }</p>
        {order.order_id && <Link className="inline-flex min-h-11 items-center font-semibold text-violet-700 underline dark:text-violet-300"
          to={'/' + clientCode + '/console/orders/edit?order_id=' + order.order_id}>{order.order_number}</Link>}
        {order.reviewed_at && <p className="text-gray-600 dark:text-gray-300">
          操作者 #{order.reviewed_by_id} · {new Date(order.reviewed_at).toLocaleString('zh-TW')}
        </p>}
        {order.overbooked && <p className="text-amber-800 dark:text-amber-300">已記錄超賣匯入</p>}
        {order.scheduling?.map(lesson => <p key={lesson.row_number}>
          第 {lesson.row_number} 列 · {schedulingLabels[lesson.status]}{lesson.reason && ` · ${lesson.reason}`}
        </p>)}
        {order.issues.map((issue, index) => <p key={index}>
          第 {issue.row_number} 列{issue.columns.length > 0 && ` · ${issue.columns.join('、')}`} · {issue.message_zh}
        </p>)}
      </li>)}
      {ungrouped.map(issue => <li key={issue.row_number}>第 {issue.row_number} 列 · {issue.message_zh}</li>)}
    </ul>
    {Boolean(summary.created) && <p className="mt-4 text-sm">客人可用原有帳號登入<Link className="mx-1 font-medium text-violet-700 underline dark:text-violet-300"
      to={'/' + clientCode + '/membership'}>會員專區</Link>查看訂單並填寫課前資料。可複製會員專區網址給客人。</p>}
  </section>
}

export default function OrderImportPage() {
  const [file, setFile] = useState<File | null>(null)
  const [batch, setBatch] = useState<ImportBatch | null>(null)
  const [action, setAction] = useState<'download' | 'preview' | 'commit' | 'review' | null>(null)
  const [error, setError] = useState('')
  const [confirmed, setConfirmed] = useState(false)
  const [allowOverbook, setAllowOverbook] = useState(false)
  const [reason, setReason] = useState('')
  const [importType, setImportType] = useState<OrderImportType>('general')
  const photo = importType === 'photo'
  const clientCode = currentClientCode()
  const pendingList = useQuery({
    queryKey: ['order-import-pending', clientCode], queryFn: fetchPendingOrderImports, enabled: !photo,
  })
  const eligibleCount = batch ? batch.summary.committable + (allowOverbook ? batch.summary.skipped_full : 0) : 0
  const eligibleAmount = batch ? batch.summary.amount + (allowOverbook ? batch.summary.full_amount : 0) : 0

  function selectFile(next: File | null) {
    setFile(next)
    setBatch(null)
    setConfirmed(false)
    setAllowOverbook(false)
    setReason('')
    setError('')
  }

  async function download() {
    setAction('download')
    setError('')
    try {
      const url = URL.createObjectURL(await downloadOrderImportTemplate(importType))
      const link = document.createElement('a')
      link.href = url
      link.download = photo ? 'snowland-photo-import-template.xlsx' : 'snowland-order-import-template.xlsx'
      link.click()
      setTimeout(() => URL.revokeObjectURL(url), 1000)
    } catch (err) {
      setError(errorMessage(err, '範本下載失敗，請重試。'))
    } finally {
      setAction(null)
    }
  }

  async function preview() {
    if (!file || action) return
    if (!/\.(xlsx|csv)$/i.test(file.name)) {
      setError('請選擇 .xlsx 或 .csv 檔案。')
      return
    }
    if (file.size > 5 * 1024 * 1024) {
      setError('檔案不可超過 5 MB。')
      return
    }
    setBatch(null)
    setConfirmed(false)
    setAllowOverbook(false)
    setReason('')
    setAction('preview')
    setError('')
    try {
      setBatch(await previewOrderImport(file, importType))
      if (!photo) void pendingList.refetch()
    } catch (err) {
      setError(errorMessage(err, '預覽失敗，請重試或重新選擇檔案。'))
    } finally {
      setAction(null)
    }
  }

  async function openPending(batchId: number) {
    setAction('review')
    setError('')
    try {
      setBatch(await fetchOrderImport(batchId))
    } catch (err) {
      setError(errorMessage(err, '無法讀取待確認批次。'))
    } finally {
      setAction(null)
    }
  }

  async function review(operation: ImportReview) {
    if (!batch || action) return false
    setAction('review')
    setError('')
    try {
      setBatch(await reviewOrderImport(batch.batch_id, operation))
      void pendingList.refetch()
      return true
    } catch (err) {
      setError(errorMessage(err, '待確認操作未完成，請重試。'))
      return false
    } finally {
      setAction(null)
    }
  }

  async function commit() {
    if (!batch || (!photo && !batch.summary.committable) || action) return
    if (photo && (!confirmed || !eligibleCount || (allowOverbook && !reason.trim()))) return
    setAction('commit')
    setError('')
    try {
      setBatch(await commitOrderImport(batch.batch_id, photo && allowOverbook, photo ? reason.trim() : ''))
      if (!photo) void pendingList.refetch()
    } catch (err) {
      setError(errorMessage(err, '暫時無法取得匯入結果。請用相同設定重試確認。'))
    } finally {
      setAction(null)
    }
  }

  return <div className="space-y-5 text-gray-900 dark:text-gray-100" aria-busy={action !== null}>
    <h1 className="text-2xl font-bold">匯入已購訂單</h1>
    <section className={card}>
      <h2 className="text-lg font-semibold">填寫並上傳範本</h2>
      <div className="mt-3 flex flex-wrap gap-2" role="group" aria-label="匯入類型">
        {importTypes.map(([value, label]) => <button key={value} type="button" aria-pressed={importType === value}
          className={importType === value ? primary : secondary} disabled={Boolean(action)} onClick={() => {
            if (importType === value) return
            setImportType(value)
            selectFile(null)
          }}>{label}</button>)}
      </div>
      {photo ? <div className="mt-3 space-y-2 text-sm text-gray-600 dark:text-gray-300">
        <p><strong>掛回主課</strong>　填主課的校區代碼或名稱、單號類型及主課訂單編號。選「全部校區」仍會依這一列填的校區比對。</p>
        <ul className="list-disc space-y-1 pl-5">
          <li>系統訂單編號：從主課訂單詳情複製「系統訂單編號」。請勿填訂單列表上的 YYYYMMDD-NNNN。</li>
          <li>原匯入訂單編號：填當初匯入主課的檔案 B 欄「匯入訂單編號」。</li>
        </ul>
        <p>主課有多堂時，填拍攝日期（同一天多堂再填開始時間）就能指定是哪一堂，也可以填雪場或主堂 ID。結束時間不使用。</p>
        <p>依預覽確認掛到哪一堂（日期、時間、雪場、主堂 ID）及已記錄的加購。攝影費填在一般課程範本的主課列，掛回只補記項目，聯絡、人數與金額欄留空。</p>
        <p><strong>獨立攝影</strong>　依範本填攝影項目、雪場、拍攝日期與時段、聯絡、應收和實收。每列建立自己的攝影訂單、預約與收款，攝影人員待行政安排。</p>
      </div> : <>
      <p className="mt-3 text-sm text-gray-600 dark:text-gray-300">從最後一列範例的下一列開始填。一堂填一列，同一團連續天要合成一張單時，各堂 B 欄複製相同的匯入訂單編號。聯絡和付款資料只填首列。行政安排填 P 欄，客人指定填 AF 欄，兩欄填姓名或 ID。客人指定優先，兩欄留空時系統會安排符合條件的教練。</p>
      <p className="mt-2 text-sm text-gray-600 dark:text-gray-300">同單攝影另填一列，沿用主課單號，堂次備註整格只寫「隨單加購」，排課資料和金額留空。攝影應收計入對應主課列的 Y 原價，新版範本另在 AE 填加購金額以拆帳。攝影已收的部分也要計入同一堂 Q 實收。</p>
      <p className="mt-2 text-sm text-gray-600 dark:text-gray-300">同一張單、同雪場、同課程、同日期與時段的兩列，會依「堂次備註」或第一列「備註」的組別標記、學員姓名（連人數一起比）與教練判斷是否同組。若被判為重複、其實是不同組，請兩列（兩組）都填組別備註且內容不同（「堂次備註」或「備註」皆可）才會放行；只替其中一組加備註仍會被擋。</p>
      <p className="mt-2 text-sm text-gray-600 dark:text-gray-300">多堂或有差價時，首列 AB 填整單實收，須等於各堂 Q 加總。各堂實收相同或有差價時，請逐堂填 Y 原價與適用的 Z 折扣。待補款或待退款會列在「對帳與差額」。</p>
      <p className="mt-2 text-sm text-gray-600 dark:text-gray-300">新版範本的 AD 指定費與 AE 加購留空表示未知，填 0 表示確認無費用。填了 AD 或 AE 時，Y 原價須包含這些費用。舊版範本也能上傳。</p>
      </>}
      <button type="button" className={secondary + ' mt-3'} disabled={Boolean(action)} onClick={download}>
        <Download size={16} />{action === 'download' ? '下載中…' : photo ? '下載雪地攝影 Excel 範本' : '下載 Excel 範本'}
      </button>
      <form className="mt-5 flex flex-wrap items-end gap-3" onSubmit={event => { event.preventDefault(); void preview() }}>
        <div>
          <label htmlFor="order-import-file" className="block text-sm font-medium">選擇訂單檔案</label>
          <input key={importType} id="order-import-file" type="file" accept=".xlsx,.csv" aria-describedby="import-file-limits"
            className="mt-2 block max-w-full text-sm" disabled={Boolean(action)}
            onChange={event => selectFile(event.target.files?.[0] ?? null)} />
          <p id="import-file-limits" className="mt-2 text-sm text-gray-600 dark:text-gray-300">Excel 或 CSV，最多 5 MB、2,000 列。</p>
        </div>
        <button type="submit" className={primary} disabled={!file || Boolean(action) || (batch !== null && batch.status !== 'previewed')}>
          <Upload size={16} />{action === 'preview' ? '驗證中…' : batch ? '重新預覽' : '上傳並預覽'}
        </button>
        {file && <button type="button" className={secondary} disabled={Boolean(action)} onClick={() => {
          const input = document.getElementById('order-import-file') as HTMLInputElement
          input.value = ''
          selectFile(null)
        }}>重新選擇檔案</button>}
      </form>
    </section>

    {error && <p role="alert" className="rounded-lg bg-red-50 p-4 text-sm text-red-800 dark:bg-red-950 dark:text-red-200">{error}</p>}
    {action === 'commit' && <p role="status" className="text-sm">正在重新驗證並逐單匯入，請保留此頁。</p>}
    {!photo && Boolean(pendingList.data?.length) && <section className={card}>
      <label className="grid max-w-md gap-2">開啟待確認批次
        <select className={secondary} value={batch?.status === 'previewed' ? batch.batch_id : ''} disabled={Boolean(action)}
          onChange={event => { if (event.target.value) void openPending(Number(event.target.value)) }}>
          <option value="">選擇批次</option>
          {pendingList.data?.map(row => <option key={row.id} value={row.id}>#{row.id} · {row.filename}</option>)}
        </select>
      </label>
    </section>}
    {!photo && batch?.status === 'previewed' && <OrderImportReview key={batch.batch_id}
      batch={batch} busy={Boolean(action)} bulk={commit} review={review} />}
    {photo && batch?.status === 'previewed' && <>
      <PreviewDetails key={batch.batch_id} batch={batch} />
      {batch.summary.committable + batch.summary.skipped_full > 0 && <section className={card}>
        <h2 className="text-lg font-semibold">確認匯入</h2>
        <p className="mt-2 text-sm text-gray-600 dark:text-gray-300">預計處理 {eligibleCount} {photo ? '筆' : '張'}，實收 {money.format(eligibleAmount)}。{photo
          ? '確認時會重新核對主課堂次及獨立攝影名額，獨立攝影建單後立即佔位。'
          : '確認時會重新檢查名額與排課，建單後立即佔位。'}</p>
        <label className="mt-2 flex min-h-11 items-center gap-2 text-sm">
          <input type="checkbox" checked={confirmed} disabled={Boolean(action)} onChange={event => setConfirmed(event.target.checked)} />
          我已核對預覽
        </label>
        {batch.summary.closed > 0 && <p className="mb-2 text-sm text-orange-800 dark:text-orange-300">停收時段仍可匯入已售訂單。</p>}
        {batch.summary.skipped_full > 0 && <div className="rounded-lg bg-amber-50 p-3 dark:bg-amber-950">
          <p className="text-sm text-amber-900 dark:text-amber-100">預設跳過名額不足的訂單。超賣匯入須填寫原因。</p>
          <label className="flex min-h-11 items-center gap-2 text-sm">
            <input type="checkbox" checked={allowOverbook} disabled={Boolean(action)}
              onChange={event => setAllowOverbook(event.target.checked)} />允許超賣匯入
          </label>
          {allowOverbook && <label className="block text-sm font-medium">超賣原因（必填）
            <textarea className="mt-2 block w-full rounded-lg border border-gray-300 px-3 py-2 dark:border-gray-600 dark:bg-gray-900"
              value={reason} onChange={event => setReason(event.target.value)} maxLength={1000} disabled={Boolean(action)} rows={2} />
          </label>}
        </div>}
        <button type="button" className={primary + ' mt-4'} onClick={commit}
          disabled={!confirmed || !eligibleCount || Boolean(action) || (allowOverbook && !reason.trim())}>
          {action === 'commit' ? '匯入中…' : '確認匯入已購訂單'}
        </button>
      </section>}
    </>}
    {batch && (batch.status !== 'previewed' || Boolean(batch.commit_results?.length)) && <CommitResults batch={batch} clientCode={clientCode} />}
    <OrderReconcileCard clientCode={clientCode} />
  </div>
}

import { completionEvidenceLabels } from '../components/LessonTeachingContent'
import type { CampusManagerOrder, OrdersPage as OrdersPageData, OrderWorkflow } from '../api/orders'
import { currentClientCode, campusScopeKey } from '@/utils/tenant'
/**
 * 訂單管理（接 API）
 */
import { useEffect, useRef, useState } from 'react'
import { useQuery, useMutation, useQueryClient, keepPreviousData } from '@tanstack/react-query'
import { Search, X, Eye, Edit2, Calendar, User, CreditCard, MapPin, Loader2, AlertCircle, Save, Zap, Mail, Link2, ChevronLeft, ChevronRight, Copy } from 'lucide-react'
import { bulkRescheduleOrders, previewBulkReschedule, type BulkReschedulePreview, type BulkRescheduleResponse, type BulkRescheduleSelection, fetchOrder, fetchOrdersPaged, fetchCampusManagerOrdersPaged, fetchGuestPaymentLink, updateOrder, rejectOrderTransferReport, setOrderSchedulingLock, completeOrderCourse, saveClassGroupLink, previewOrderRefund, requestOrderCancellation, changeOrderTestStatus, fetchGroupMergeTargets, mergeOrderGroups, type GroupMergeTarget, type Order, type OrderTestStatusBlockReason, type PaymentStatus } from '../api/orders'
import { fetchAdminMe } from '../api/auth'
import { restoreOrderDesignatedCoach } from '../api/orders'
import { Link, useSearchParams } from 'react-router-dom'
import { fetchOrderEmailMode, sendOrderEmail } from '../api/extras'
import { useNotification } from '../context'
import { formatAbilityLevel } from '@/utils/learningProgress'
import { hasAdminPermission } from '../permissions'
import ManualNotificationComposer from '../components/ManualNotificationComposer'
import ClassGroupQRPanel from '../components/ClassGroupQRPanel'
import CancellationStatusPanel from '../components/CancellationStatusPanel'
import OrderExportForm from '../components/OrderExportForm'
import OrderDateFilters from '../components/OrderDateFilters'
import { readOrderListFilters, updateOrderListFilters } from '../orderListFilters'
import { orderListStudentName } from '../orderListStudentName'
import { ExpiredOrderRecoveryPanel } from '../components/ExpiredOrderRecoveryPanel'
import { openDashboardRefreshChannel } from '../dashboardRefresh'
import OrderAmendmentDialog from '../components/OrderAmendmentDialog'
import CompletedResortCorrection, { canCorrectCompletedResort } from '../components/CompletedResortCorrection'
import AmendmentBalancesPanel, { amendmentBalanceLabel } from '../components/AmendmentBalancesPanel'
import OrderCurrencySummary from '../components/OrderCurrencySummary'
import OrderMarketingSource from '../components/OrderMarketingSource'
import OrderReferrerPanel from '../components/OrderReferrerPanel'
import OrderCoachAvailability from '../components/OrderCoachAvailability'
import DesignatedCoachCheck from '../components/DesignatedCoachCheck'
import { OrderCardPaymentPanel } from '../components/NewebpaySettingsPanel'
import { PaymentRecipientNamePanel } from '../components/PaymentRecipientNamePanel'
import { settlementAmount } from '../../components/booking/SettlementSummary'
import { formatPaymentValue, quoteJpyPreview } from '../../utils/settlementPreview'
import { useAdminDialog } from '../hooks/useAdminDialog'
import BulkRescheduleDialog from '../components/BulkRescheduleDialog'
import GroupMergeDialog from '../components/GroupMergeDialog'
import GroupMemberOriginsDialog from '../components/GroupMemberOriginsDialog'
import { previewGroupMemberReconciliation, confirmGroupMemberReconciliation, fetchGroupMemberOrigins, type GroupMemberPair, type GroupMemberReconcilePreview, type GroupMemberOrigin } from '../api/orders'
import GroupSplitDialog from '../components/GroupSplitDialog'
import SplitCoachSubstitution, { type CoachSubstitutionNotices } from '../components/SplitCoachSubstitution'
import OrderRevisionReason from '../components/OrderRevisionReason'
import { groupMergeErrorMessage, type GroupMergeChoice } from '../groupMerge'
import { BULK_RESCHEDULE_LIMIT, filtersFromList, hasBulkReschedulable, mergeRetryResult, retrySelection, selectOrderPage, toggleOrderSelection } from '../bulkReschedule'

const PRIMARY = '#8b5cf6'
const taipeiDate = new Intl.DateTimeFormat('sv-SE', {
  timeZone: 'Asia/Taipei', year: 'numeric', month: '2-digit', day: '2-digit',
})

const STATUS_LABEL: Record<string, { label: string; cls: string }> = {
  created: { label: '已建立', cls: 'bg-gray-100 text-gray-700 dark:bg-gray-700 dark:text-gray-300' },
  cancelled: { label: '已取消', cls: 'bg-red-100 text-red-700 dark:bg-red-900/30 dark:text-red-400' },
  auto_assigned: { label: '已自動排定', cls: 'bg-green-100 text-green-700 dark:bg-green-900/30 dark:text-green-400' },
  manually_assigned: { label: '人工排定', cls: 'bg-blue-100 text-blue-700 dark:bg-blue-900/30 dark:text-blue-400' },
  pending_coach_confirmation: { label: '等待教練確認', cls: 'bg-yellow-100 text-yellow-700 dark:bg-yellow-900/30 dark:text-yellow-400' },
  auto_assignment_failed: { label: '排定失敗', cls: 'bg-red-100 text-red-700 dark:bg-red-900/30 dark:text-red-400' },
  manual_assignment_needed: { label: '需人工排定', cls: 'bg-yellow-100 text-yellow-700 dark:bg-yellow-900/30 dark:text-yellow-400' },
  completed: { label: '已完成', cls: 'bg-purple-100 text-purple-700 dark:bg-purple-900/30 dark:text-purple-400' },
  form_filled: { label: '已填表單', cls: 'bg-blue-100 text-blue-700 dark:bg-blue-900/30 dark:text-blue-400' },
  deleted: { label: '已刪除', cls: 'bg-gray-100 text-gray-600 dark:bg-gray-700 dark:text-gray-400' },
}

const PAYMENT_LABEL: Record<string, { label: string; cls: string }> = {
  unpaid: { label: '未付款', cls: 'bg-gray-100 text-gray-700 dark:bg-gray-700 dark:text-gray-300' },
  pending: { label: '待確認', cls: 'bg-yellow-100 text-yellow-700 dark:bg-yellow-900/30 dark:text-yellow-400' },
  paid: { label: '已付款', cls: 'bg-green-100 text-green-700 dark:bg-green-900/30 dark:text-green-400' },
  expired: { label: '已過期', cls: 'bg-red-100 text-red-700 dark:bg-red-900/30 dark:text-red-400' },
  refunded: { label: '已退款', cls: 'bg-gray-100 text-gray-600 dark:bg-gray-700 dark:text-gray-400' },
}

const getStatusPill = (s: string) => STATUS_LABEL[s] || { label: s, cls: 'bg-gray-100 text-gray-700' }
// 自家教練額滿、靠支援教練才成立的訂單：客服指派教練前客人不能付款，列表與詳情都要看得出來。
const getReservationPill = (r: { status: string; requires_support_confirmation?: boolean }) =>
  r.requires_support_confirmation && ['created', 'manual_assignment_needed'].includes(r.status)
    ? { label: '需支援教練確認', cls: 'bg-rose-100 text-rose-700 dark:bg-rose-900/30 dark:text-rose-300' }
    : getStatusPill(r.status)
// 一張訂單有多筆課程時，任一筆待支援教練確認就要顯示該徽章，不只看第一筆。
const getOrderStatusPill = (reservations: Order['reservations']) => {
  const waiting = reservations.find((r) => r.requires_support_confirmation && ['created', 'manual_assignment_needed'].includes(r.status))
  const target = waiting || reservations[0]
  return target ? getReservationPill(target) : { label: '無', cls: '' }
}
function getPaymentPill({ payment_status, received_settlement, amendment_balance }: Order) {
  if (payment_status === 'paid' && received_settlement?.currency === 'TWD' && amendment_balance) {
    return { label: '原款已收，差額待結清', cls: 'bg-amber-100 text-amber-900 dark:bg-amber-950 dark:text-amber-200' }
  }
  return PAYMENT_LABEL[payment_status] || { label: payment_status, cls: 'bg-gray-100 text-gray-700' }
}
function OrderListPaymentPills({ order }: { order: Order }) {
  const payment = getPaymentPill(order)
  const reported = order.has_unrejected_transfer_report
  const pendingOrUnpaid = order.payment_status === 'pending' || order.payment_status === 'unpaid'
  return <div className="flex flex-wrap gap-1">
    {(!reported || !pendingOrUnpaid) && <span className={`rounded-full px-2 py-1 text-xs font-medium ${payment.cls}`}>{payment.label}</span>}
    {reported && <span className={`rounded-full px-2 py-1 text-xs font-medium ${PAYMENT_LABEL.pending.cls}`}>已回報待確認</span>}
  </div>
}
const PAYMENT_METHOD_LABEL: Record<string, string> = {
  newebpay: '藍新支付', TT: '銀行匯款', bank_transfer: '銀行匯款', credit_card: '信用卡', apple_pay: 'Apple Pay', google_pay: 'Google Pay',
}
const LANGUAGE_LABEL: Record<string, string> = { zh: '中文', en: '英文', ja: '日文' }
const REVISION_LABEL: Record<string, string> = { create: '建立訂單', update: '修改訂單', modify: '修改訂單', cancellation: '取消訂單', cancel: '取消申請', mark_test: '標記測試訂單', unmark_test: '取消測試標記' }

function CapacityConflictBanner({ conflict }: { conflict: Order['capacity_conflict'] | CampusManagerOrder['capacity_conflict'] }) {
  if (!conflict?.conflicts?.length) return null
  return (
    <div role="alert" className="rounded-lg border border-amber-400 bg-amber-50 p-4 text-sm text-amber-900 dark:border-amber-600 dark:bg-amber-900/30 dark:text-amber-100">
      <p className="font-semibold">付款後發現時段已滿，需主管跟進</p>
      <ul className="mt-2 list-disc space-y-1 pl-5">
        {conflict.conflicts.map((slot, index) => (
          <li key={`${slot.date}-${slot.start_time}-${slot.end_time}-${index}`}>
            {slot.date} {slot.start_time}–{slot.end_time} · {slot.template_name}
            {'occupied' in slot && slot.occupied != null && <>（其他訂單佔 {slot.occupied} 筆預約，上限 {slot.capacity} 筆）</>}
          </li>
        ))}
      </ul>
    </div>
  )
}

function TestOrderBadge() {
  return <span className="inline-flex rounded-full bg-amber-100 px-2 py-1 text-xs font-semibold text-amber-900 dark:bg-amber-900 dark:text-amber-100">測試</span>
}
const CANCELLATION_REASON_LABEL: Record<string, string> = { schedule: '行程變更', health: '健康因素', weather: '天候因素', duplicate: '重複訂單', other: '其他' }
const formatTime = (time?: string | null) => (time || '').slice(0, 5)
const formatCreatedAt = (value: string) => {
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : new Intl.DateTimeFormat('zh-TW', {
    timeZone: 'Asia/Taipei', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false,
  }).format(date)
}
const PAGE_SIZE = 10

function getOrderResponseMessage(error: unknown): string | undefined {
  const data = (error as { response?: { data?: { msg?: unknown; detail?: unknown; message?: unknown } } } | undefined)?.response?.data
  return [data?.msg, data?.detail, data?.message].find((value): value is string => typeof value === 'string' && Boolean(value.trim()))
}

function getOrderLoadError(error: unknown): { title: string; message: string } {
  const err = error as any
  const status = err?.response?.status
  const apiMessage = getOrderResponseMessage(error) || err?.message

  if (status === 401) {
    return {
      title: '尚未登入後台',
      message: '目前瀏覽器沒有有效的登入狀態，請重新登入後台再查看訂單。',
    }
  }

  if (status === 403) {
    return {
      title: '沒有訂單權限或登入已失效',
      message: apiMessage || '此帳號目前無法讀取訂單資料，請確認員工權限有開啟「訂單管理」。',
    }
  }

  if (status === 404) {
    return {
      title: '訂單 API 路徑不存在',
      message: '請確認目前前端網址與後端 API 代理設定是否一致。',
    }
  }

  if (status) {
    return {
      title: `載入失敗（HTTP ${status}）`,
      message: apiMessage || '後端回傳錯誤，請查看伺服器紀錄。',
    }
  }

  return {
    title: '載入失敗',
    message: apiMessage || '無法連線到訂單 API，請確認後端服務是否正在執行。',
  }
}

function getVisiblePageItems(currentPage: number, totalPages: number): Array<number | 'ellipsis'> {
  if (totalPages <= 7) return Array.from({ length: totalPages }, (_, index) => index + 1)

  const pages = new Set<number>([1, totalPages, currentPage])
  if (currentPage > 1) pages.add(currentPage - 1)
  if (currentPage < totalPages) pages.add(currentPage + 1)
  if (currentPage <= 3) {
    pages.add(2)
    pages.add(3)
    pages.add(4)
  }
  if (currentPage >= totalPages - 2) {
    pages.add(totalPages - 1)
    pages.add(totalPages - 2)
    pages.add(totalPages - 3)
  }

  const sorted = [...pages]
    .filter((pageNumber) => pageNumber >= 1 && pageNumber <= totalPages)
    .sort((a, b) => a - b)

  const items: Array<number | 'ellipsis'> = []
  sorted.forEach((pageNumber, index) => {
    const previous = sorted[index - 1]
    if (previous && pageNumber - previous > 1) items.push('ellipsis')
    items.push(pageNumber)
  })
  return items
}

const ORDER_WORKFLOW_LABELS = { edit: '修改與排課', payments: '對帳與差額', refunds: '取消與退款' } as const

export default function OrdersPage({ mode }: { mode?: OrderWorkflow | 'export' } = {}) {
  const { data, isLoading } = useQuery({ queryKey: ['admin', 'me'], queryFn: fetchAdminMe })
  if (isLoading) return <div className="flex justify-center py-20"><Loader2 className="animate-spin text-purple-500" /></div>
  if (mode === 'export') return <section className="rounded-xl bg-white p-5 dark:bg-gray-800">
    <h1 className="text-2xl font-bold">匯出訂單</h1>
    <OrderExportForm search="" status="" paymentStatus="" />
  </section>
  return data?.user?.role === 'campus_manager' || data?.user?.role === 'campus_principal'
    ? <CampusManagerOrdersPage workflow={mode} isPrincipal={data?.user?.role === 'campus_principal'} />
    : <FullOrdersPage workflow={mode} />
}

function OrderCourseCategory({ name }: { name: string | null }) {
  return <div className="flex justify-between gap-3">
    <span className="shrink-0 text-gray-500 dark:text-gray-300">課程大類</span>
    <span className="min-w-0 break-words text-right text-gray-900 dark:text-white">{name || '未設定'}</span>
  </div>
}

function CampusManagerOrdersPage({ isPrincipal, workflow }: { isPrincipal: boolean; workflow?: OrderWorkflow }) {
  const [searchParams, setSearchParams] = useSearchParams()
  const dateFilters = readOrderListFilters(searchParams)
  const { date_basis, start, end, unassigned_coach } = dateFilters
  const incompleteDates = Boolean(start) !== Boolean(end)
  const [page, setPage] = useState(1)
  const [search, setSearch] = useState(() => searchParams.get('search') || '')
  const [includeTest, setIncludeTest] = useState(false)
  const [expandedId, setExpandedId] = useState<number | null>(null)
  useEffect(() => { setPage(1) }, [date_basis, start, end, unassigned_coach])
  const { data, isLoading, error } = useQuery({
    queryKey: ['admin', 'campus-orders', isPrincipal, page, search, workflow, includeTest, dateFilters],
    queryFn: () => fetchCampusManagerOrdersPaged({ workflow, page, page_size: PAGE_SIZE, search, include_test: includeTest, ...dateFilters }),
    enabled: !incompleteDates,
  })
  const loadError = incompleteDates ? '請同時填寫開始與結束日期' : error && getOrderLoadError(error).message
  const isFiltered = Boolean(search.trim() || start || end || unassigned_coach === '1')
  return <div className="space-y-5">
    <div>
      <h1 className="text-2xl font-bold text-gray-900 dark:text-white">{isPrincipal ? '校區訂單資訊' : '近期訂單資訊'}</h1>
      <p className="mt-1 text-sm text-gray-500 dark:text-gray-400">{isPrincipal ? '只顯示所屬校區的課程；付款與聯絡資料由總部管理。' : '只顯示所屬校區從今天起 10 天內的課程；付款與聯絡資料由總部管理。'}</p>
    </div>
    <div className="rounded-xl border border-gray-200 bg-white p-4 dark:border-gray-700 dark:bg-gray-800">
      <label className="sr-only" htmlFor="campus-order-search">搜尋訂單</label>
      <input id="campus-order-search" value={search} onChange={event => { setSearch(event.target.value); setPage(1) }}
        placeholder="搜尋訂單編號或學員暱稱" className="min-h-11 w-full rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 text-sm text-gray-900 dark:border-gray-600 dark:bg-gray-700 dark:text-white" />
      <label className="flex min-h-11 items-center gap-2 text-sm dark:text-gray-100">
        <input type="checkbox" checked={includeTest} onChange={event => { setIncludeTest(event.target.checked); setPage(1) }} />顯示測試訂單
      </label>
      <OrderDateFilters filters={dateFilters} onChange={updates => {
        setPage(1)
        setSearchParams(updateOrderListFilters(searchParams, updates), { replace: true })
      }} />
    </div>
    {isLoading && <div className="flex justify-center py-16"><Loader2 className="animate-spin text-purple-500" /></div>}
    {loadError && <div role="alert" className="rounded-xl border border-red-200 bg-red-50 p-5 text-sm text-red-700">{loadError}</div>}
    {!isLoading && !loadError && data?.list.length === 0 && <div role="status" className="rounded-xl border border-gray-200 bg-white p-8 text-center text-gray-500 dark:border-gray-700 dark:bg-gray-800">
      <p>{isFiltered ? '目前可查看範圍內，沒有符合搜尋條件的訂單' : isPrincipal ? '目前沒有校區課程訂單' : '目前沒有 10 天內的課程訂單'}</p>
      {search.trim() && <button type="button" onClick={() => { setSearch(''); setPage(1) }} className="mt-3 min-h-11 rounded-lg border border-purple-300 px-4 py-2 text-sm font-semibold text-purple-700 dark:border-purple-600 dark:text-purple-300">清除搜尋</button>}
    </div>}
    {!isLoading && !loadError && data?.list.map(order => <section key={order.id} className="rounded-xl border border-gray-200 bg-white p-5 dark:border-gray-700 dark:bg-gray-800">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <div className="flex flex-wrap items-center gap-2 font-mono text-sm font-semibold text-purple-600 dark:text-purple-400">{order.sn}{order.is_test && <TestOrderBadge />}</div>
          {order.capacity_conflict && <span className="text-xs font-medium text-amber-700 dark:text-amber-300">需主管跟進</span>}
          <div className="mt-1 font-medium text-gray-900 dark:text-white">{order.student_alias || '未填暱稱'} · {order.number_of_people} 人</div>
          <div className="text-xs text-gray-500 dark:text-gray-400">{order.campus_name} · {order.course_dates.join('、')}</div>
        </div>
        <button type="button" aria-expanded={expandedId === order.id} onClick={() => setExpandedId(expandedId === order.id ? null : order.id)}
          className="min-h-11 rounded-lg border border-purple-300 px-3 py-1.5 text-sm font-medium text-purple-700 hover:bg-purple-50 dark:border-purple-600 dark:text-purple-300 dark:hover:bg-purple-900/20">
          {expandedId === order.id ? '收起課程' : '查看課程'}
        </button>
      </div>
      {expandedId === order.id && <div className="mt-4 space-y-2 border-t border-gray-100 pt-4 dark:border-gray-700">
        <CapacityConflictBanner conflict={order.capacity_conflict} />
        {order.sessions.map((session, index) => <div key={`${session.date}-${index}`} className="rounded-lg bg-gray-50 p-3 text-sm text-gray-700 dark:bg-gray-700 dark:text-gray-200">
          <div className="font-medium">{session.date}　{session.start_time.slice(0, 5)}–{session.end_time.slice(0, 5)} · {session.course_type || '課程'}</div>
          <OrderCourseCategory name={session.course_category_name} />
          <div className="mt-1 text-xs text-gray-500 dark:text-gray-300">{session.number_of_people} 人 · 程度：{formatAbilityLevel(session.ability_level)} · 年齡：{session.age_ranges.filter(Boolean).join('、') || '未填'}</div>
        </div>)}
      </div>}
    </section>)}
    {!!data && data.total_pages > 1 && <div className="flex items-center justify-end gap-3 text-sm text-gray-600 dark:text-gray-300">
      <button type="button" disabled={page <= 1} onClick={() => setPage(page - 1)} className="min-h-11 rounded-lg border px-3 py-1.5 disabled:opacity-40">上一頁</button>
      <span>{page} / {data.total_pages}</span>
      <button type="button" disabled={page >= data.total_pages} onClick={() => setPage(page + 1)} className="min-h-11 rounded-lg border px-3 py-1.5 disabled:opacity-40">下一頁</button>
    </div>}
  </div>
}

/** 改回自動排課（批次與抽屜單筆共用）：使用者按一次送一次，不自動重試。 */
function selectionLabel(selection: BulkRescheduleSelection, preview: BulkReschedulePreview | null) {
  if (selection.kind === 'ids') return `${selection.ids.length} 張訂單`
  return preview ? `依目前篩選全選，共 ${preview.total_matching} 張` : '依目前篩選全選'
}

/** 預覽 → 員工確認 → 執行這一批 → 結果。每一步都是使用者按的；沒有自動重試、輪詢或自動接下一批。 */
function useBulkReschedule(onDone?: () => void) {
  const qc = useQueryClient()
  const [selection, setSelection] = useState<BulkRescheduleSelection | null>(null)
  const [release, setRelease] = useState(false)
  const [preview, setPreview] = useState<BulkReschedulePreview | null>(null)
  const [result, setResult] = useState<BulkRescheduleResponse | null>(null)
  const previewMutation = useMutation({
    mutationFn: (args: { selection: BulkRescheduleSelection; release: boolean }) => previewBulkReschedule(args.selection, args.release),
    retry: false,
    onSuccess: data => setPreview(data),
  })
  const mutation = useMutation({
    mutationFn: (args: { selection: BulkRescheduleSelection; release: boolean; expected?: number[]; isRetry?: boolean }) =>
      bulkRescheduleOrders(args.selection, args.release, args.expected),
    retry: false,
    onSuccess: async (data, args) => {
      // 重試只回重試那幾張的結果；保留原批次的游標與筆數，「預覽下一批」才不會消失。
      setResult(prev => args.isRetry ? mergeRetryResult(prev, data) : data)
      onDone?.()
      await Promise.all([
        qc.invalidateQueries({ queryKey: ['admin', 'orders'] }),
        qc.invalidateQueries({ queryKey: ['admin', 'bookings'] }),
      ])
    },
  })
  const startPreview = (next: BulkRescheduleSelection, nextRelease: boolean) => {
    mutation.reset(); previewMutation.reset(); setResult(null); setPreview(null)
    setSelection(next); setRelease(nextRelease)
    previewMutation.mutate({ selection: next, release: nextRelease })
  }
  const previewError = previewMutation.isError ? (getOrderResponseMessage(previewMutation.error) || '預覽沒有完成，請確認網路後再按「重新預覽」。') : null
  const error = mutation.isError ? (getOrderResponseMessage(mutation.error) || '改回自動排課沒有完成，請確認網路後再試一次。') : null
  return {
    open: (next: BulkRescheduleSelection) => startPreview(next, false),
    dialog: selection && <BulkRescheduleDialog
      selectionLabel={selectionLabel(selection, preview)} preview={preview} previewBusy={previewMutation.isPending}
      previewError={previewError} releaseImportManual={release} busy={mutation.isPending} error={error} result={result}
      onReleaseChange={value => startPreview(selection, value)}
      onRefreshPreview={() => startPreview(selection, release)}
      onConfirm={() => { if (preview) mutation.mutate({ selection, release, expected: selection.kind === 'filters' ? preview.order_ids : undefined }) }}
      onRetry={ids => { mutation.reset(); mutation.mutate({ selection: retrySelection(selection, ids), release, isRetry: true }) }}
      onNextBatch={() => {
        const next = result?.next_after ?? preview?.next_after
        if (selection.kind === 'filters' && next) startPreview({ ...selection, after: next }, release)
      }}
      onClose={() => { if (!mutation.isPending && !previewMutation.isPending) { setSelection(null); setPreview(null); setResult(null); mutation.reset(); previewMutation.reset() } }}
    />,
  }
}

function FullOrdersPage({ workflow }: { workflow?: OrderWorkflow }) {
  const { data: adminMe } = useQuery({ queryKey: ['admin', 'me'], queryFn: fetchAdminMe })
  const [searchParams, setSearchParams] = useSearchParams()
  const dateFilters = readOrderListFilters(searchParams)
  const { date_basis, start, end, unassigned_coach } = dateFilters
  const incompleteDates = Boolean(start) !== Boolean(end)
  const querySearch = searchParams.get('search') || ''
  const discountCode = searchParams.get('discount_code') || ''
  const [discountCodeInput, setDiscountCodeInput] = useState(discountCode)
  const showBalanceFilters = workflow === 'payments' && adminMe?.user?.order_refund_charge_enabled === true
  const balanceFilter = showBalanceFilters ? searchParams.get('balance_status') || '' : ''
  const [searchInput, setSearchInput] = useState(querySearch)
  const [statusFilter, setStatusFilter] = useState('')
  const paymentFilter = searchParams.get('payment_status') || ''
  const [includeTest, setIncludeTest] = useState(() => searchParams.get('include_test') === '1')
  const [manualOnly, setManualOnly] = useState(false)
  const [selectedIds, setSelectedIds] = useState<number[]>([])
  const [selectionLimited, setSelectionLimited] = useState(false)
  const canBulkReschedule = !workflow && hasAdminPermission(adminMe?.user, 'order_edit')
  const bulkReschedule = useBulkReschedule(() => setSelectedIds([]))
  const [page, setPage] = useState(1)
  const [selectedOrderId, setViewingId] = useState<number | null>(null)
  const orderIdParam = Number(searchParams.get('order_id'))
  const directOrderId = Number.isSafeInteger(orderIdParam) && orderIdParam > 0 ? orderIdParam : null
  const viewingId = directOrderId ?? selectedOrderId

  function closeOrderDetail() {
    setViewingId(null)
    if (directOrderId) {
      const next = new URLSearchParams(searchParams)
      next.delete('order_id')
      setSearchParams(next, { replace: true })
    }
  }

  // 搜尋 debounce 300ms,避免每打一個字就打一次 API
  const [search, setSearch] = useState(querySearch)
  useEffect(() => { setSearchInput(querySearch) }, [querySearch])
  useEffect(() => { setDiscountCodeInput(discountCode) }, [discountCode])
  useEffect(() => {
    const t = setTimeout(() => setSearch(searchInput.trim()), 300)
    return () => clearTimeout(t)
  }, [searchInput])

  // 搜尋 / 過濾條件變動 → 強制回到第一頁(避免在第 5 頁但條件過濾後只剩 2 頁的空畫面)
  useEffect(() => { setPage(1) }, [search, discountCode, statusFilter, paymentFilter, balanceFilter, includeTest, manualOnly, date_basis, start, end, unassigned_coach])

  const { data: pageData, isLoading, error, isFetching, isPlaceholderData } = useQuery({
    queryKey: ['admin', 'orders', { page, page_size: PAGE_SIZE, search, discountCode, status: statusFilter, payment_status: paymentFilter, balanceFilter, workflow, includeTest, manualOnly, ...dateFilters }],
    queryFn: () => fetchOrdersPaged({
      page,
      page_size: PAGE_SIZE,
      search: search || undefined,
      discount_code: discountCode || undefined,
      status: statusFilter || undefined,
      payment_status: paymentFilter || undefined,
      balance_status: balanceFilter || undefined,
      include_test: includeTest,
      manual_non_designated: manualOnly || undefined,
      workflow,
      ...dateFilters,
    }),
    enabled: !incompleteDates,
    placeholderData: keepPreviousData,  // 翻頁時保留舊資料避免畫面閃白
    retry: false,
    refetchOnWindowFocus: false,
  })

  const orders = pageData?.items || []
  const total = pageData?.total || 0
  const totalPages = pageData?.total_pages || 0
  const currentPage = pageData?.page || page
  const currentPageSize = pageData?.page_size || PAGE_SIZE
  const pageItems = getVisiblePageItems(currentPage, totalPages)
  const firstItemNumber = total ? ((currentPage - 1) * currentPageSize) + 1 : 0
  const lastItemNumber = total ? Math.min(currentPage * currentPageSize, total) : 0
  const emptyMessage = search || discountCode || statusFilter || paymentFilter || balanceFilter || manualOnly || start || end || unassigned_coach === '1'
    ? '沒有符合條件的訂單' : '尚未有訂單'
  const orderLoadError = incompleteDates
    ? { title: '日期區間未填完整', message: '請同時填寫開始與結束日期。' }
    : error ? getOrderLoadError(error) : null

  useEffect(() => {
    // 換頁期間的暫留資料屬於上一頁，只採用實際回應校正頁碼。
    if (!isPlaceholderData && pageData?.page && pageData.page !== page) setPage(pageData.page)
  }, [isPlaceholderData, page, pageData?.page])

  const { data: viewing, isFetching: isViewingLoading, error: viewingError, refetch: refetchViewing } = useQuery({
    queryKey: ['admin', 'orders', 'detail', viewingId, workflow, Boolean(directOrderId)],
    queryFn: () => fetchOrder(viewingId as number, workflow, Boolean(directOrderId)),
    enabled: viewingId !== null,
    retry: false,
    staleTime: 0,
    gcTime: 0,
  })

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-gray-900 dark:text-white">{workflow ? ORDER_WORKFLOW_LABELS[workflow] : '訂單管理'}</h1>
        <p className="text-gray-500 dark:text-gray-400 mt-1">
          {(localStorage.getItem(campusScopeKey(currentClientCode())) || 'all') === 'all'
            ? '查看與管理全部校區的預約訂單'
            : '僅顯示目前選取校區的預約訂單'}
        </p>
      </div>

      <div className="bg-white dark:bg-gray-800 rounded-xl border border-gray-200 dark:border-gray-700 p-4">
        <div className="flex flex-col sm:flex-row gap-3">
          <div className="relative flex-1">
            <Search size={16} className="absolute left-3 top-1/2 -translate-y-1/2 text-gray-400" />
            <input type="text" aria-label="搜尋訂單" value={searchInput} onChange={(e) => setSearchInput(e.target.value)} placeholder="單號、原匯入單號、聯絡人／訂課人／學員、Email、電話、匯款後五碼"
              className="w-full pl-9 pr-4 py-2 bg-gray-50 dark:bg-gray-700 border border-gray-200 dark:border-gray-600 rounded-lg text-sm dark:text-white focus:outline-none focus:ring-2 focus:ring-[#8b5cf6]/30" />
          </div>
          <select value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)}
            className="px-3 py-2 bg-gray-50 dark:bg-gray-700 border border-gray-200 dark:border-gray-600 rounded-lg text-sm dark:text-white focus:outline-none focus:ring-2 focus:ring-[#8b5cf6]/30">
            <option value="">全部訂單狀態</option>
            {Object.entries(STATUS_LABEL).map(([k, v]) => <option key={k} value={k}>{v.label}</option>)}
          </select>
          <select aria-label="付款狀態" value={paymentFilter} onChange={event => {
            const next = new URLSearchParams(searchParams)
            if (event.target.value) next.set('payment_status', event.target.value)
            else next.delete('payment_status')
            setPage(1)
            setSearchParams(next)
          }}
            className="min-h-11 px-3 py-2 bg-gray-50 dark:bg-gray-700 border border-gray-200 dark:border-gray-600 rounded-lg text-sm dark:text-white focus:outline-none focus:ring-2 focus:ring-[#8b5cf6]/30">
            <option value="">全部付款狀態</option>
            {Object.entries(PAYMENT_LABEL).map(([k, v]) => <option key={k} value={k}>{v.label}</option>)}
            <option value="topup_due">待補差額</option>
          </select>
          {showBalanceFilters && <select aria-label="差額進度" value={balanceFilter} onChange={event => {
            const next = new URLSearchParams(searchParams)
            if (event.target.value) next.set('balance_status', event.target.value)
            else next.delete('balance_status')
            setSearchParams(next)
          }} className="rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 text-sm dark:border-gray-600 dark:bg-gray-700 dark:text-white">
            <option value="">全部差額進度</option>
            <option value="topup">待處理補款</option>
            <option value="refund">待處理退款</option>
            <option value="request_refund">退款待審核</option>
            <option value="approve_refund">待記錄外部退款</option>
            <option value="reject_refund">退款已駁回</option>
            <option value="record_refund">已記錄外部退款</option>
          </select>}
          <label className="flex min-h-11 items-center gap-2 text-sm dark:text-gray-100">
            <input type="checkbox" checked={includeTest} onChange={event => setIncludeTest(event.target.checked)} />顯示測試訂單
          </label>
          {!workflow && <label className="flex min-h-11 items-center gap-2 text-sm dark:text-gray-100">
            <input type="checkbox" checked={manualOnly} onChange={event => setManualOnly(event.target.checked)} />人工排定（非客人指定）
          </label>}
        </div>
        <form className="mt-3 flex max-w-sm items-center gap-2" onSubmit={event => {
          event.preventDefault()
          const next = new URLSearchParams(searchParams)
          const value = discountCodeInput.trim()
          if (value) next.set('discount_code', value)
          else next.delete('discount_code')
          setPage(1)
          setSelectedIds([])
          setSelectionLimited(false)
          setSearchParams(next, { replace: true })
        }}>
          <input type="search" aria-label="折扣碼" placeholder="折扣碼" maxLength={50} value={discountCodeInput}
            onChange={event => setDiscountCodeInput(event.target.value)}
            className="min-h-11 min-w-0 flex-1 rounded-lg border border-gray-200 bg-gray-50 px-3 text-sm dark:border-gray-600 dark:bg-gray-700 dark:text-white" />
          <button type="submit" className="min-h-11 shrink-0 rounded-lg border border-gray-300 px-3 text-sm dark:border-gray-600 dark:text-gray-100">篩選折扣碼</button>
        </form>
        {canBulkReschedule && <div className="mt-3 flex flex-wrap items-center gap-2 text-sm dark:text-gray-100">
          <span>已勾選 {selectedIds.length} / {BULK_RESCHEDULE_LIMIT} 張</span>
          {selectionLimited && <span role="status" className="text-amber-700 dark:text-amber-300">一次最多勾選 {BULK_RESCHEDULE_LIMIT} 張訂單</span>}
          <button type="button" disabled={selectedIds.length === 0} onClick={() => bulkReschedule.open({ kind: 'ids', ids: selectedIds })}
            className="min-h-11 rounded-lg px-3 font-medium text-white disabled:opacity-50" style={{ backgroundColor: PRIMARY }}>改回自動排課</button>
          <button type="button" disabled={total === 0 || incompleteDates || isFetching}
            onClick={() => bulkReschedule.open({ kind: 'filters', after: null, filters: filtersFromList({
              search, discountCode, status: statusFilter, paymentStatus: paymentFilter, includeTest, manualOnly,
              dateBasis: date_basis, start, end, unassignedCoach: unassigned_coach,
            }) })}
            className="min-h-11 rounded-lg border border-purple-600 px-3 font-medium text-purple-700 disabled:opacity-50 dark:text-purple-300">
            依目前篩選全選並預覽（列表共 {total} 張）</button>
          {selectedIds.length > 0 && <button type="button" onClick={() => { setSelectedIds([]); setSelectionLimited(false) }}
            className="min-h-11 rounded-lg border border-gray-300 px-3 dark:border-gray-600">清除勾選</button>}
        </div>}
        <OrderDateFilters filters={dateFilters} onChange={updates => {
          setPage(1)
          setSearchParams(updateOrderListFilters(searchParams, updates), { replace: true })
        }} />
        {!workflow && hasAdminPermission(adminMe?.user, 'order_export') && <OrderExportForm search={search} status={statusFilter} paymentStatus={paymentFilter} />}
      </div>

      <div className="bg-white dark:bg-gray-800 rounded-xl border border-gray-200 dark:border-gray-700 overflow-hidden">
        {isLoading ? (
          <div className="flex items-center justify-center py-20"><Loader2 size={32} className="animate-spin" style={{ color: PRIMARY }} /></div>
        ) : orderLoadError ? (
          <div className="p-8 text-center">
            <AlertCircle size={32} className="mx-auto mb-3 text-red-500" />
            <p className="text-sm font-semibold text-red-600">{orderLoadError.title}</p>
            <p className="mx-auto mt-2 max-w-md text-sm text-gray-500 dark:text-gray-400">{orderLoadError.message}</p>
            <button
              type="button"
              onClick={() => window.location.reload()}
              className="mt-4 rounded-lg px-4 py-2 text-sm font-medium text-white hover:opacity-90"
              style={{ backgroundColor: PRIMARY }}
            >
              重新載入
            </button>
          </div>
        ) : (
          <>
          <div className="space-y-3 p-3 md:hidden">
            {orders.map((order) => {
              const statusPill = getOrderStatusPill(order.reservations)
              return <div key={order.id} className="rounded-lg border border-gray-200 p-4 dark:border-gray-700">
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    {canBulkReschedule && <label className="mb-1 flex min-h-9 items-center gap-2 text-xs text-gray-600 dark:text-gray-300">
                      <input type="checkbox" checked={selectedIds.includes(order.id)} onChange={event => {
                        const { next, limited } = toggleOrderSelection(selectedIds, order.id, event.target.checked)
                        setSelectedIds(next); setSelectionLimited(limited)
                      }} />勾選此訂單
                    </label>}
                    <div className="text-xs text-gray-500 dark:text-gray-400">訂單編號</div>
                    <div className="break-all font-mono text-sm" style={{ color: PRIMARY }}>{order.sn}</div>
                    {order.is_test && <TestOrderBadge />}
                    {order.capacity_conflict && <span className="text-xs font-medium text-amber-700 dark:text-amber-300">需主管跟進</span>}
                  </div>
                  <span className={`shrink-0 rounded-full px-2 py-1 text-xs font-medium ${statusPill.cls}`}>{statusPill.label}</span>
                </div>
                <div className="mt-3 grid grid-cols-2 gap-3 text-sm">
                  <div className="min-w-0"><div className="text-xs text-gray-500 dark:text-gray-400">學員</div><div className="truncate font-medium text-gray-900 dark:text-white">{orderListStudentName(order)}</div></div>
                    <div><div className="text-xs text-gray-500 dark:text-gray-400">金額</div><div className="font-medium text-gray-900 dark:text-white">{settlementAmount(order.settlement,order.total_fee || 0)}</div>{order.settlement&&order.settlement.currency!=='TWD'&&<div className="text-xs text-gray-500 dark:text-gray-400">台幣計價基準 NT$ {(order.total_fee || 0).toLocaleString()}</div>}</div>
                  {workflow === 'payments' && <div><div className="text-xs text-gray-500 dark:text-gray-400">入帳日期</div>{order.bank_posted_date}</div>}
                </div>
                <div className="mt-3 flex items-center justify-between gap-2 border-t border-gray-200 pt-3 dark:border-gray-700">
                  <OrderListPaymentPills order={order} />
                  {order.cancellation?.status === 'requested' && <span className="rounded-full bg-amber-100 px-2 py-1 text-xs text-amber-900">申請取消・待審核</span>}
                  {order.amendment_balance && <span className="rounded-full bg-amber-100 px-2 py-1 text-xs text-amber-900 dark:bg-amber-950 dark:text-amber-200">{amendmentBalanceLabel(order.amendment_balance)} {formatPaymentValue(Math.abs(order.amendment_balance.settlement?.amount??order.amendment_balance.amount),order.amendment_balance.settlement?.currency)}</span>}
                  <button type="button" aria-label={`查看訂單 ${order.sn}`} onClick={() => setViewingId(order.id)} className="min-h-11 rounded-lg px-4 text-sm font-medium text-white" style={{ backgroundColor: PRIMARY }}>查看訂單</button>
                </div>
              </div>
            })}
            {orders.length === 0 && <div className="py-12 text-center text-sm text-gray-500 dark:text-gray-400">{emptyMessage}</div>}
          </div>
          <div className="hidden overflow-x-auto md:block">
            <table className="w-full text-sm">
              <thead className="bg-gray-50 dark:bg-gray-700">
                <tr>
                  {canBulkReschedule && <th className="w-10 px-3 py-3 text-left">
                    <input type="checkbox" aria-label="勾選本頁訂單"
                      checked={orders.length > 0 && orders.every(order => selectedIds.includes(order.id))}
                      onChange={event => {
                        if (event.target.checked) {
                          const { next, limited } = selectOrderPage(selectedIds, orders.map(order => order.id))
                          setSelectedIds(next); setSelectionLimited(limited)
                        } else {
                          setSelectedIds(selectedIds.filter(id => !orders.some(order => order.id === id))); setSelectionLimited(false)
                        }
                      }} />
                  </th>}
                  <th className="px-5 py-3 text-left font-medium text-gray-600 dark:text-gray-300">訂單編號</th>
                  <th className="px-5 py-3 text-left font-medium text-gray-600 dark:text-gray-300 hidden md:table-cell">下單時間</th>
                  <th className="px-5 py-3 text-left font-medium text-gray-600 dark:text-gray-300">學員</th>
                  <th className="px-5 py-3 text-left font-medium text-gray-600 dark:text-gray-300 hidden lg:table-cell">課程</th>
                  <th className="px-5 py-3 text-left font-medium text-gray-600 dark:text-gray-300">金額</th>
                  <th className="px-5 py-3 text-left font-medium text-gray-600 dark:text-gray-300">訂單狀態</th>
                  <th className="px-5 py-3 text-left font-medium text-gray-600 dark:text-gray-300 hidden md:table-cell">付款</th>
                  <th className="px-5 py-3 text-right font-medium text-gray-600 dark:text-gray-300">操作</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-gray-100 dark:divide-gray-700">
                {orders.map((order) => {
                  const firstR = order.reservations[0]
                  const statusPill = getOrderStatusPill(order.reservations)
                  return (
                    <tr key={order.id} className="hover:bg-gray-50 dark:hover:bg-gray-700 transition-colors">
                      {canBulkReschedule && <td className="px-3 py-3">
                        <input type="checkbox" aria-label={`勾選訂單 ${order.sn}`} checked={selectedIds.includes(order.id)} onChange={event => {
                          const { next, limited } = toggleOrderSelection(selectedIds, order.id, event.target.checked)
                          setSelectedIds(next); setSelectionLimited(limited)
                        }} />
                      </td>}
                      <td className="px-5 py-3 font-mono whitespace-nowrap" style={{ color: PRIMARY }}>
                        {order.sn}
                        {order.is_test && <div className="mt-1"><TestOrderBadge /></div>}
                        {order.capacity_conflict && <div className="mt-1 text-xs font-medium text-amber-700 dark:text-amber-300">需主管跟進</div>}
                        {order.cancellation?.status === 'requested' && <div className="mt-1 text-xs font-medium text-amber-700 dark:text-amber-300">申請取消・待審核</div>}
                      </td>
                      <td className="px-5 py-3 text-gray-600 dark:text-gray-300 hidden md:table-cell whitespace-nowrap">
                        {(order.original_ordered_at || order.created_at) ? (
                          <>
                            <div>{(order.original_ordered_at || order.created_at).slice(0, 10)}</div>
                            <div className="text-xs text-gray-500">{(order.original_ordered_at || order.created_at).slice(11, 16)}{order.original_ordered_at && ' · 原始訂購'}</div>
                          </>
                        ) : '—'}
                      </td>
                      <td className="px-5 py-3 text-gray-900 dark:text-white whitespace-nowrap">
                        <div className="font-medium">{orderListStudentName(order)}</div>
                        {firstR && <div className="text-xs text-gray-500">{firstR.number_of_people} 人</div>}
                      </td>
                      <td className="px-5 py-3 text-gray-600 dark:text-gray-300 hidden lg:table-cell whitespace-nowrap">
                        {firstR ? (
                          <>
                            <div>{firstR.resort}</div>
                            <div className="text-xs text-gray-500">{firstR.course_type}</div>
                            {firstR.bookings[0] && <div className="text-xs text-gray-500">{firstR.bookings[0].date} {firstR.bookings[0].start_time.slice(0, 5)}–{firstR.bookings[0].end_time.slice(0, 5)}</div>}
                          </>
                        ) : '—'}
                      </td>
                      <td className="px-5 py-3 font-medium text-gray-900 dark:text-white whitespace-nowrap">{settlementAmount(order.settlement,order.total_fee || 0)}{order.settlement&&order.settlement.currency!=='TWD'&&<div className="text-xs font-normal text-gray-500 dark:text-gray-400">台幣計價基準 NT$ {(order.total_fee || 0).toLocaleString()}</div>}</td>
                      <td className="px-5 py-3 whitespace-nowrap">
                        <span className={`inline-flex items-center px-2.5 py-1 text-xs font-medium rounded-full ${statusPill.cls}`}>{statusPill.label}</span>
                      </td>
                      <td className="px-5 py-3 hidden md:table-cell whitespace-nowrap">
                        <OrderListPaymentPills order={order} />
                        {workflow === 'payments' && order.bank_posted_date && <div className="mt-1 text-xs text-gray-600 dark:text-gray-300">入帳日期 {order.bank_posted_date}</div>}
                        {order.amendment_balance && <div className="mt-1 text-xs text-amber-800 dark:text-amber-200">{amendmentBalanceLabel(order.amendment_balance)} {formatPaymentValue(Math.abs(order.amendment_balance.settlement?.amount??order.amendment_balance.amount),order.amendment_balance.settlement?.currency)}</div>}
                      </td>
                      <td className="px-5 py-2 text-right">
                        <button type="button" aria-label={`查看訂單 ${order.sn}`} onClick={() => setViewingId(order.id)} className="inline-flex min-h-11 min-w-11 items-center justify-center rounded-lg text-gray-500 hover:bg-gray-100 dark:hover:bg-gray-700"><Eye size={16} /></button>
                      </td>
                    </tr>
                  )
                })}
                {orders.length === 0 && (
                  <tr><td colSpan={canBulkReschedule ? 9 : 8} className="px-5 py-16 text-center text-sm text-gray-500 dark:text-gray-400">{emptyMessage}</td></tr>
                )}
              </tbody>
            </table>
          </div>
          </>
        )}
        <div className="flex items-center justify-between px-5 py-4 border-t border-gray-200 dark:border-gray-700">
          <div className="text-sm text-gray-600 dark:text-gray-400">
            {total > 0 ? (
              <>
                顯示 <span className="font-medium">{firstItemNumber}</span> - <span className="font-medium">{lastItemNumber}</span> 筆，
                共 <span className="font-medium">{total}</span> 筆訂單
                {totalPages > 1 && (
                  <span className="ml-2 text-gray-400">
                    · 第 {currentPage} / {totalPages} 頁
                  </span>
                )}
              </>
            ) : (
              <>共 <span className="font-medium">0</span> 筆訂單</>
            )}
            {isFetching && <Loader2 size={12} className="inline-block ml-2 animate-spin text-gray-400" />}
          </div>
          {totalPages > 1 && (
            <div className="flex flex-wrap items-center justify-end gap-1">
              <button
                onClick={() => setPage((p) => Math.max(p - 1, 1))}
                disabled={currentPage <= 1}
                className="p-1.5 text-gray-500 hover:bg-gray-100 dark:hover:bg-gray-700 rounded-lg disabled:opacity-40 disabled:cursor-not-allowed"
                title="上一頁"
              >
                <ChevronLeft size={16} />
              </button>
              {pageItems.map((item, index) => (
                item === 'ellipsis' ? (
                  <span key={`ellipsis-${index}`} className="px-2 text-sm text-gray-400">...</span>
                ) : (
                  <button
                    key={item}
                    onClick={() => setPage(item)}
                    disabled={item === currentPage}
                    className={`min-w-8 rounded-lg px-2.5 py-1.5 text-sm font-medium transition-colors ${
                      item === currentPage
                        ? 'text-white disabled:opacity-100'
                        : 'text-gray-600 hover:bg-gray-100 dark:text-gray-300 dark:hover:bg-gray-700'
                    }`}
                    style={item === currentPage ? { backgroundColor: PRIMARY } : undefined}
                  >
                    {item}
                  </button>
                )
              ))}
              <button
                onClick={() => setPage((p) => Math.min(p + 1, totalPages))}
                disabled={currentPage >= totalPages}
                className="p-1.5 text-gray-500 hover:bg-gray-100 dark:hover:bg-gray-700 rounded-lg disabled:opacity-40 disabled:cursor-not-allowed"
                title="下一頁"
              >
                <ChevronRight size={16} />
              </button>
            </div>
          )}
        </div>
      </div>

      {bulkReschedule.dialog}
      {viewingId !== null && (isViewingLoading || viewingError) && (
        <OrderDetailStatusDrawer
          title={viewingError ? '明細載入失敗' : '載入訂單明細中'}
          error={viewingError}
          isRetrying={isViewingLoading}
          onRetry={() => refetchViewing()}
          onClose={closeOrderDetail}
        />
      )}
      {viewingId !== null && viewing && (viewingError as { response?: { status?: number } } | null)?.response?.status !== 404 && <div className={isViewingLoading || viewingError ? 'invisible' : undefined} aria-hidden={Boolean(isViewingLoading || viewingError)}><OrderDetailDrawer order={viewing} workflow={workflow} allCampuses={Boolean(directOrderId)} onClose={closeOrderDetail} /></div>}
    </div>
  )
}

function getOrderDetailErrorMessage(error: unknown): string {
  const code = (error as any)?.response?.status
  if (code === 401) return '登入狀態已失效，請關閉後重新登入，再查看訂單。'
  if (code === 403) return '目前沒有權限查看這筆訂單，請確認登入帳號與管理校區，或請總部協助。'
  if (code === 404) return '目前無法取得這筆訂單，可能已移除或不在可查看範圍。可重試，或關閉後重新整理清單。'
  if (code) return '訂單明細暫時無法載入，請稍後重試；這不表示訂單已被刪除。'
  return '連線未完成，請確認網路連線後重試。'
}

export function OrderDetailStatusDrawer({ title, message = '請稍候...', onClose, error, onRetry, isRetrying = false }: {
  title: string; message?: string; onClose: () => void; error?: unknown; onRetry?: () => void; isRetrying?: boolean
}) {
  const panel = useRef<HTMLDivElement>(null)
  const failed = Boolean(error)
  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null
    const overflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    panel.current?.focus()
    return () => {
      document.body.style.overflow = overflow
      if (previous && previous !== document.body && previous.isConnected && getComputedStyle(previous).visibility !== 'hidden') previous.focus()
      else Array.from(document.querySelectorAll<HTMLElement>('[role="dialog"][aria-modal="true"]')).reverse()
        .find(element => element.getClientRects().length > 0 && getComputedStyle(element).visibility !== 'hidden')?.focus()
    }
  }, [])
  useEffect(() => { panel.current?.focus() }, [failed])
  return (
    <>
      <div className="fixed inset-0 z-[70] bg-black/50 animate-fadeIn" onClick={onClose} />
      <div ref={panel} role="dialog" aria-modal="true" aria-labelledby="order-detail-status-title" aria-busy={isRetrying} tabIndex={-1}
        className="fixed inset-y-0 right-0 z-[71] flex w-full max-w-2xl flex-col bg-white shadow-2xl outline-none animate-slideIn dark:bg-gray-800"
        onKeyDown={event => {
          if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); onClose(); return }
          if (event.key !== 'Tab') return
          const buttons = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>('button:not(:disabled)'))
          const first = buttons[0], last = buttons[buttons.length - 1]
          if (event.shiftKey && (document.activeElement === first || document.activeElement === panel.current)) { event.preventDefault(); last?.focus() }
          else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus() }
        }}>
        <div className="flex items-center justify-between gap-3 px-6 py-3 text-white" style={{ background: `linear-gradient(135deg, ${PRIMARY} 0%, #7c3aed 100%)` }}>
          <h2 id="order-detail-status-title" className="text-lg font-semibold">{title}</h2>
          <button type="button" aria-label="關閉訂單載入視窗" onClick={onClose} className="inline-flex min-h-11 min-w-11 items-center justify-center rounded-lg hover:bg-white/15 focus-visible:outline focus-visible:outline-2 focus-visible:outline-white"><X size={20} /></button>
        </div>
        <div className="flex min-h-0 flex-1 items-center justify-center overflow-y-auto p-6 text-center">
          <div role={failed ? 'alert' : 'status'}>
            {failed && !isRetrying ? <AlertCircle aria-hidden="true" size={32} className="mx-auto mb-3 text-red-600 dark:text-red-400" /> : <Loader2 aria-hidden="true" size={32} className="mx-auto mb-3 animate-spin" style={{ color: PRIMARY }} />}
            <p className="break-words text-sm leading-7 text-gray-600 dark:text-gray-300">{failed ? getOrderDetailErrorMessage(error) : message}</p>
          </div>
        </div>
        <div className="flex flex-wrap justify-end gap-3 border-t border-gray-200 p-4 dark:border-gray-700">
          <button type="button" onClick={onClose} className="min-h-11 rounded-lg border border-gray-300 px-4 text-sm text-gray-700 dark:border-gray-600 dark:text-gray-200">關閉</button>
          {failed && onRetry && <button type="button" disabled={isRetrying} aria-busy={isRetrying} onClick={onRetry} className="min-h-11 rounded-lg bg-violet-600 px-4 text-sm font-semibold text-white disabled:cursor-wait disabled:opacity-60">{isRetrying ? '正在重新載入…' : '重新載入明細'}</button>}
        </div>
      </div>
    </>
  )
}

function OrderTestOverrideDialog({ reasons, initialReason, busy, onClose, onConfirm }: {
  reasons: OrderTestStatusBlockReason[]
  initialReason: string
  busy: boolean
  onClose: () => void
  onConfirm: (reason: string, acknowledgedReasons: string[]) => void
}) {
  const [reason, setReason] = useState(initialReason)
  const dialog = useAdminDialog(true, busy, onClose)
  const hasPostedRecords = reasons.some(({ code }) => ['loyalty', 'coach_payroll', 'staff_incentive'].includes(code))

  return (
    <div className="fixed inset-0 z-[60] flex items-center justify-center bg-black/50 p-4">
      <form ref={node => { dialog.current = node }} role="dialog" aria-modal="true" aria-labelledby="test-override-title"
        aria-describedby="test-override-warning" aria-busy={busy} tabIndex={-1}
        className="flex max-h-[90dvh] w-full max-w-lg flex-col rounded-xl bg-white text-gray-900 shadow-xl outline-none dark:bg-gray-800 dark:text-gray-100"
        onSubmit={event => {
          event.preventDefault()
          if (!busy && reason.trim()) onConfirm(reason.trim(), reasons.map(({ code }) => code))
        }}>
        <h3 id="test-override-title" className="border-b border-gray-200 px-5 py-4 font-semibold dark:border-gray-700">保留帳務並標記為測試</h3>
        <div className="space-y-3 overflow-y-auto p-5 text-sm">
          <p>這張訂單已有以下帳務紀錄：</p>
          <ul className="list-disc pl-5">
            {reasons.map(({ code, label }) => <li key={code}>{label}</li>)}
          </ul>
          <div id="test-override-warning" className="space-y-2 rounded-lg bg-amber-50 p-3 leading-6 text-amber-900 dark:bg-amber-950 dark:text-amber-100">
            <p>既有付款、退款、紅利與薪獎紀錄會保留，差額仍保持目前狀態。之後重新查詢的營業額報表、新一期薪獎與新紅利計算會排除此單。</p>
            {hasPostedRecords && <p className="font-semibold">此單已有非草稿薪獎或已入帳紅利。既有紀錄不會自動沖銷或改寫，已入帳的那期需由帳務另外處理。</p>}
          </div>
          <label className="block font-medium" htmlFor="test-override-reason">覆寫原因（必填）</label>
          <p>請另填這次標記的原因。你可以編輯帶入的原因。</p>
          <textarea id="test-override-reason" required maxLength={1000} rows={3} value={reason} disabled={busy}
            onChange={event => setReason(event.target.value)} className="w-full rounded-lg border border-gray-300 p-2 dark:border-gray-600 dark:bg-gray-700" />
        </div>
        <div className="flex flex-wrap justify-end gap-2 border-t border-gray-200 p-4 text-sm dark:border-gray-700">
          <button type="button" disabled={busy} onClick={onClose} className="min-h-11 rounded-lg border border-gray-300 px-3 dark:border-gray-600">返回</button>
          <button type="submit" disabled={busy || !reason.trim()} className="min-h-11 rounded-lg bg-amber-800 px-3 font-medium text-white disabled:opacity-50">{busy ? '儲存中…' : '確認保留帳務並標記'}</button>
        </div>
      </form>
    </div>
  )
}

export function OrderDetailDrawer({ order, onClose, readOnly = false, workflow, allCampuses = false }: { order: Order; onClose: () => void; readOnly?: boolean; workflow?: OrderWorkflow; allCampuses?: boolean }) {
  const notify = useNotification()
  const qc = useQueryClient()
  const orderPanel = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null
    const overflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    orderPanel.current?.focus()
    return () => { document.body.style.overflow = overflow; previous?.focus() }
  }, [])
  const [composingNotice, setComposingNotice] = useState(false)
  const [amending, setAmending] = useState(false)
  const { data: noticeAdmin } = useQuery({ queryKey: ['admin', 'me'], queryFn: fetchAdminMe })
  const canEdit = !readOnly && (!workflow || workflow === 'edit') && hasAdminPermission(noticeAdmin?.user, 'order_edit')
  const [, rerenderAtCourseEnd] = useState(0)
  const completionNow = Date.now()
  useEffect(() => {
    if (!canEdit) return
    const next = Math.min(...order.reservations
      .map(reservation => Date.parse(reservation.completion_available_at ?? ''))
      .filter(instant => instant > completionNow))
    if (!Number.isFinite(next)) return
    const delay = Math.min(Math.max(0, next - Date.now()), 2_147_483_647)
    const timeout = window.setTimeout(() => rerenderAtCourseEnd(tick => tick + 1), delay)
    return () => window.clearTimeout(timeout)
  }, [canEdit, completionNow, order.reservations])
  const canViewGroupMemberOrigins = canEdit && hasAdminPermission(noticeAdmin?.user, 'insurance_records')
  const schedulingLock = useMutation({
    mutationFn: ({ reservationId, locked }: { reservationId: number; locked: boolean }) =>
      setOrderSchedulingLock(order.id, reservationId, locked),
    onSuccess: async (response) => {
      await qc.invalidateQueries({ queryKey: ['admin', 'orders'] })
      notify.success(response.msg)
    },
    onError: () => notify.error('無法更新自動重排鎖定，請重新載入訂單。'),
  })
  const [groupMerge, setGroupMerge] = useState<{ sourceId: number; label: string; targets: GroupMergeTarget[]; error: string; preview?: GroupMemberReconcilePreview } | null>(null)
  const [groupMemberOrigins, setGroupMemberOrigins] = useState<GroupMemberOrigin[] | null>(null)
  const [groupSplit, setGroupSplit] = useState<{ reservation: Order['reservations'][number]; label: string } | null>(null)
  const openGroupMerge = useMutation({
    mutationFn: ({ reservationId }: { reservationId: number; label: string }) => fetchGroupMergeTargets(order.id, reservationId),
    onSuccess: (targets, { reservationId, label }) => setGroupMerge({ sourceId: reservationId, label, targets, error: '' }),
    onError: (error) => notify.error(groupMergeErrorMessage(error)),
  })
  const confirmGroupMerge = useMutation({
    mutationFn: ({ sourceId, targetId, mode }: { sourceId: number; targetId: number; mode: GroupMergeChoice }) => mergeOrderGroups(order.id, sourceId, targetId, mode),
    onSuccess: async (response) => {
      setGroupMerge(null)
      await qc.invalidateQueries({ queryKey: ['admin', 'orders'] })
      notify.success(response.msg)
    },
    onError: (error) => setGroupMerge(current => current && { ...current, error: groupMergeErrorMessage(error) }),
  })
  const previewMemberReconcile = useMutation({
    mutationFn: ({ sourceId, targetId }: { sourceId: number; targetId: number }) => previewGroupMemberReconciliation(order.id, sourceId, targetId),
    onSuccess: preview => setGroupMerge(current => current && { ...current, preview, error: '' }),
    onError: error => setGroupMerge(current => current && { ...current, preview: undefined, error: groupMergeErrorMessage(error) }),
  })
  const confirmMemberReconcile = useMutation({
    mutationFn: ({ sourceId, preview, pairs }: { sourceId: number; preview: GroupMemberReconcilePreview; pairs: GroupMemberPair[] }) =>
      confirmGroupMemberReconciliation(order.id, sourceId, preview.groups[1].reservation_id, preview.token, pairs),
    onSuccess: async response => {
      setGroupMerge(null)
      await qc.invalidateQueries({ queryKey: ['admin', 'orders'] })
      notify.success(response.msg)
    },
    onError: error => setGroupMerge(current => current && { ...current, preview: undefined, error: groupMergeErrorMessage(error) }),
  })
  const openMemberOrigins = useMutation({
    mutationFn: (reservationId: number) => fetchGroupMemberOrigins(order.id, reservationId),
    onSuccess: setGroupMemberOrigins,
    onError: error => notify.error(groupMergeErrorMessage(error)),
  })
  const mayReconcile = hasAdminPermission(noticeAdmin?.user, 'order_payments')
  const paymentsHref = mayReconcile
    ? `/${currentClientCode()}/console/orders/payments?search=${encodeURIComponent(order.sn)}${order.is_test ? '&include_test=1' : ''}`
    : undefined
  const balanceWorkflowAccess = {
    enabled: noticeAdmin?.user?.order_refund_charge_enabled === true,
    charge: hasAdminPermission(noticeAdmin?.user, 'order_charge_operate'),
    request: hasAdminPermission(noticeAdmin?.user, 'order_amendment_refund_request'),
    review: hasAdminPermission(noticeAdmin?.user, 'order_amendment_refund_review'),
    waive: hasAdminPermission(noticeAdmin?.user, 'order_balance_waive'),
    wholeOrderRefund: hasAdminPermission(noticeAdmin?.user, 'order_refunds'),
  }
  const canReconcileBalance = !readOnly && (!order.is_test || balanceWorkflowAccess.enabled) && (!workflow || workflow === 'payments') && mayReconcile
  const canReconcile = canReconcileBalance && !order.is_test
  const mayRefund = hasAdminPermission(noticeAdmin?.user, 'order_refunds')
  const canRefund = !readOnly && !order.is_test && (!workflow || workflow === 'refunds') && mayRefund
  const canNotify = !readOnly && !order.is_test && !workflow && hasAdminPermission(noticeAdmin?.user, 'notifications') && hasAdminPermission(noticeAdmin?.user, 'order_view')
    && !['campus_manager', 'campus_principal'].includes(noticeAdmin?.user?.role || '')
  const [testReason, setTestReason] = useState<string | null>(null)
  const [testStatusError, setTestStatusError] = useState<{ detail: string; reasons?: OrderTestStatusBlockReason[]; canOverride: boolean } | null>(null)
  const [testOverrideOpen, setTestOverrideOpen] = useState(false)
  const testAction = order.is_test ? '取消測試標記' : '標記為測試訂單'
  const testStatusMutation = useMutation({
    mutationFn: ({ reason, acknowledgedReasons }: { reason: string; acknowledgedReasons?: string[] }) =>
      changeOrderTestStatus(order.id, !order.is_test, reason, acknowledgedReasons),
    onSuccess: async (response) => {
      const dashboardChannel = openDashboardRefreshChannel()
      dashboardChannel?.postMessage('refresh')
      dashboardChannel?.close()
      await Promise.all([
        qc.invalidateQueries({ queryKey: ['admin', 'orders'] }),
        qc.invalidateQueries({ queryKey: ['admin', 'campus-orders'] }),
        qc.invalidateQueries({ queryKey: ['admin', 'dashboard'] }),
      ])
      setTestReason(null)
      setTestOverrideOpen(false)
      notify.success(response.msg)
    },
    onError: (error: { response?: { status?: number; data?: {
      reasons?: OrderTestStatusBlockReason[]
      can_override?: boolean
    } } }) => {
      const data = error.response?.data
      setTestOverrideOpen(false)
      setTestStatusError({
        detail: getOrderResponseMessage(error) || '無法更新測試標記，請再試一次。',
        reasons: data?.reasons,
        canOverride: error.response?.status === 409 && data?.can_override === true,
      })
    },
  })

  // 編輯狀態（reservation id → 教練 id 或 null）
  const [coachAssignments, setCoachAssignments] = useState<Record<number, number | null>>(() => {
    const init: Record<number, number | null> = {}
    order.reservations.forEach((r) => {
      init[r.id] = r.preferred_coach_id ?? null
    })
    return init
  })
  const [bookingEdits, setBookingEdits] = useState<Record<number, { date: string; start_time: string; end_time: string }>>(() => {
    const init: Record<number, { date: string; start_time: string; end_time: string }> = {}
    order.reservations.forEach((r) => {
      r.bookings.forEach((b) => {
        init[b.id] = {
          date: b.date,
          start_time: (b.start_time || '').slice(0, 5),
          end_time: (b.end_time || '').slice(0, 5),
        }
      })
    })
    return init
  })
  const [paymentStatus, setPaymentStatus] = useState<PaymentStatus>(order.payment_status)
  const [rejectTransfer, setRejectTransfer] = useState(false)
  const canRejectTransfer = order.latest_payment_has_unrejected_transfer_report
  const [bankPostedDate, setBankPostedDate] = useState(order.bank_posted_date ?? '')
  const [editing, setEditing] = useState(false)
  const sharedPaymentHeld = !order.expired_course_recovery && order.reservations.some((r) => r.shared_course_class_id && r.shared_class_status === 'collecting')
  const postingDateMode = order.manual_payment_posting_date_mode
  const canEnterPostingDate = editing && canReconcile && !sharedPaymentHeld && paymentStatus === 'paid'
    && (postingDateMode === 'optional' || postingDateMode === 'required')
  const postingDateChanged = canEnterPostingDate && bankPostedDate !== (order.bank_posted_date ?? '')
  const hasPaymentChanges = paymentStatus !== order.payment_status || postingDateChanged || rejectTransfer
  const postingDateRequired = canEnterPostingDate && postingDateMode === 'required' && hasPaymentChanges
  const todayInTaipei = taipeiDate.format(new Date())
  let postingDateError = ''
  if (postingDateRequired && !bankPostedDate) {
    postingDateError = '核對為已付款時，請填寫入帳日期'
  } else if (canEnterPostingDate && bankPostedDate > todayInTaipei) {
    postingDateError = '入帳日期不可晚於今天（台北時間）'
  }
  const [jpyReceiptConfirmed,setJpyReceiptConfirmed]=useState(false)
  const receiptSettlement = editing && paymentStatus === 'paid' && order.payment_status !== 'paid'
    ? order.expired_course_recovery?.payable ?? order.settlement : order.settlement
  const requiresJpyReceipt = paymentStatus === 'paid' && order.payment_status !== 'paid' && receiptSettlement?.currency !== 'TWD' && Boolean(receiptSettlement)
  useEffect(()=>{setJpyReceiptConfirmed(false)},[order.id,order.payment_status,receiptSettlement?.amount,editing])
  const [groupLinkDraft, setGroupLinkDraft] = useState(order.line_group_url || '')
  const [groupLinkError, setGroupLinkError] = useState('')
  useEffect(() => { setGroupLinkDraft(order.line_group_url || ''); setGroupLinkError('') }, [order.id, order.line_group_url])
  const groupLinkMutation = useMutation({
    mutationFn: () => saveClassGroupLink(order.id, groupLinkDraft.trim()),
    onMutate: () => setGroupLinkError(''),
    onSuccess: (response) => { qc.invalidateQueries({ queryKey: ['admin', 'orders'] }); notify.success(response.msg) },
    onError: (error: any) => setGroupLinkError(error?.response?.data?.msg || '群組連結儲存失敗，請重試'),
  })
  const [confirmCompletionId, setConfirmCompletionId] = useState<number | null>(null)

  const resetOrderEdits = () => {
    const assignments: Record<number, number | null> = {}
    const bookings: Record<number, { date: string; start_time: string; end_time: string }> = {}
    order.reservations.forEach((reservation) => {
      assignments[reservation.id] = reservation.preferred_coach_id ?? null
      reservation.bookings.forEach((booking) => {
        bookings[booking.id] = {
          date: booking.date,
          start_time: formatTime(booking.start_time),
          end_time: formatTime(booking.end_time),
        }
      })
    })
    setCoachAssignments(assignments)
    setBookingEdits(bookings)
    setPaymentStatus(order.payment_status)
    setRejectTransfer(false)
    setBankPostedDate(order.bank_posted_date ?? '')
  }

  const [emailOpen, setEmailOpen] = useState(false)
  const [paymentLink, setPaymentLink] = useState('')
  useEffect(() => setPaymentLink(''), [order.id])
  const [cancelOpen, setCancelOpen] = useState(false)
  const [cancelForm, setCancelForm] = useState({ reason: 'schedule', reason_note: '', bank_name: '', account_number: '', account_holder: '',overseas_details:'' })
  const [refundChoice, setRefundChoice] = useState('auto')
  const [manualRefund, setManualRefund] = useState('')
  const activeGroupCount = order.reservations.filter(row => !['cancelled', 'deleted'].includes(row.status)).length
  const canStartCancellation = activeGroupCount > 0 && (!order.cancellation || order.cancellation.status === 'rejected')
  const { data: refundPreview, isError: refundPreviewError, refetch: reloadRefundPreview } = useQuery({
    queryKey: ['admin', 'orders', order.id, 'refund-preview'],
    queryFn: () => previewOrderRefund(order.id),
    enabled: canRefund && (canStartCancellation || order.cancellation?.status === 'requested'),
  })
  const cancellationExpired = refundPreview != null && (refundPreview.course_started === true || refundPreview.days_before < 0)
  const cancellationBlocked = !refundPreview || refundPreviewError || cancellationExpired
  const cancellationMode = refundPreview?.cancellation_mode
  const directCancellation = cancellationMode === 'direct'
  const refundCancellation = cancellationMode === 'refund'
  const cancellationLabel = refundCancellation ? '取消整張訂單／退款' : '取消整張訂單'
  const requiresRefundBank = refundCancellation && (
    refundPreview?.requires_cash_review || !['newebpay', 'credit_card', 'apple_pay', 'google_pay'].includes(order.payment_method)
  )
  const selectedRule = refundPreview?.available_rules.find(rule => refundChoice === `rule:${rule.days_before}`)
  const manualRefundValid = manualRefund !== '' && Number.isInteger(Number(manualRefund)) && Number(manualRefund) >= 0 && Number(manualRefund) <= (refundPreview?.original_amount ?? -1)
  const displayedRefund = refundChoice === 'manual' ? (manualRefundValid ? Number(manualRefund) : null) : selectedRule && refundPreview
    ? Math.max(0, Math.round(refundPreview.original_amount * (selectedRule.refund_percent - Number(refundPreview.handling_fee_percent)) / 100))
    : (refundPreview?.refund_amount ?? null)
  const nativeRefund=refundPreview?.settlement&&displayedRefund!==null
    ? quoteJpyPreview([displayedRefund],[0],refundPreview.settlement.rate,true,refundPreview.settlement.currency)?.amounts[0]??null:null
  const refundLabel=refundPreview?.settlement
    ? nativeRefund===null?'請確認原幣退款金額':formatPaymentValue(nativeRefund,refundPreview.settlement.currency)
    : displayedRefund===null?'請輸入有效金額':`NT$ ${displayedRefund.toLocaleString()}`
  const [emailForm, setEmailForm] = useState({
    recipient_email: order.user_email || '',
    subject: `[${order.sn}] 課程通知`,
    message: '',
  })
  const [emailRequestKey, setEmailRequestKey] = useState(() => crypto.randomUUID())
  const [emailError, setEmailError] = useState('')
  const { data: emailMode } = useQuery({ queryKey: ['admin', 'order-email-mode', order.id], queryFn: () => fetchOrderEmailMode(order.id), enabled: emailOpen })
  const [emailUnconfirmed, setEmailUnconfirmed] = useState(false)
  const emailErrorRef = useRef<HTMLParagraphElement>(null)
  const emailDialogRef = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (!emailOpen) return
    const previous = document.activeElement as HTMLElement | null
    emailDialogRef.current?.querySelector<HTMLInputElement>('input')?.focus()
    return () => { previous?.focus() }
  }, [emailOpen])
  useEffect(() => { if (emailError) emailErrorRef.current?.scrollIntoView({ block: 'nearest' }) }, [emailError])
  const emailAddressValid = /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(emailForm.recipient_email.trim())
  const emailValid = emailAddressValid && !!emailForm.subject.trim() && !!emailForm.message.trim()
  const openOrderEmail = () => { setEmailRequestKey(crypto.randomUUID()); setEmailError(''); setEmailUnconfirmed(false); setEmailOpen(true) }

  const emailMutation = useMutation({
    mutationFn: () => sendOrderEmail(order.id, { ...emailForm, request_key: emailRequestKey }),
    onMutate: () => setEmailError(''),
    onSuccess: (res) => {
      qc.invalidateQueries({ queryKey: ['admin', 'notification-deliveries'] })
      if (res.code === 200) {
        notify.success(res.msg)
        setEmailOpen(false)
      } else if (res.code === 202) {
        setEmailError(res.msg); setEmailUnconfirmed(true)
      } else {
        setEmailError(res.msg)
      }
    },
    onError: (e: any) => {
      const data = e.response?.data
      const text = ['msg', 'detail', 'recipient_email', 'subject', 'message', 'request_key']
        .map(key => data?.[key]).map(value => Array.isArray(value) ? value[0] : value).find(value => typeof value === 'string' && value)
      setEmailError(text || '寄送結果未確認，請查詢發送紀錄，避免重複寄送。')
      if (!e.response || e.response.status >= 500) setEmailUnconfirmed(true)
      qc.invalidateQueries({ queryKey: ['admin', 'notification-deliveries'] })
    },
  })
  const paymentLinkMutation = useMutation({
    mutationFn: () => fetchGuestPaymentLink(order.id),
    onSuccess: ({ path, valid_days }) => {
      const link = new URL(path, window.location.origin).toString()
      setPaymentLink(link)
      notify.success(`付款連結已產生（${valid_days} 天有效），請按下方按鈕複製`)
    },
    onError: (error: any) => { setPaymentLink(''); notify.error(error?.response?.data?.msg || '無法產生付款連結') },
  })
  const copyPaymentLink = async () => {
    try {
      await navigator.clipboard.writeText(paymentLink)
      notify.success('付款連結已複製，請只傳給此訂單的客人')
    } catch {
      notify.error('無法自動複製；請點連結欄位後按 Ctrl+C')
    }
  }
  const copySystemOrderNumber = async () => {
    if (!order.order_number) return
    try {
      await navigator.clipboard.writeText(order.order_number)
      notify.success('系統訂單編號已複製')
    } catch {
      notify.error('請選取系統訂單編號後手動複製')
    }
  }
  const cancelMutation = useMutation({
    mutationFn: () => {
      const reason = { reason: cancelForm.reason, reason_note: cancelForm.reason_note }
      if (directCancellation) return requestOrderCancellation(order.id, { ...reason, cancellation_mode: 'direct' })
      if (!refundCancellation || !refundPreview) throw new Error('請重新確認取消方式')
      return requestOrderCancellation(order.id, {
        ...reason,
        cancellation_mode: 'refund',
        refund_bank: {
          bank_name: cancelForm.bank_name, account_number: cancelForm.account_number,
          account_holder: cancelForm.account_holder, overseas_details: cancelForm.overseas_details,
        },
        ...(refundPreview.settlement ? {
          currency: refundPreview.settlement.currency,
          expected_refund_amount: refundPreview.requires_cash_review ? null : nativeRefund,
        } : {}),
        ...(!refundPreview.requires_cash_review && refundChoice === 'manual' ? { manual_refund_amount: Number(manualRefund) } : {}),
        ...(!refundPreview.requires_cash_review && selectedRule ? { selected_rule_days_before: selectedRule.days_before } : {}),
      })
    },
    onSuccess: (response) => {
      qc.invalidateQueries({ queryKey: ['admin', 'orders'] })
      qc.invalidateQueries({ queryKey: ['admin', 'bookings'] })
      setCancelOpen(false)
      notify.success(response.msg)
    },
    onError: (error: any) => {
      if (error?.response?.status === 409) {
        qc.invalidateQueries({ queryKey: ['admin', 'orders', order.id] })
        setCancelOpen(false)
      }
      notify.error(error?.response?.data?.msg || '取消訂單失敗')
    },
  })
  const cancelDialog=useAdminDialog(cancelOpen,cancelMutation.isPending,()=>setCancelOpen(false))
  const completeCourse = useMutation({
    mutationFn: (reservationId: number) => completeOrderCourse(order.id, reservationId),
    onSuccess: (response) => {
      setConfirmCompletionId(null)
      qc.invalidateQueries({ queryKey: ['admin', 'orders'] })
      qc.invalidateQueries({ queryKey: ['admin', 'bookings'] })
      qc.invalidateQueries({ queryKey: ['admin', 'evaluations'] })
      qc.invalidateQueries({ queryKey: ['admin', 'payroll'] })
      notify.success(response.msg)
    },
    onError: (error: any) => notify.error(error?.response?.data?.msg || error?.response?.data?.detail || '完課確認失敗'),
  })

  const rejectOlderReport = useMutation({
    mutationFn: (paymentId: number) => rejectOrderTransferReport(order.id, paymentId),
    onSuccess: (response) => notify.success(response.msg),
    onError: (error) => notify.error(getOrderResponseMessage(error) || '無法駁回匯款回報'),
    onSettled: () => Promise.all([
      qc.invalidateQueries({ queryKey: ['admin', 'orders'] }),
      qc.invalidateQueries({ queryKey: ['admin', 'bookings'] }),
    ]),
  })

  const restoreDesignatedCoach = useMutation({
    retry: false,
    mutationFn: ({ reservationId, coachId }: { reservationId: number; coachId: number }) =>
      restoreOrderDesignatedCoach(order.id, reservationId, coachId, allCampuses),
    onSuccess: ({ data, msg }) => {
      qc.setQueriesData<Order>({ queryKey: ['admin', 'orders', 'detail', order.id] }, data)
      qc.setQueriesData<Order>({ queryKey: ['admin', 'orders', order.id], exact: true }, data)
      qc.setQueriesData<OrdersPageData>({
        queryKey: ['admin', 'orders'],
        predicate: ({ queryKey }) => typeof queryKey[2] === 'object',
      }, (cached) => cached && {
        ...cached,
        items: cached.items.map((row) => row.id === data.id ? {
          ...row, reservations: data.reservations, payment_status: data.payment_status, payment_method: data.payment_method,
        } : row),
      })
      notify.success(msg)
    },
  })

  const singleReschedule = useBulkReschedule()
  const saveMutation = useMutation({
    mutationFn: (action: 'save' | 'schedule') => {
      const studentSpecifiedIds = new Set(
        order.reservations
          .filter((r) => r.is_preferred_coach)
          .map((r) => r.id),
      )
      const updates = Object.entries(canEdit ? coachAssignments : {})
        .filter(([rid]) => !studentSpecifiedIds.has(Number(rid)))
        .map(([rid, cid]) => ({
          reservation_id: Number(rid),
          coach_id: cid,
        }))
      const bookingUpdates = Object.entries(canEdit ? bookingEdits : {}).map(([bookingId, value]) => ({
        booking_id: Number(bookingId),
        date: value.date,
        start_time: value.start_time,
        end_time: value.end_time,
      }))
      return updateOrder(order.id, {
        action,
        payment_status: hasPaymentChanges ? paymentStatus : undefined,
        bank_posted_date: postingDateChanged ? bankPostedDate || null : undefined,
        reject_transfer_report: rejectTransfer || undefined,
        payment_currency:requiresJpyReceipt&&jpyReceiptConfirmed?receiptSettlement?.currency:undefined,
        payment_received_amount:requiresJpyReceipt&&jpyReceiptConfirmed?receiptSettlement?.amount:undefined,
        reservation_updates: updates,
        booking_updates: bookingUpdates,
      })
    },
    onSuccess: (res) => {
      qc.invalidateQueries({ queryKey: ['admin', 'orders'] })
      qc.invalidateQueries({ queryKey: ['admin', 'bookings'] })
      if (res.code === 200) {
        notify.success(res.restore_expired_courses ? '付款已儲存。請在明細預覽逾期課程復原，或交由總部管理員處理。' : res.msg)
        setEditing(false)
      } else {
        notify.error(res.msg)
      }
    },
    onError: (error) => notify.error(getOrderResponseMessage(error) || '更新失敗'),
  })
  const substitutionMutation = useMutation({
    mutationFn: ({ reservations, coachId, reason, notices }: {
      reservations: Order['reservations']; coachId: number; reason: string; notices: CoachSubstitutionNotices
    }) => {
      const version = Math.max(0, ...(order.revisions ?? []).map(row => row.version))
      return updateOrder(order.id, {
        action: 'save', substitution_version: version || undefined, ...notices,
        reservation_updates: reservations.map(row => {
          if (row.preferred_coach_id === null) throw new Error('原教練已變更，請重新載入訂單。')
          return { reservation_id: row.id, coach_id: coachId,
            substitution: { expected_coach_id: row.preferred_coach_id, reason } }
        }),
      })
    },
    onSuccess: (result) => {
      qc.invalidateQueries({ queryKey: ['admin', 'orders'] })
      qc.invalidateQueries({ queryKey: ['admin', 'bookings'] })
      notify.success(result.msg)
      setEditing(false)
    },
    onError: (error) => notify.error(getOrderResponseMessage(error) || '改派未儲存，請重新核對訂單。'),
  })
  const firstR = order.reservations[0]
  const statusPill = getOrderStatusPill(order.reservations)
  const paymentPill = getPaymentPill(order)
  const courseBookings = order.reservations.flatMap((r) => r.bookings)
  const orderDiscountCodes = [...new Set(order.reservations.flatMap(row => row.discount_code?.split(', ') || []).filter(Boolean))]
  const invalidBooking = courseBookings.find((booking) => {
    const edit = bookingEdits[booking.id]
    return !edit?.date || !edit.start_time || !edit.end_time || edit.end_time <= edit.start_time
  })
  const hasBookingChanges = courseBookings.some((booking) => {
    const edit = bookingEdits[booking.id]
    return edit && (
      edit.date !== booking.date ||
      edit.start_time !== formatTime(booking.start_time) ||
      edit.end_time !== formatTime(booking.end_time)
    )
  })
  const hasCoachChanges = order.reservations.some((reservation) =>
    !reservation.is_preferred_coach &&
    coachAssignments[reservation.id] !== (reservation.preferred_coach_id ?? null),
  )
  const hasOrderChanges = hasBookingChanges || hasCoachChanges || hasPaymentChanges
  const canScheduleUnassigned = order.can_schedule_unassigned ?? order.reservations.some(reservation =>
    reservation.status === 'created' && !reservation.preferred_coach_id &&
    !reservation.scheduling_locked && !reservation.shared_course_class_id && reservation.bookings.length > 0,
  )

  return (
    <>
      <div className="fixed inset-0 z-40 bg-black/50 animate-fadeIn" onClick={onClose} />
      <div ref={orderPanel} role="dialog" aria-modal="true" aria-label={`訂單 ${order.sn}`} tabIndex={-1}
        className="fixed inset-y-0 right-0 z-50 w-full max-w-2xl bg-white dark:bg-gray-800 shadow-2xl outline-none flex flex-col animate-slideIn"
        onKeyDown={event => {
          if (event.key !== 'Tab' || (event.target as HTMLElement).closest('[role="dialog"]') !== event.currentTarget) return
          const elements = Array.from(event.currentTarget.querySelectorAll<HTMLElement>('button:not(:disabled),input:not(:disabled),select:not(:disabled),textarea:not(:disabled),a[href],[tabindex="0"]')).filter(element => element.getClientRects().length > 0)
          const first = elements[0], last = elements[elements.length - 1]
          if (event.shiftKey && (document.activeElement === first || document.activeElement === orderPanel.current)) { event.preventDefault(); last?.focus() }
          else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus() }
        }}>
        <div className="relative px-4 py-4 text-white sm:px-6" style={{ background: `linear-gradient(135deg, ${PRIMARY} 0%, #7c3aed 100%)` }}>
          <div className="flex flex-wrap items-center gap-2 pr-10">
            <h2 className="mr-1 font-mono text-base font-semibold sm:text-lg">{order.sn}</h2>
            {!editing && canNotify && <button onClick={() => setComposingNotice(true)} className="min-h-10 rounded-md bg-white/20 px-3 py-2 text-xs font-medium hover:bg-white/30">發送站內通知</button>}
            {!editing && (canEdit || canReconcile || canRefund) && (
              <>
                {(canEdit || canReconcile) && <button
                  onClick={() => { resetOrderEdits(); setEditing(true) }}
                  className="flex min-h-10 items-center gap-1 rounded-md bg-white/20 px-3 py-2 text-xs font-medium hover:bg-white/30"
                >
                  <Edit2 size={12} />{canEdit && canReconcile ? '付款／排課' : canEdit ? '修改排課' : '核對付款'}
                </button>}
                {canEdit && <button onClick={() => setAmending(true)} className="min-h-10 rounded-md bg-white/20 px-3 py-2 text-xs font-medium hover:bg-white/30">修改課程／人數與差額</button>}
                {canEdit && hasBulkReschedulable(order) && <button onClick={() => singleReschedule.open({ kind: 'ids', ids: [order.id] })} className="min-h-10 rounded-md bg-white/20 px-3 py-2 text-xs font-medium hover:bg-white/30">改回自動排課</button>}
                {canEdit && !order.is_test && <button
                  onClick={openOrderEmail}
                  className="flex min-h-10 items-center gap-1 rounded-md bg-white/20 px-3 py-2 text-xs font-medium hover:bg-white/30"
                >
                  <Mail size={12} />寄信
                </button>}
                {canRefund && canStartCancellation && <button onClick={() => setCancelOpen(true)} disabled={cancellationBlocked || !(directCancellation || refundCancellation)} className="min-h-11 rounded-md bg-red-500/80 px-3 py-2 text-xs font-medium hover:bg-red-500 disabled:opacity-40">{cancellationLabel}</button>}
              </>
            )}
          </div>
          <button onClick={onClose} aria-label="關閉訂單明細" className="absolute right-2 top-2 flex h-10 w-10 items-center justify-center rounded-lg text-white/80 hover:bg-white/20 hover:text-white"><X size={20} /></button>
        </div>

        <div className="flex-1 overflow-y-auto p-6 space-y-6">
          <CapacityConflictBanner conflict={order.capacity_conflict} />
          {!readOnly && !editing && workflow !== 'refunds' && <ExpiredOrderRecoveryPanel key={order.id} order={order} />}
          {canRefund && cancellationExpired && <p role="status" className="text-sm">首堂課已開始，無法新增取消申請。</p>}
          {canRefund && canStartCancellation && cancellationMode === 'reconcile' && <p role="status" className="text-sm">請先核對匯款、金流或補款紀錄，再取消訂單。</p>}
          {canRefund && refundPreviewError && <p role="alert" className="text-sm">無法確認取消資格。 <button type="button" className="underline" onClick={() => reloadRefundPreview()}>重試</button></p>}
          <div className="flex flex-wrap gap-2">
            {order.is_test && <TestOrderBadge />}
            <span className={`inline-flex items-center px-3 py-1 text-xs font-medium rounded-full ${statusPill.cls}`}>{statusPill.label}</span>
            <span className={`inline-flex items-center px-3 py-1 text-xs font-medium rounded-full ${paymentPill.cls}`}>{paymentPill.label}</span>
          </div>
          {!readOnly && !editing && (!workflow || workflow === 'edit') && (order.can_mark_test || (order.can_check_test_status && !order.is_test)) && (
            testReason === null ? <button type="button" onClick={() => {
              setTestStatusError(null)
              setTestReason('')
              if (!order.can_mark_test) testStatusMutation.mutate({ reason: '' })
            }} className="min-h-11 rounded-lg border border-amber-300 px-3 text-sm font-medium text-amber-800 dark:border-amber-700 dark:text-amber-200">{order.can_mark_test ? testAction : '查看測試標記阻擋原因'}</button> :
              <form className="space-y-2 rounded-lg border border-amber-300 p-3 text-sm dark:border-amber-700 dark:text-gray-100" onSubmit={event => {
                event.preventDefault()
                if (!order.can_mark_test || testStatusMutation.isPending || !testReason.trim()) return
                setTestStatusError(null)
                testStatusMutation.mutate({ reason: testReason.trim() })
              }}>
                {order.can_mark_test && <>
                  <label className="block font-medium" htmlFor="test-order-reason">{testAction}的原因</label>
                  <textarea id="test-order-reason" required maxLength={1000} value={testReason} onChange={event => setTestReason(event.target.value)}
                    disabled={testStatusMutation.isPending} className="w-full rounded-lg border border-gray-300 p-2 dark:border-gray-600 dark:bg-gray-700" rows={2} />
                </>}
                {testStatusError && (
                  <div role="alert" className="space-y-1 text-red-700 dark:text-red-300">
                    <p>{testStatusError.detail}</p>
                    {!!testStatusError.reasons?.length && (
                      <ul className="list-disc space-y-1 pl-5">
                        {testStatusError.reasons.map(({ code, label, hint }) => (
                          <li key={code}><strong>{label}</strong>：{hint}</li>
                        ))}
                      </ul>
                    )}
                  </div>
                )}
                <div className="flex flex-wrap gap-2">
                  {order.can_mark_test && <button type="submit" disabled={testStatusMutation.isPending || !testReason.trim()} className="min-h-11 rounded-lg bg-violet-700 px-3 font-medium text-white disabled:opacity-50">{testStatusMutation.isPending ? '儲存中…' : testAction}</button>}
                  {order.can_mark_test && testStatusError?.canOverride && !!testStatusError.reasons?.length && (
                    <button type="button" onClick={() => setTestOverrideOpen(true)} className="min-h-11 rounded-lg border border-amber-600 px-3 font-medium text-amber-800 dark:text-amber-200">保留帳務並標記為測試</button>
                  )}
                  {!order.can_mark_test && testStatusMutation.isPending && <span role="status" className="self-center">查詢中…</span>}
                  <button type="button" disabled={testStatusMutation.isPending} onClick={() => setTestReason(null)} className="min-h-11 rounded-lg border border-gray-300 px-3 dark:border-gray-600">返回</button>
                </div>
              </form>
          )}
          {(order.amendment_balance || canReconcileBalance) && <AmendmentBalancesPanel key={order.id} order={order}
            canReconcile={canReconcileBalance} canRefund={canRefund} workflowAccess={balanceWorkflowAccess}
            paymentsHref={!canReconcileBalance && (!order.is_test || balanceWorkflowAccess.enabled) ? paymentsHref : undefined}
            refundsHref={!order.is_test && mayRefund && !canRefund ? `/${currentClientCode()}/console/orders/refunds?search=${encodeURIComponent(order.sn)}` : undefined}
          />}

          <section>
            <h3 className="text-sm font-semibold text-gray-900 dark:text-white mb-3 flex items-center gap-2"><User size={14} style={{ color: PRIMARY }} />訂單聯絡資料</h3>
            <div className="bg-gray-50 dark:bg-gray-700 rounded-lg p-4 space-y-2 text-sm">
              <div className="flex justify-between gap-4"><span className="shrink-0 text-gray-500 dark:text-gray-300">聯絡人姓名</span><span className="min-w-0 break-all text-right text-gray-900 dark:text-white">{order.booking_contact?.name || order.name || order.user_name}</span></div>
              <div className="flex justify-between gap-4"><span className="shrink-0 text-gray-500 dark:text-gray-300">Email</span><span className="min-w-0 break-all text-right font-mono text-gray-900 dark:text-white">{order.booking_contact?.email || order.user_email || '—'}</span></div>
              <div className="flex justify-between gap-4"><span className="shrink-0 text-gray-500 dark:text-gray-300">聯絡電話</span><span className="min-w-0 break-all text-right text-gray-900 dark:text-white">{order.booking_contact?.phone || '—'}</span></div>
              <div className="flex justify-between gap-4"><span className="shrink-0 text-gray-500 dark:text-gray-300">通訊軟體</span><span className="min-w-0 break-all text-right text-gray-900 dark:text-white">{order.booking_contact?.messenger_id ? `${order.booking_contact.messenger_type} ${order.booking_contact.messenger_id}` : '—'}</span></div>
              <div className="flex justify-between gap-4"><span className="shrink-0 text-gray-500 dark:text-gray-300">訂購會員</span><span className="min-w-0 break-all text-right text-gray-900 dark:text-white">{order.user_name || '訪客'}</span></div>
            </div>
          </section>

          {canEdit && <section className="rounded-lg border border-gray-200 p-4 dark:border-gray-700">
            <h3 className="text-sm font-semibold text-gray-900 dark:text-white">上課群組連結</h3>
            <p className="mt-2 text-xs leading-5 text-gray-500 dark:text-gray-400">先由行政建立群組，再貼上完整 HTTPS 邀請連結。已付款會員可在這張訂單加入；通知依「自動通知」的群組邀請範本與天數排程，儲存不會立即寄信或重寄已發送通知。</p>
            <label className="mt-3 block text-xs font-medium text-gray-700 dark:text-gray-300">群組邀請網址
              <input aria-label="群組邀請網址" value={groupLinkDraft} onChange={event => { setGroupLinkDraft(event.target.value); setGroupLinkError('') }} disabled={groupLinkMutation.isPending} placeholder="https://line.me/ti/g/..." className="mt-1 min-h-11 w-full rounded-lg border border-gray-300 bg-white px-3 text-sm text-gray-900 dark:border-gray-600 dark:bg-gray-800 dark:text-white" />
            </label>
            {groupLinkError && <p role="alert" className="mt-2 text-xs text-red-600 dark:text-red-400">{groupLinkError}</p>}
            <div className="mt-3 flex flex-wrap gap-2"><button type="button" disabled={groupLinkMutation.isPending || groupLinkDraft.trim() === (order.line_group_url || '')} onClick={() => groupLinkMutation.mutate()} className="min-h-11 rounded-lg bg-violet-600 px-4 text-sm font-medium text-white disabled:opacity-50">{groupLinkMutation.isPending ? '儲存中…' : groupLinkDraft.trim() ? '儲存群組連結' : '移除群組連結'}</button><button type="button" disabled={groupLinkMutation.isPending} onClick={() => { setGroupLinkDraft(order.line_group_url || ''); setGroupLinkError('') }} className="min-h-11 rounded-lg border border-gray-300 px-4 text-sm text-gray-700 dark:border-gray-600 dark:text-gray-200">取消變更</button></div>
            <ClassGroupQRPanel orderId={order.id} url={order.line_group_qr_url || ''} />
          </section>}

          <section>
            <h3 className="mb-3 text-sm font-semibold text-gray-900 dark:text-white">訂單歸屬與歷程</h3>
            <div className="rounded-lg bg-gray-50 p-4 text-sm dark:bg-gray-700">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-gray-500 dark:text-gray-400">系統訂單編號</span>
                {order.order_number ? <div className="flex w-full items-center gap-2 sm:w-auto">
                  <input aria-label="系統訂單編號" readOnly value={order.order_number} onFocus={event => event.currentTarget.select()}
                    className="min-h-10 min-w-0 flex-1 rounded border border-gray-200 bg-white px-2 font-mono dark:border-gray-600 dark:bg-gray-800" />
                  <button type="button" aria-label="複製系統訂單編號" onClick={copySystemOrderNumber}
                    className="inline-flex min-h-10 shrink-0 items-center gap-1 rounded border border-gray-200 px-2 hover:bg-gray-100 dark:border-gray-600 dark:hover:bg-gray-600">
                    <Copy size={14} aria-hidden="true" />複製
                  </button>
                </div> : <span>未設定</span>}
              </div>
              {order.source_order_number && <div className="mt-2 flex justify-between gap-3"><span className="shrink-0 text-gray-500 dark:text-gray-400">原匯入訂單編號</span><span className="min-w-0 break-words text-right font-mono">{order.source_order_number}</span></div>}
              {orderDiscountCodes.length > 0 && <div className="mt-2 flex justify-between gap-3"><span className="shrink-0 text-gray-500 dark:text-gray-400">折扣碼</span><span className="min-w-0 break-words text-right font-mono">{orderDiscountCodes.join('、')}</span></div>}
              <div className="mt-2 flex justify-between gap-3"><span className="text-gray-500 dark:text-gray-400">校區</span><b className="text-right">{[order.campus_name, order.campus_code].filter(Boolean).join(' · ') || '未設定'}</b></div>
              <div className="mt-2 flex justify-between gap-3"><span className="shrink-0 text-gray-500 dark:text-gray-400">原始來源</span><span className="min-w-0 break-words text-right">{order.marketing_source || '未填寫'}{order.marketing_source_detail ? ` · ${order.marketing_source_detail}` : ''}</span></div>
              <OrderMarketingSource key={order.id}
                orderId={order.id} source={order.marketing_source_override ?? null}
                options={canEdit ? order.marketing_source_options : undefined} />
              {order.referral && hasAdminPermission(noticeAdmin?.user, 'referral_fees') &&
                <OrderReferrerPanel key={`referrer-${order.id}`} orderId={order.id} referral={order.referral} />}
              {!order.referral && order.referral_access_notice &&
                (noticeAdmin?.user?.is_superuser || (noticeAdmin?.user?.is_manager && noticeAdmin.user.role === 'hq_admin')) &&
                hasAdminPermission(noticeAdmin.user, 'order_view') &&
                !hasAdminPermission(noticeAdmin.user, 'referral_fees') &&
                <p role="status" className="mt-3 border-t border-gray-200 pt-3 text-sm text-amber-800 dark:border-gray-600 dark:text-amber-200">
                  {order.referral_access_notice}
                </p>}
            </div>
            <div className="mt-3 space-y-2">{order.revisions?.map(revision => <details key={revision.id} className="rounded-lg border border-gray-100 text-xs dark:border-gray-700">
              <summary className="min-h-11 cursor-pointer px-3 py-3 text-gray-900 dark:text-gray-100">
                <span className="ml-1 break-words">第 {revision.version} 版 · {revision.adjustment_details?.kind === 'waive_topup' ? '確認折讓／免補' : revision.adjustment_details?.kind === 'partial_cancel' ? '部分取消' : revision.snapshot?.test_override_reasons?.length ? '覆寫標記測試訂單' : (REVISION_LABEL[revision.change_type] || revision.change_type)}{revision.reason && <> · <OrderRevisionReason reason={revision.change_type === 'cancel' ? (CANCELLATION_REASON_LABEL[revision.reason] || revision.reason) : revision.reason} /></>}</span>
                <b className={`ml-2 inline-block ${revision.difference_amount > 0 ? 'text-red-600 dark:text-red-400' : revision.difference_amount < 0 ? 'text-emerald-600 dark:text-emerald-400' : ''}`}>{revision.difference_amount ? `${revision.difference_amount > 0 ? '+' : ''}NT$ ${revision.difference_amount.toLocaleString()}` : '無差額'}</b>
                {revision.created_by_name && <span className="mt-1 block text-gray-500 dark:text-gray-400">{revision.created_by_name} · {new Date(revision.created_at).toLocaleString('zh-TW', { timeZone: 'Asia/Taipei' })}</span>}
                {revision.adjustment_details && revision.adjustment_details.kind !== 'resort_negotiated_difference' && <span className="mt-1 block">{revision.adjustment_details.approved_by} · {new Date(revision.adjustment_details.approved_at).toLocaleString('zh-TW', {timeZone: 'Asia/Taipei'})}</span>}
                <span className="mt-1 block text-gray-500 dark:text-gray-400">點選查看當時課程內容</span>
              </summary>
              <div className="space-y-3 border-t border-gray-100 bg-gray-50 p-3 dark:border-gray-700 dark:bg-gray-800">
                <p className="text-gray-500 dark:text-gray-400">這是當時保存的資料，不代表目前訂單，也不會還原或修改訂單。</p>
                {revision.snapshot?.coach_substitution && <p className="whitespace-pre-wrap break-words">
                  {revision.snapshot.coach_substitution.original_designated_coach_name && <>
                    原指定教練：{revision.snapshot.coach_substitution.original_designated_coach_name}<br />
                  </>}
                  改派前教練：{revision.snapshot.coach_substitution.previous_coach_name} · 代班教練：{revision.snapshot.coach_substitution.replacement_coach_name}<br />
                  改派原因：{revision.snapshot.coach_substitution.reason}<br />
                  操作人：{revision.snapshot.coach_substitution.actor_name || `員工 #${revision.snapshot.coach_substitution.actor_id}`}
                </p>}
                {revision.snapshot?.original_equipment_coverages?.map(entry => <p key={entry.booking_id} className="whitespace-pre-wrap break-words">
                  原加購已含裝備協助 · 憑據：{entry.reference} · 核對原因：{entry.reason}
                </p>)}
                {revision.adjustment_details?.kind === 'waive_topup' && <p>
                  原應收 {formatPaymentValue(revision.adjustment_details.previous_total)} · 折讓 {formatPaymentValue(revision.adjustment_details.waived_amount)} · 新應收 {formatPaymentValue(revision.adjustment_details.new_total)} · 原實收 {formatPaymentValue(revision.adjustment_details.original_received, revision.adjustment_details.currency)} · 待收 {formatPaymentValue(revision.adjustment_details.remaining_due)}
                </p>}
                {revision.adjustment_details?.kind === 'partial_cancel' && <p>
                  取消組原應收 {formatPaymentValue(revision.adjustment_details.target_amount)} · 待退 {formatPaymentValue(revision.adjustment_details.native_refund_amount, revision.adjustment_details.currency)} · 保留課程應收 {formatPaymentValue(revision.adjustment_details.new_total)}{revision.adjustment_details.retained_cancellation_amount > 0 && ` · 取消組未退金額 ${formatPaymentValue(revision.adjustment_details.retained_cancellation_amount)}`}
                </p>}
                {revision.adjustment_details?.kind === 'resort_negotiated_difference' && <p className="whitespace-pre-wrap break-words">
                  系統預設差額 {formatPaymentValue(revision.adjustment_details.system_amount)} · 協商差額 {formatPaymentValue(revision.adjustment_details.amount)}
                  <br />協商原因：{revision.adjustment_details.reason}
                  <br />員工 #{revision.adjustment_details.actor_id} · {new Date(revision.adjustment_details.recorded_at).toLocaleString('zh-TW', {timeZone: 'Asia/Taipei'})}
                </p>}
                {!!revision.snapshot?.test_override_reasons?.length && (
                  <p>覆寫時的帳務阻擋項目：{revision.snapshot.test_override_reasons.map(({ label }) => label).join('、')}</p>
                )}
                {revision.snapshot?.reservations?.length ? revision.snapshot.reservations.map(item => <div key={item.id} className="space-y-1 break-words rounded border border-gray-200 bg-white p-3 text-gray-800 dark:border-gray-600 dark:bg-gray-700 dark:text-gray-100">
                  <p className="font-semibold">{item.resort_name || (item.resort_id ? `雪場（舊資料編號 ${item.resort_id}）` : '未設定雪場')} · {item.course_template_name || item.course_type_name || '舊版未保存課程名稱'}</p>
                  <p>教練：{item.coach_name || (item.coach_id ? `舊資料編號 ${item.coach_id}` : '未安排')} · {item.people ?? 0} 人</p>
                  <p>{item.status === 'cancelled' ? '已取消 · 原應收' : '當時應付'}：NT$ {(item.payable ?? 0).toLocaleString()}</p>
                  {item.bookings?.map(booking => <p key={booking.id}>{booking.date} · {booking.start_time}–{booking.end_time}</p>)}
                </div>) : <p className="text-gray-500 dark:text-gray-400">這筆舊紀錄沒有保存課程明細。</p>}
              </div>
            </details>)}</div>
            {canRefund && order.cancellation && <CancellationStatusPanel cancellation={order.cancellation} readOnly={readOnly} approvalBlocked={cancellationBlocked}
              activeGroupCount={order.reservations.filter(row => !['cancelled', 'deleted'].includes(row.status)).length} />}
          </section>

          {order.reservations.map((r, idx) => {
            const availableCoaches = r.candidate_status === 'error' ? [] : r.available_coaches ?? []
            const reservationStatusPill = getReservationPill(r)
            const isSchedulingFailed = r.status === 'auto_assignment_failed' || r.status === 'manual_assignment_needed'
            const isStudentSpecifiedCoach = r.is_preferred_coach
            const importDesignation = r.import_designation
            const canChangeCourse = canEdit && !['completed', 'cancelled', 'deleted'].includes(r.status) && !r.shared_course_class_id
            const canEditCourse = canChangeCourse && editing
            const substitution = r.split_coach_substitution
            const canSubstitute = canEditCourse && substitution?.allowed
            const substitutionIds = substitution?.reservation_ids ?? [r.id]
            const originalCoachId = importDesignation ? importDesignation.coach_id
              : substitution?.original_designated_coach_id ?? r.preferred_coach_id
            const currentCoachChoice = r.preferred_coach_id === null ? []
              : [{ id: r.preferred_coach_id, name: r.preferred_coach || '原指派教練', requires_confirmation: false }]
            const directCoachChoices = r.preferred_coach_id !== null && (canSubstitute || substitutionIds.length > 1)
              ? currentCoachChoice
              : availableCoaches
            const selectedCoachId = coachAssignments[r.id] ?? null
            const selectedCoachMissing = !!selectedCoachId && !directCoachChoices.some(coach => coach.id === selectedCoachId)
            const designationLabel = substitution?.is_substitute ? '代班教練' : '客人指定'
            const canComplete = canEdit && !editing && Date.parse(r.completion_available_at ?? '') <= completionNow
            return (
            <section key={r.id}>
              <h3 className="text-sm font-semibold text-gray-900 dark:text-white mb-3 flex items-center gap-2"><MapPin size={14} style={{ color: PRIMARY }} />課程 {order.reservations.length > 1 ? `#${idx + 1}` : ''}</h3>
              <div className="mb-3 flex flex-wrap items-center gap-2">
                <span className={`inline-flex items-center rounded-full px-2.5 py-1 text-xs font-medium ${reservationStatusPill.cls}`}>
                  {reservationStatusPill.label}
                </span>
                {r.completion_evidence_mode && <span className="text-xs text-gray-600 dark:text-gray-300">{completionEvidenceLabels[r.completion_evidence_mode]}</span>}
                {r.status === 'manually_assigned' && <span className="text-xs text-gray-600 dark:text-gray-300">保留現有教練，要重新安排請用修改排課</span>}
                {r.requires_support_confirmation && ['created', 'manual_assignment_needed'].includes(r.status) && <span data-testid="support-confirmation-badge" className="rounded-full bg-rose-100 px-2.5 py-1 text-xs font-medium text-rose-800 dark:bg-rose-900/40 dark:text-rose-100">
                  需支援教練確認（指派後客人才能付款）
                </span>}
                {r.scheduling_locked && <span className="rounded-full bg-amber-100 px-2.5 py-1 text-xs font-medium text-amber-900 dark:bg-amber-900/40 dark:text-amber-100">
                  已鎖定自動重排
                </span>}
                {canEdit && !editing && !r.shared_course_class_id && !['completed', 'cancelled', 'deleted'].includes(r.status) && (
                  <button type="button" disabled={schedulingLock.isPending}
                    onClick={() => schedulingLock.mutate({ reservationId: r.id, locked: !r.scheduling_locked })}
                    className="min-h-11 rounded-lg border border-gray-300 px-3 text-xs text-gray-700 hover:bg-gray-100 disabled:opacity-50 dark:border-gray-600 dark:text-gray-200 dark:hover:bg-gray-700">
                    {r.scheduling_locked ? '解除額外鎖定' : '加鎖，禁止自動重排'}
                  </button>
                )}
                {canEdit && !editing && order.reservations.length > 1 && !r.shared_course_class_id && !['completed', 'cancelled', 'deleted'].includes(r.status) && (
                  <button type="button" disabled={openGroupMerge.isPending || confirmGroupMerge.isPending}
                    onClick={() => openGroupMerge.mutate({ reservationId: r.id, label: `課程 #${idx + 1}` })}
                    className="min-h-11 rounded-lg border border-gray-300 px-3 text-xs text-gray-700 hover:bg-gray-100 disabled:opacity-50 dark:border-gray-600 dark:text-gray-200 dark:hover:bg-gray-700">
                    併入同組
                  </button>
                )}
                {canViewGroupMemberOrigins && !editing && <button type="button" disabled={openMemberOrigins.isPending}
                  onClick={() => openMemberOrigins.mutate(r.id)} className="min-h-11 rounded-lg border border-gray-300 px-3 text-xs text-gray-700 hover:bg-gray-100 disabled:opacity-50 dark:border-gray-600 dark:text-gray-200 dark:hover:bg-gray-700">逐堂來源</button>}
              </div>
              {canEdit && !editing && r.bookings.length > 1 && !r.shared_course_class_id && !['completed', 'cancelled', 'deleted'].includes(r.status) && (
                <button type="button" onClick={() => setGroupSplit({ reservation: r, label: `課程 #${idx + 1}` })}
                  className="mb-3 min-h-11 rounded-lg border border-gray-300 px-3 text-xs text-gray-700 hover:bg-gray-100 dark:border-gray-600 dark:text-gray-200 dark:hover:bg-gray-700">
                  拆組／代班
                </button>
              )}
              {r.shared_course_class_id && <p className="mb-3 rounded-lg border border-violet-200 bg-violet-50 p-3 text-sm leading-6 text-violet-900 dark:border-violet-700 dark:bg-violet-900/20 dark:text-violet-100">
                跨訂單團體班（{r.shared_class_status === 'ready' ? '已成班' : r.shared_class_status === 'collecting' ? '湊班中' : '已取消'}）：時段與教練需整班調整，不能只修改這張訂單。{r.shared_class_status === 'collecting' ? '成班後才能確認付款。' : '付款狀態可依這張訂單單獨編輯。'}
              </p>}
              <div className="bg-gray-50 dark:bg-gray-700 rounded-lg p-4 space-y-2 text-sm">
                <div className="flex justify-between"><span className="text-gray-500">雪場</span><span className="text-gray-900 dark:text-white">{r.resort}</span></div>
                <div className="flex justify-between"><span className="text-gray-500">課程類型</span><span className="text-gray-900 dark:text-white">{r.course_type}</span></div>
                <OrderCourseCategory name={r.course_category_name} />
                <div className="flex justify-between"><span className="text-gray-500">能力等級</span><span className="text-gray-900 dark:text-white">{formatAbilityLevel(r.ability_level)}</span></div>
                <div className="flex justify-between items-center">
                  <span className="text-gray-500">教練</span>
                  {canEditCourse && isStudentSpecifiedCoach ? (
                    <div className="text-right">
                      <div className="flex flex-wrap items-center justify-end gap-2">
                        <span className="text-gray-900 dark:text-white">{r.preferred_coach || '尚未排定'}</span>
                        {(isStudentSpecifiedCoach || substitution?.is_substitute) &&
                          <span className="rounded-full bg-amber-100 px-2 py-0.5 text-[11px] font-medium text-amber-700 dark:bg-amber-900/40 dark:text-amber-200">
                            {designationLabel}
                          </span>}
                      </div>
                      {!canSubstitute && <p className="mt-1 text-[11px] text-gray-500 dark:text-gray-400">
                        {substitution?.reason || '此處無法更換客人指定的教練'}
                      </p>}
                    </div>
                  ) : canEditCourse ? (
                    <select
                      aria-label={`第 ${idx + 1} 組課程教練`}
                      value={coachAssignments[r.id] ?? ''}
                      onChange={(e) => setCoachAssignments((p) => ({
                        ...p,
                        [r.id]: e.target.value ? Number(e.target.value) : null,
                      }))}
                      className="min-h-11 max-w-[70%] px-2 py-1 bg-white dark:bg-gray-800 border border-gray-200 dark:border-gray-600 rounded text-sm text-gray-900 dark:text-white focus:outline-none focus:ring-2 focus:ring-[#8b5cf6]/30"
                    >
                      <option value="">不指定（等待排課）</option>
                      {selectedCoachMissing && (
                        <option value={selectedCoachId} disabled>
                          {selectedCoachId === r.preferred_coach_id
                            ? `${r.preferred_coach || '原指派教練'}（${r.candidate_status === 'error' ? '目前指派' : '目前不在可排清單'}）`
                            : '所選教練已不可排，請重新選擇'}
                        </option>
                      )}
                      {directCoachChoices.map((coach) => (
                        <option key={coach.id} value={coach.id}>
                          {coach.name}{coach.requires_confirmation ? '（需確認）' : ''}
                        </option>
                      ))}
                    </select>
                  ) : (
                    <div className="flex flex-wrap items-center justify-end gap-2">
                      <span className="text-gray-900 dark:text-white">{r.preferred_coach || (isStudentSpecifiedCoach ? '尚未排定' : '不指定')}</span>
                      {(isStudentSpecifiedCoach || substitution?.is_substitute) && (
                        <span className="rounded-full bg-amber-100 px-2 py-0.5 text-[11px] font-medium text-amber-700 dark:bg-amber-900/40 dark:text-amber-200">
                          {designationLabel}
                        </span>
                      )}
                    </div>
                  )}
                </div>
                {substitution?.is_substitute && substitution.original_designated_coach_name && (
                  <div className="flex justify-between">
                    <span className="text-gray-500">客人指定</span>
                    <span className="text-gray-900 dark:text-white">{substitution.original_designated_coach_name}</span>
                  </div>
                )}
                {r.customer_notice_waiting && <p role="status" className="rounded bg-amber-50 px-3 py-2 text-xs text-amber-900 dark:bg-amber-950 dark:text-amber-200">
                  客人通知還沒寄。等教練確認後才寄。
                </p>}
                {canSubstitute && substitutionIds[0] === r.id && <SplitCoachSubstitution key={r.preferred_coach_id} reservation={r}
                  reservations={order.reservations.filter(row => substitutionIds.includes(row.id))}
                  busy={substitutionMutation.isPending || saveMutation.isPending} hasOtherEdits={hasOrderChanges}
                  onConfirm={(coachId, reason, notices) => substitutionMutation.mutate({
                    reservations: order.reservations.filter(row => substitutionIds.includes(row.id)), coachId, reason, notices,
                  })}/>}
                {canSubstitute && substitutionIds[0] !== r.id &&
                  <p className="text-xs text-gray-500 dark:text-gray-400">這組和同日課程一起改派。</p>}
                {canEditCourse && !isStudentSpecifiedCoach && substitutionIds.length > 1 && !canSubstitute && substitution?.reason &&
                  <p role="status" className="text-xs text-gray-500 dark:text-gray-400">{substitution.reason}</p>}
                {canChangeCourse && isStudentSpecifiedCoach && !substitution && <p className="rounded bg-amber-50 px-3 py-2 text-xs leading-relaxed text-amber-900 dark:bg-amber-950 dark:text-amber-200">
                  {editing && '先結束排課編輯。'}到「修改課程／人數與差額」，將「客人是否指定教練？」改成「不指定」，填寫原因，預覽後儲存。要改派已談妥的教練，儲存後到「修改排課」選人。客人若要指定新教練，可直接在改課視窗改選。
                </p>}
                {canEditCourse && (!isStudentSpecifiedCoach || canSubstitute) && <OrderCoachAvailability reservation={r} />}
                <div className="flex justify-between"><span className="text-gray-500">語言</span><span className="text-gray-900 dark:text-white">{LANGUAGE_LABEL[r.language] || r.language || '未填寫'}</span></div>
                {r.equipment_assistance_time_label && (
                  <div className="flex justify-between"><span className="text-gray-500">裝備協助時段</span><span className="text-gray-900 dark:text-white">{r.equipment_assistance_time_label}</span></div>
                )}
                <div className="flex justify-between"><span className="text-gray-500">人數</span><span className="text-gray-900 dark:text-white">{r.number_of_people} 人</span></div>
              </div>

              {importDesignation && (
                <div className="mt-3 space-y-2 rounded-lg bg-amber-50 p-3 text-sm text-amber-900 dark:bg-amber-900/25 dark:text-amber-100">
                  <p className="font-medium">原指定教練　{importDesignation.coach_name || '教練資料已無法取得'}</p>
                  <ul className="space-y-1">
                    {r.bookings.map((booking) => (
                      <li key={booking.id}>{booking.date} {formatTime(booking.start_time)}–{formatTime(booking.end_time)}　匯入時原因：{importDesignation.reasons[booking.id]}</li>
                    ))}
                  </ul>
                  {canEdit && <p className="text-xs">如需更換教練，請使用「修改課程／人數與差額」。</p>}
                </div>
              )}

              {isSchedulingFailed && (
                <div className="mt-3 rounded-lg border border-red-200 bg-red-50 p-3 text-xs leading-5 text-red-700 dark:border-red-900/60 dark:bg-red-900/20 dark:text-red-300">
                  {order.payment_status === 'paid'
                    ? '這筆訂單已付款，但課程尚未排課成功。請由行政重新指派可用教練，原付款紀錄保留，不需重複付款。'
                    : '這筆課程尚未排課成功。請先由行政確認可用教練與訂單付款狀態，再安排排課或調整日期。'}
                  {r.designated_coach_check && <DesignatedCoachCheck check={r.designated_coach_check} />}
                  {canEdit && !editing && r.can_restore_designated_coach && typeof originalCoachId === 'number' && (
                    <button type="button" disabled={restoreDesignatedCoach.isPending}
                      className="mt-2 min-h-11 rounded-lg border border-current px-3 font-medium hover:bg-red-100 disabled:opacity-50 dark:hover:bg-red-900/30"
                      onClick={() => restoreDesignatedCoach.mutate({ reservationId: r.id, coachId: originalCoachId })}>
                      指回原指定教練
                    </button>
                  )}
                  {restoreDesignatedCoach.isError && restoreDesignatedCoach.variables?.reservationId === r.id && (
                    <p role="alert" className="mt-2 font-medium">{getOrderResponseMessage(restoreDesignatedCoach.error) || '指派失敗，請重新核對。'}</p>
                  )}
                </div>
              )}
              {r.status === 'manually_assigned' && <p className="mt-3 rounded-lg bg-violet-50 p-3 text-sm leading-6 text-violet-800 dark:bg-violet-900/20 dark:text-violet-200">人工排定會保留現有教練。其他訂單自動排課時也會保留這個安排。要重新安排，請用這張訂單的「修改排課」。</p>}

              {canComplete && <div className="mt-3 rounded-lg border border-violet-200 bg-violet-50 p-3 text-sm text-violet-900 dark:border-violet-700 dark:bg-violet-900/20 dark:text-violet-100">
                <p>課程都已結束。確認實際授課完成後，才會納入已完成授課統計與薪資，並建立學員評量。</p>
                {confirmCompletionId === r.id ? <div className="mt-3 flex flex-wrap gap-2">
                  <button onClick={() => setConfirmCompletionId(null)} disabled={completeCourse.isPending} className="min-h-11 rounded-lg border border-violet-300 px-3 py-2 text-sm disabled:opacity-40">返回</button>
                  <button onClick={() => completeCourse.mutate(r.id)} disabled={completeCourse.isPending} className="min-h-11 rounded-lg bg-violet-600 px-3 py-2 text-sm font-semibold text-white disabled:opacity-40">{completeCourse.isPending ? '處理中…' : '確認已授課完成'}</button>
                </div> : <button onClick={() => setConfirmCompletionId(r.id)} className="mt-3 min-h-11 rounded-lg bg-violet-600 px-3 py-2 text-sm font-semibold text-white">標記課程完成</button>}
              </div>}
              {r.status === 'completed' && <p className="mt-3 rounded-lg bg-emerald-50 p-3 text-sm text-emerald-800 dark:bg-emerald-900/20 dark:text-emerald-200">已確認完課；時段與教練已鎖定，評量可在「學習評量」查看，教練時數可在「薪資結算」計算。</p>}
              {canCorrectCompletedResort(canEdit && !editing, r.status, r.shared_course_class_id) && (
                <CompletedResortCorrection orderId={order.id} reservationId={r.id} resortName={r.resort} />
              )}

              {r.bookings.length > 0 && (
                <div className="mt-3">
                  <h4 className="text-xs font-medium text-gray-500 dark:text-gray-400 mb-2 flex items-center gap-1"><Calendar size={12} />課程時段</h4>
                  <div className="space-y-2">
                    {r.bookings.map((b) => {
                      const lessonNote = order.import_lesson_notes?.[b.id]
                      return (
                        <div key={b.id} className="flex flex-col gap-3 p-3 bg-gray-50 dark:bg-gray-700 rounded-lg text-sm md:flex-row md:items-center">
                          <Calendar size={16} className="text-gray-400" />
                          <span className="font-medium text-gray-900 dark:text-white">{b.date}</span>
                          <span className="text-gray-500 dark:text-gray-300">{formatTime(b.start_time)} - {formatTime(b.end_time)}</span>
                          {canEditCourse && <span className="text-xs text-purple-700 dark:text-purple-300">改日期或時段請先取消本次編輯，再使用「修改課程／人數與差額」。</span>}
                          <span className="text-xs text-gray-500 md:ml-auto">{b.course_name}</span>
                          {r.completion_evidence_mode !== undefined && hasAdminPermission(noticeAdmin?.user, 'evaluations') &&
                            <Link className="inline-flex min-h-11 items-center font-medium text-violet-700 hover:underline dark:text-violet-300"
                              to={`/snowland/console/evaluations?booking=${b.id}`}>本堂教學與評量</Link>}
                          {lessonNote && <span className="whitespace-pre-wrap break-words text-gray-700 dark:text-gray-200">堂次備註 · {lessonNote}</span>}
                        </div>
                      )
                    })}
                  </div>
                </div>
              )}
            </section>
          )})}

          <section>
            <h3 className="text-sm font-semibold text-gray-900 dark:text-white mb-3 flex items-center gap-2"><CreditCard size={14} style={{ color: PRIMARY }} />付款資訊</h3>
            <OrderCurrencySummary settlement={receiptSettlement} receivedSettlement={order.received_settlement} confirmationRequired={editing&&requiresJpyReceipt} confirmed={jpyReceiptConfirmed} onConfirmChange={setJpyReceiptConfirmed} busy={saveMutation.isPending} />
            <div className="bg-gray-50 dark:bg-gray-700 rounded-lg p-4 space-y-2 text-sm">
              <div className="flex justify-between items-center">
                <span className="text-gray-500">付款狀態</span>
                {canReconcile && editing && !sharedPaymentHeld ? (
                  <select
                    aria-label="訂單付款狀態"
                    value={rejectTransfer ? 'reject-transfer' : paymentStatus}
                    onChange={(e) => {
                      const reject = e.target.value === 'reject-transfer'
                      setJpyReceiptConfirmed(false)
                      setRejectTransfer(reject)
                      setPaymentStatus(reject ? 'unpaid' : e.target.value as PaymentStatus)
                    }}
                    className="px-2 py-1 bg-white dark:bg-gray-800 border border-gray-200 dark:border-gray-600 rounded text-sm text-gray-900 dark:text-white focus:outline-none focus:ring-2 focus:ring-[#8b5cf6]/30"
                  >
                    {Object.entries(PAYMENT_LABEL).filter(([key]) => key !== 'refunded' || mayRefund || paymentStatus === key).map(([k, v]) => (
                      <option key={k} value={k}>{v.label}</option>
                    ))}
                    {canRejectTransfer && <option value="reject-transfer">駁回匯款回報（恢復未付款）</option>}
                  </select>
                ) : (
                  <span className={`px-2.5 py-0.5 text-xs font-medium rounded-full ${paymentPill.cls}`}>{paymentPill.label}</span>
                )}
              </div>
              {editing && hasPaymentChanges && paymentStatus === 'paid' && order.expired_course_recovery && (
                <p role="status">這張訂單的課程已逾期取消。儲存付款後，請另行預覽並確認復原課程。</p>
              )}
              {rejectTransfer && <p role="status">儲存後，若付款已逾期，排程可取消訂單並釋出時段。</p>}
              {canReconcile && !editing && !sharedPaymentHeld && Boolean(order.older_unrejected_transfer_reports?.length) && (
                <div className="space-y-2">
                  <p className="font-medium">較早的匯款回報</p>
                  <ul className="space-y-2">
                    {order.older_unrejected_transfer_reports?.map((report) => (
                      <li key={report.id} className="flex flex-wrap items-center justify-between gap-2">
                        <span>{taipeiDate.format(new Date(report.created_at))} · 付款紀錄 #{report.id} · 末五碼 {report.bank_account}</span>
                        <button
                          type="button"
                          aria-label={`駁回付款紀錄 #${report.id} 的匯款回報`}
                          disabled={rejectOlderReport.isPending}
                          onClick={() => rejectOlderReport.mutate(report.id)}
                          className="min-h-11 rounded border border-gray-300 px-2 py-1 text-sm text-gray-900 disabled:opacity-50 dark:border-gray-500 dark:text-white"
                        >
                          駁回回報
                        </button>
                      </li>
                    ))}
                  </ul>
                </div>
              )}
              {canEnterPostingDate ? (
                <div className="space-y-1">
                  <label className="flex flex-wrap items-center justify-between gap-2 text-gray-500 dark:text-gray-300">
                    <span>入帳日期{postingDateRequired && '（必填）'}</span>
                    <input
                      type="date"
                      value={bankPostedDate}
                      max={todayInTaipei}
                      required={postingDateRequired}
                      disabled={saveMutation.isPending}
                      aria-invalid={Boolean(postingDateError)}
                      aria-describedby="order-bank-posted-date-help"
                      onChange={event => setBankPostedDate(event.target.value)}
                      className="min-h-11 rounded border border-gray-200 bg-white px-2 text-gray-900 dark:border-gray-600 dark:bg-gray-800 dark:text-white"
                    />
                  </label>
                  <p id="order-bank-posted-date-help" className="text-xs text-gray-500 dark:text-gray-300">請填寫銀行紀錄上的實際入帳日。</p>
                  {postingDateError && <p role="alert" className="text-xs text-red-700 dark:text-red-300">{postingDateError}</p>}
                </div>
              ) : (
                <div className="flex justify-between"><span className="text-gray-500">入帳日期</span><span>{order.bank_posted_date}</span></div>
              )}
              <div className="flex justify-between"><span className="text-gray-500">付款方式</span><span className="text-gray-900 dark:text-white">{PAYMENT_METHOD_LABEL[order.payment_method] || order.payment_method || '未設定'}</span></div>
              {order.payment_method === 'TT' && (
                <div className="flex justify-between">
                  <span className="text-gray-500">匯款後五碼</span>
                  <span className="font-mono text-gray-900 dark:text-white">{order.bank_account || '未填寫'}</span>
                </div>
              )}

              <div className="flex justify-between pt-2 border-t border-gray-200 dark:border-gray-600">
                <span className="font-medium text-gray-900 dark:text-white">總金額</span>
                <span className="text-lg font-bold" style={{ color: PRIMARY }}>NT$ {(order.total_fee || 0).toLocaleString()}</span>
              </div>
              {canEdit && !order.is_test && !editing && <PaymentRecipientNamePanel key={`${currentClientCode()}:${order.id}`} orderId={order.id} />}
              {canEdit && !order.is_test && !editing && paymentStatus === 'unpaid' && <OrderCardPaymentPanel key={`${currentClientCode()}:${order.id}`} orderId={order.id} />}
              {canReconcile && !editing && !sharedPaymentHeld && order.user === null && ['unpaid', 'pending'].includes(paymentStatus) && (
                <div className="border-t border-gray-200 pt-3 dark:border-gray-600">
                  <button type="button" onClick={() => paymentLinkMutation.mutate()} disabled={paymentLinkMutation.isPending} className="inline-flex min-h-10 items-center gap-2 rounded-lg border border-violet-300 bg-white px-3 py-2 font-medium text-violet-700 hover:bg-violet-50 disabled:opacity-50 dark:border-violet-600 dark:bg-gray-800 dark:text-violet-300 dark:hover:bg-gray-700">
                    {paymentLinkMutation.isPending ? <Loader2 size={15} className="animate-spin" /> : <Link2 size={15} />}
                    產生訪客付款連結
                  </button>
                  {paymentLink && <div className="mt-3">
                    <label className="block text-xs font-medium text-gray-700 dark:text-gray-200">新付款連結（點一下可全選）
                      <input aria-label="新付款連結" type="text" readOnly value={paymentLink} onFocus={event => event.currentTarget.select()} className="mt-1 w-full rounded-lg border border-gray-300 bg-white px-3 py-2 font-mono text-xs text-gray-900 dark:border-gray-600 dark:bg-gray-900 dark:text-white" />
                    </label>
                    <button type="button" onClick={copyPaymentLink} className="mt-2 min-h-10 rounded-lg bg-violet-600 px-4 py-2 font-medium text-white hover:bg-violet-700">複製連結</button>
                  </div>}
                  <p className="mt-2 text-xs text-gray-500 dark:text-gray-400">舊連結失效時，可在這裡重新產生；只傳給此訂單的客人，不要公開張貼。</p>
                </div>
              )}
            </div>
          </section>

          {order.original_ordered_at && <div className="text-center text-sm font-medium text-gray-700 dark:text-gray-200" data-testid="original-ordered-at">原始訂購日期：{formatCreatedAt(order.original_ordered_at)}</div>}
          <div className="text-xs text-gray-500 text-center">建立於 {formatCreatedAt(order.created_at)}</div>
        </div>

        <div className="flex flex-wrap items-center justify-end gap-3 px-6 py-4 border-t border-gray-200 dark:border-gray-700 bg-gray-50 dark:bg-gray-900">
          {editing && !readOnly ? (
            <>
              {saveMutation.isError && <p role="alert" className="w-full break-words rounded-lg bg-red-50 p-3 text-sm text-red-700 dark:bg-red-950 dark:text-red-200">尚未儲存：{getOrderResponseMessage(saveMutation.error) || '更新失敗，請重新核對後再試。'}</p>}
              <p role={invalidBooking ? 'alert' : undefined} className={`w-full text-sm ${invalidBooking ? 'text-red-600 dark:text-red-400' : 'text-gray-500 dark:text-gray-400'}`}>
                {invalidBooking ? '課程結束時間須晚於開始時間，請檢查日期與時段。' : !hasOrderChanges ? canScheduleUnassigned ? '有尚未安排教練的課程，可直接按「儲存並 AI 排課」；不必先改資料。' : '尚未修改任何資料。' : '請確認課程、教練與付款狀態後再儲存。'}
              </p>
              {canEdit && <p className="w-full text-xs leading-6 text-gray-500 dark:text-gray-400">改成「不指定」後，只儲存會移除教練並等待排課，不會在背景立即重排；要立即安排請按「儲存並 AI 排課」。未修改的已排課程會保留。</p>}
              <button
                onClick={() => { resetOrderEdits(); setEditing(false) }}
                disabled={saveMutation.isPending || substitutionMutation.isPending}
                className="min-h-11 px-4 py-2 bg-white dark:bg-gray-700 border border-gray-300 dark:border-gray-600 text-sm font-medium text-gray-700 dark:text-gray-300 rounded-lg hover:bg-gray-50 dark:hover:bg-gray-600 disabled:opacity-50"
              >
                取消
              </button>
              <button
                onClick={() => saveMutation.mutate('save')}
                disabled={saveMutation.isPending || substitutionMutation.isPending || !hasOrderChanges || Boolean(invalidBooking) || Boolean(postingDateError) || (requiresJpyReceipt&&!jpyReceiptConfirmed)}
                className="min-h-11 px-4 py-2 bg-white dark:bg-gray-700 border border-[#8b5cf6] text-sm font-medium rounded-lg hover:bg-[#8b5cf6]/5 disabled:opacity-50 flex items-center gap-2"
                style={{ color: PRIMARY }}
              >
                {saveMutation.isPending && <Loader2 size={14} className="animate-spin" />}
                <Save size={14} />只儲存
              </button>
              {canEdit && <button
                onClick={() => saveMutation.mutate('schedule')}
                disabled={saveMutation.isPending || substitutionMutation.isPending || (!hasOrderChanges && !canScheduleUnassigned) || Boolean(invalidBooking) || Boolean(postingDateError) || (requiresJpyReceipt&&!jpyReceiptConfirmed)}
                className="min-h-11 px-4 py-2 text-white text-sm font-medium rounded-lg hover:opacity-90 disabled:opacity-50 flex items-center gap-2"
                style={{ backgroundColor: PRIMARY }}
              >
                {saveMutation.isPending && <Loader2 size={14} className="animate-spin" />}
                <Zap size={14} />儲存並 AI 排課
              </button>}
            </>
          ) : (
            <button onClick={onClose} className="px-4 py-2 bg-white dark:bg-gray-700 border border-gray-300 dark:border-gray-600 text-sm font-medium text-gray-700 dark:text-gray-300 rounded-lg hover:bg-gray-50 dark:hover:bg-gray-600">關閉</button>
          )}
        </div>
      </div>

      {testOverrideOpen && order.can_mark_test && testStatusError?.canOverride && !!testStatusError.reasons?.length && (
        <OrderTestOverrideDialog reasons={testStatusError.reasons} initialReason={testReason ?? ''} busy={testStatusMutation.isPending}
          onClose={() => setTestOverrideOpen(false)}
          onConfirm={(reason, acknowledgedReasons) => testStatusMutation.mutate({ reason, acknowledgedReasons })} />
      )}
      {singleReschedule.dialog}
      {groupSplit && <GroupSplitDialog orderId={order.id} reservation={groupSplit.reservation} label={groupSplit.label}
        onClose={() => setGroupSplit(null)} onConfirmed={result => {
          setGroupSplit(null)
          notify.success(`已拆組：原組 #${result.source_reservation_id}，${result.restored_original_group ? '還原原組' : '新組'} #${result.new_reservation_id}。請手動重新開啟訂單。`)
          onClose()
        }} />}
      {groupMerge && <GroupMergeDialog sourceLabel={groupMerge.label} sourceId={groupMerge.sourceId} reservations={order.reservations} targets={groupMerge.targets} busy={confirmGroupMerge.isPending || previewMemberReconcile.isPending || confirmMemberReconcile.isPending}
        error={groupMerge.error} onClose={() => setGroupMerge(null)}
        onClearError={() => setGroupMerge(current => current && { ...current, preview: undefined, error: '' })}
        reconcilePreview={groupMerge.preview}
        onPreviewReconcile={targetId => {
          setGroupMerge(current => current && { ...current, preview: undefined, error: '' })
          previewMemberReconcile.mutate({ sourceId: groupMerge.sourceId, targetId })
        }}
        onConfirmReconcile={(preview, pairs) => confirmMemberReconcile.mutate({ sourceId: groupMerge.sourceId, preview, pairs })}
        onConfirm={(targetId, mode) => confirmGroupMerge.mutate({ sourceId: groupMerge.sourceId, targetId, mode })} />}
      {groupMemberOrigins && <GroupMemberOriginsDialog rows={groupMemberOrigins} onClose={() => setGroupMemberOrigins(null)} />}
      {amending && <OrderAmendmentDialog orderId={order.id} onClose={() => setAmending(false)} paymentsHref={paymentsHref}
        canNegotiate={canEdit && mayReconcile} />}
      {/* Email Modal */}
      {cancelOpen && <div className="fixed inset-0 z-[60] flex items-center justify-center bg-black/50 p-4 animate-fadeIn">
<div ref={node=>{cancelDialog.current=node}} role="dialog" aria-modal="true" aria-label={cancellationLabel} aria-busy={cancelMutation.isPending} tabIndex={-1} className="flex max-h-[90dvh] w-full max-w-md flex-col overflow-hidden rounded-2xl bg-white shadow-xl outline-none dark:bg-gray-800">
<div className="flex items-center justify-between px-6 py-4 text-white" style={{ background: `linear-gradient(135deg, ${PRIMARY} 0%, #7c3aed 100%)` }}>
<div>
<h3 className="text-lg font-semibold">{cancellationLabel}</h3>
<p className="mt-0.5 text-xs text-white/80">{order.sn}</p>
</div>
<button disabled={cancelMutation.isPending} onClick={() => setCancelOpen(false)} aria-label="關閉" className="min-h-11 min-w-11 rounded-lg p-1 text-white/80 hover:bg-white/10 hover:text-white disabled:opacity-40">
<X size={18} />
</button>
</div>
<div className="space-y-4 overflow-y-auto p-6">
<p className="text-sm">{directCancellation ? '確認後會立即釋出教練時段，並取消' : '核准後將取消'}此訂單的 {activeGroupCount} 組有效課程。</p>
{refundCancellation && refundPreview && <div className="rounded-lg border border-violet-200 bg-violet-50 p-4 text-sm text-violet-800 dark:border-violet-800 dark:bg-violet-900/20 dark:text-violet-300">
<b className="text-lg">{refundPreview.requires_cash_review?'退款金額待核對實收款':`預計退款 ${refundLabel}`}</b>
{refundPreview.settlement&&<p className="mt-2 text-xs leading-6">沿用訂單匯率1 TWD＝{refundPreview.settlement.rate} {refundPreview.settlement.currency}；台幣退款基準 {displayedRefund===null?'待核對':`NT$ ${displayedRefund.toLocaleString()}`}。退款以原幣金額為準。</p>}
<p className="mt-1">{refundPreview.has_settled_resort_negotiations
  ? '訂單有已結清的協商差額。請先建立取消申請，再核對原款、已收補款與已退款。'
  : refundPreview.requires_cash_review ? '訂單有未結清差額。先建立取消申請，再核對原款、已收補款與已退款；不會自動算入尚未收款的補款。' : refundChoice === 'manual' ? '特殊金額，請在補充說明記錄原因' : `距課程 ${refundPreview.days_before} 天 · 退 ${selectedRule?.refund_percent ?? refundPreview.refund_percent}% · 再扣原價的 ${refundPreview.handling_fee_percent}% 手續費`}</p>
</div>}
{cancelMutation.isError&&<p role="alert" className="mb-3 text-sm text-red-700 dark:text-red-300">{(cancelMutation.error as any)?.response?.data?.msg||'取消訂單失敗，請重新確認後再操作。'}</p>}
{refundCancellation && <div>
<label className="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">退款方案</label>
<select aria-label="退款方案" disabled={cancelMutation.isPending||refundPreview?.requires_cash_review} className="min-h-11 w-full rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 text-sm text-gray-900 dark:border-gray-600 dark:bg-gray-700 dark:text-white" value={refundChoice} onChange={e => setRefundChoice(e.target.value)}>
<option value="auto">{refundPreview?.requires_cash_review?'待核對實收款（建立後人工確認）':'依上課日期自動計算'}</option>{refundPreview?.available_rules.map(rule => <option key={rule.days_before} value={`rule:${rule.days_before}`}>課前至少 {rule.days_before} 天：退 {rule.refund_percent}%</option>)}<option value="manual">特殊情況：手動輸入金額</option>
</select>{!refundPreview?.requires_cash_review && refundChoice === 'manual' && <label className="mt-2 block text-sm text-gray-700 dark:text-gray-300">{refundPreview?.settlement?'台幣計價基準退款金額':'退款金額'}（不可超過 NT$ {refundPreview?.original_amount.toLocaleString() ?? '—'}）<input aria-label="手動退款金額" type="number" min="0" max={refundPreview?.original_amount} step="1" className="mt-1 min-h-11 w-full rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 dark:border-gray-600 dark:bg-gray-700 dark:text-white" value={manualRefund} onChange={e => setManualRefund(e.target.value)} />
</label>}</div>}
<div>
<label className="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">取消原因</label>
<select className="w-full rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 text-sm text-gray-900 outline-none focus:ring-2 focus:ring-violet-300 dark:border-gray-600 dark:bg-gray-700 dark:text-white" value={cancelForm.reason} onChange={e => setCancelForm({ ...cancelForm, reason: e.target.value })}>
<option value="schedule">行程變更</option>
<option value="health">健康因素</option>
<option value="weather">天候因素</option>
<option value="duplicate">重複訂單</option>
<option value="other">其他</option>
</select>
</div>
<div>
<label className="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">補充說明</label>
<textarea className="w-full resize-none rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 text-sm text-gray-900 outline-none focus:ring-2 focus:ring-violet-300 dark:border-gray-600 dark:bg-gray-700 dark:text-white" rows={3} placeholder="請說明取消原因" value={cancelForm.reason_note} onChange={e => setCancelForm({ ...cancelForm, reason_note: e.target.value })} />
</div>{requiresRefundBank && <div className="space-y-3 rounded-lg border border-gray-200 p-4 dark:border-gray-700">
<p className="text-sm font-semibold text-gray-900 dark:text-white">退款帳戶</p>
<input aria-label="退款銀行" disabled={cancelMutation.isPending} maxLength={100} className="min-h-11 w-full rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 text-sm text-gray-900 dark:border-gray-600 dark:bg-gray-700 dark:text-white" placeholder="退款銀行" value={cancelForm.bank_name} onChange={e => setCancelForm({ ...cancelForm, bank_name: e.target.value })} />
<input aria-label="退款帳號" disabled={cancelMutation.isPending} maxLength={100} className="min-h-11 w-full rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 text-sm text-gray-900 dark:border-gray-600 dark:bg-gray-700 dark:text-white" placeholder="退款帳號" value={cancelForm.account_number} onChange={e => setCancelForm({ ...cancelForm, account_number: e.target.value })} />
<input aria-label="退款戶名" disabled={cancelMutation.isPending} maxLength={100} className="min-h-11 w-full rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 text-sm text-gray-900 dark:border-gray-600 dark:bg-gray-700 dark:text-white" placeholder="退款戶名" value={cancelForm.account_holder} onChange={e => setCancelForm({ ...cancelForm, account_holder: e.target.value })} />
{refundPreview?.settlement&&<label className="block text-sm text-gray-700 dark:text-gray-300">海外退款資料（選填）<textarea disabled={cancelMutation.isPending} maxLength={1000} value={cancelForm.overseas_details} onChange={e=>setCancelForm({...cancelForm,overseas_details:e.target.value})} className="mt-1 min-h-24 w-full rounded-lg border border-gray-200 bg-gray-50 p-3 text-gray-900 dark:border-gray-600 dark:bg-gray-700 dark:text-white"/></label>}
</div>}</div>
<div className="flex justify-end gap-3 border-t border-gray-200 px-6 py-4 dark:border-gray-700">
<button disabled={cancelMutation.isPending} onClick={() => setCancelOpen(false)} className="min-h-11 rounded-lg border border-gray-300 bg-white px-4 py-2 text-sm font-medium text-gray-700 hover:bg-gray-50 dark:border-gray-600 dark:bg-gray-700 dark:text-gray-300 dark:hover:bg-gray-600">返回</button>
<button onClick={() => cancelMutation.mutate()} disabled={
  cancelMutation.isPending || cancellationBlocked || !(directCancellation || refundCancellation)
  || (refundCancellation && !refundPreview?.requires_cash_review && (
    (!!refundPreview?.settlement && nativeRefund === null) || (refundChoice === 'manual' && !manualRefundValid)
  ))
  || (requiresRefundBank && ![cancelForm.bank_name, cancelForm.account_number, cancelForm.account_holder].every(value => value.trim()))
} className="inline-flex min-h-11 items-center gap-2 rounded-lg bg-red-600 px-4 py-2 text-sm font-medium text-white hover:bg-red-700 disabled:opacity-50">{cancelMutation.isPending && <Loader2 size={14} className="animate-spin" />}{directCancellation ? '確認取消訂單' : '確認建立取消申請'}</button>
</div>
</div>
</div>}
      {composingNotice && <ManualNotificationComposer initialTarget={{ kind: 'order', id: order.id, label: order.sn }} onClose={() => setComposingNotice(false)} />}
      {emailOpen && (
        <div className="fixed inset-0 z-[60] flex items-center justify-center p-4 bg-black/50 animate-fadeIn">
          <div ref={emailDialogRef} role="dialog" aria-modal="true" aria-label="寄信給訂單聯絡人" className="flex max-h-[calc(100dvh-32px)] w-full max-w-md flex-col overflow-hidden rounded-2xl bg-white shadow-xl dark:bg-gray-800" onKeyDown={event => {
            if (event.key === 'Escape' && !emailMutation.isPending) { setEmailOpen(false); return }
            if (event.key !== 'Tab') return
            const items = Array.from(event.currentTarget.querySelectorAll<HTMLElement>('button:not(:disabled), input:not(:disabled), textarea:not(:disabled)'))
            if (!items.length) { event.preventDefault(); return }
            const first = items[0], last = items[items.length - 1]
            if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus() }
            else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus() }
          }}>
            <div className="rounded-t-2xl px-6 py-4 text-white" style={{ background: `linear-gradient(135deg, ${PRIMARY} 0%, #7c3aed 100%)` }}>
              <h3 className="text-lg font-semibold">寄信給訂單聯絡人</h3>
              <p className="text-xs text-white/80 mt-0.5">{order.sn}</p>
            </div>
            <div className="overflow-y-auto p-6 space-y-4">
              {emailMode?.local_test && <p role="status" className="rounded-lg bg-amber-50 p-3 text-sm font-medium text-amber-900 dark:bg-amber-900/30 dark:text-amber-100">本機郵件測試模式：只寫入本機郵件輸出，不會對外寄送。站內通知仍會同步到這筆測試訂單的會員。</p>}
              <p className="rounded-lg bg-blue-50 p-3 text-sm text-blue-900 dark:bg-blue-900/30 dark:text-blue-100">成功寄出後，只同步到能明確對應此收件信箱的訂購人或已綁定會員；不會只憑相同 Email 認領陌生帳號。共用信箱無法確認時，請改用「發送站內通知」指定會員。</p>
              <div>
                <label className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">收件人</label>
                <input
                  type="email"
                  aria-label="寄信收件人"
                  maxLength={200}
                  disabled={emailMutation.isPending || emailUnconfirmed}
                  value={emailForm.recipient_email}
                  onChange={(e) => { setEmailForm({ ...emailForm, recipient_email: e.target.value }); setEmailError('') }}
                  className="w-full px-3 py-2 bg-gray-50 dark:bg-gray-700 border border-gray-200 dark:border-gray-600 rounded-lg text-sm dark:text-white focus:outline-none focus:ring-2 focus:ring-[#8b5cf6]/30"
                />
                {!!emailForm.recipient_email && !emailAddressValid && <p className="mt-1 text-xs text-red-600 dark:text-red-300">請填寫正確的 Email 地址。</p>}
              </div>
              <div>
                <label className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">主旨</label>
                <input
                  type="text"
                  aria-label="寄信主旨"
                  maxLength={200}
                  disabled={emailMutation.isPending || emailUnconfirmed}
                  value={emailForm.subject}
                  onChange={(e) => { setEmailForm({ ...emailForm, subject: e.target.value }); setEmailError('') }}
                  className="w-full px-3 py-2 bg-gray-50 dark:bg-gray-700 border border-gray-200 dark:border-gray-600 rounded-lg text-sm dark:text-white focus:outline-none focus:ring-2 focus:ring-[#8b5cf6]/30"
                />
              </div>
              <div>
                <label className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">內容</label>
                <textarea
                  aria-label="寄信內容"
                  maxLength={10000}
                  disabled={emailMutation.isPending || emailUnconfirmed}
                  value={emailForm.message}
                  onChange={(e) => { setEmailForm({ ...emailForm, message: e.target.value }); setEmailError('') }}
                  rows={6}
                  placeholder="輸入信件內容..."
                  className="w-full px-3 py-2 bg-gray-50 dark:bg-gray-700 border border-gray-200 dark:border-gray-600 rounded-lg text-sm dark:text-white focus:outline-none focus:ring-2 focus:ring-[#8b5cf6]/30 resize-none"
                />
                <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">系統會自動加上品牌簽名；只寄送一次，結果未確認時請先查詢，不要反覆重寄。</p>
              </div>
              {emailError && <p ref={emailErrorRef} role="alert" className="rounded-lg bg-red-50 p-3 text-sm text-red-700 dark:bg-red-950 dark:text-red-300">{emailError}</p>}
            </div>
            <div className="flex justify-end gap-3 px-6 py-4 border-t border-gray-200 dark:border-gray-700">
              <button onClick={() => setEmailOpen(false)} disabled={emailMutation.isPending} className="px-4 py-2 bg-white dark:bg-gray-700 border border-gray-300 dark:border-gray-600 text-sm font-medium text-gray-700 dark:text-gray-300 rounded-lg hover:bg-gray-50 dark:hover:bg-gray-600 disabled:opacity-50">取消</button>
              <button
                onClick={() => emailMutation.mutate()}
                disabled={emailMutation.isPending || !emailValid}
                className="px-4 py-2 text-white text-sm font-medium rounded-lg hover:opacity-90 disabled:opacity-50 flex items-center gap-2"
                style={{ backgroundColor: PRIMARY }}
              >
                {emailMutation.isPending && <Loader2 size={14} className="animate-spin" />}
                <Mail size={14} />{emailMutation.isPending ? '處理中…' : emailUnconfirmed ? '查詢寄送結果' : '寄出'}
              </button>
            </div>
          </div>
        </div>
      )}
    </>
  )
}

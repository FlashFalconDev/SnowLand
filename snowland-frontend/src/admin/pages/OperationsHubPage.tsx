import { currentClientCode, campusScopeKey } from '@/utils/tenant'
import { useEffect, useMemo, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import type { AxiosError } from 'axios'
import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link, useSearchParams } from 'react-router-dom'
import { Bell, Calculator, ClipboardCheck, Link2, Loader2, Plus, Save } from 'lucide-react'
import { fetchCampuses } from '../api/campuses'
import { fetchAdminMe } from '../api/auth'
import { hasAdminPermission } from '../permissions'
import {
  calculatePayroll, calculatePayrollBatch, fetchPayrollCandidates, type PayrollBatchInput, type PayrollBatchResult, type PayrollRestoreCandidate, type PayrollLine, type PayrollStatement, type PayrollUnfinishedCoach,
  createStaffBookingLink, fetchEvaluations, fetchNotificationDeliveries,
  fetchNotificationTemplates, fetchNotificationCourseOptions, fetchPayrollStatements, fetchPayrollCoaches, fetchStaffBookingLinks, fetchPayRules, saveNotificationTemplate, addPayrollAdjustment, editPayrollAdjustment, removePayrollAdjustment, deletePayrollDraft,
  fetchInsuranceRecords, INSURANCE_PAGE_SIZE, exportInsuranceRecords, fetchInsuranceRecord, completeInsuranceRecord, fetchCoachEvaluations, saveInsuranceProcessing, type InsuranceProcessingStatus, type InsuranceRecord, type InsuranceRecordDetail, type PreCourseFormSnapshot,
  correctInsuranceDocument, fetchInsuranceDocumentNumber,
  fetchCourseUploadLimits, uploadCourseFile,
  previewNewStaffBookingLink, previewStaffBookingLink, updateStaffBookingLink, deactivateStaffBookingLink, releaseStaffBookingLinkHold, type StaffBookingLink,
  confirmCoachCourseCompletion, fetchCoachCourseCompletion, saveEvaluationDisplayName, savePendingEvaluation,
  updateEvaluation, type Evaluation, type EvaluationDateFilters, type EvaluationPage, type PendingEvaluation,
} from '../api/operations'
import { useNotification } from '../context'
import { useAdminDialog } from '../hooks/useAdminDialog'
import { learningProgressFromText, learningProgressToText } from '@/utils/learningProgress'
import { insuranceIdError, insuranceIdHints, insuranceIdLocked, insuranceIdTypes, isValidInsuranceId, normalizeInsuranceId } from '@/utils/insuranceIdentity'
import { payrollMonthRange } from '@/utils/payrollDates'
import { getStaffBookingDraftStore, useBookingStore } from '@/store/bookingStore'
import { useSiteLink } from '@/hooks/useSiteBasePath'
import { invalidateAfterHoldChange } from './scheduleHolds'
import ManualNotificationComposer from '../components/ManualNotificationComposer'
import InsuranceCalendar, { groupInsuranceRows, insuranceDayOrders, insuranceOrderColor, insuranceVisibleOrders, InsuranceOrderHeader, insuranceIsExtraDay } from '../components/InsuranceCalendar'
import InsuranceExtraDays, { InsuranceSyncPending } from '../components/InsuranceExtraDays'
import InsuranceReminderDialog from '../components/InsuranceReminderDialog'
import InsuranceLedgerPanel from '../components/InsuranceLedgerPanel'
import { useInsuranceRequestKey } from '../components/useInsuranceRequestKey'
import PayRuleEditor from '../components/PayRuleEditor'
import { DisciplineBadge, disciplineFromText } from '../components/DisciplineBadge'
import { StaffPriceGroups } from '../components/StaffPriceGroups'
import StaffIncentiveRulesPanel from '../components/StaffIncentiveRulesPanel'
import StaffIncentiveStatementsPanel from '../components/StaffIncentiveStatementsPanel'
import PayrollReviewActions from '../components/PayrollReviewActions'
import PayrollDocumentSettingsPanel from '../components/PayrollDocumentSettingsPanel'
import PayrollDocumentPanel from '../components/PayrollDocumentPanel'
import PayrollSettlementPanel from '../components/PayrollSettlementPanel'
import PayrollCourseSupplements from '../components/PayrollCourseSupplements'
import { completionEvidenceLabels, LessonTeachingContent, ScopedLessonTeachingContent } from '../components/LessonTeachingContent'
import { WaiverSignaturePreview } from '@/components/site/WaiverSignaturePad'
import { fetchAssessmentRubric, type RubricConfig, type SkillEntries } from '../api/assessment'
import AssessmentSettings from '../components/AssessmentSettings'
import { SkillReviewFields, SkillSnapshotSummary } from '../components/SkillReviewFields'
import { CoachCourseAlbum, EvaluationLearnerLink } from '../components/LearnerCourseTools'
import type { SlotFullResponse } from '@/api/booking'
import { datetimeLocalAfterHours } from '@/utils/localDateTime'

const PRIMARY = '#8b5cf6'
type Tab = 'notifications' | 'payroll' | 'payroll-rules' | 'staff-incentives' | 'payroll-documents' | 'evaluations' | 'insurance' | 'insurance-ledger' | 'links'

const tabs: { id: Tab; label: string; icon: typeof Bell }[] = [
  { id: 'notifications', label: '自動通知', icon: Bell },
  { id: 'payroll', label: '薪資單與月結', icon: Calculator },
  { id: 'payroll-rules', label: '教練計薪規則', icon: Calculator },
  { id: 'staff-incentives', label: '行政獎金', icon: Calculator },
  { id: 'payroll-documents', label: '薪資文件設定', icon: Calculator },
  { id: 'evaluations', label: '學習評量', icon: ClipboardCheck },
  { id: 'insurance', label: '保險與聲明書', icon: ClipboardCheck },
  { id: 'insurance-ledger', label: '保險預付保費帳本', icon: Calculator },
  { id: 'links', label: '代客訂課連結', icon: Link2 },
]

const descriptions: Record<Tab, string> = {
  notifications: '設定 Email、LINE 與站內通知，並查看最近發送結果。',
  payroll: '依校區與期間試算、核對及發布薪資單。',
  'payroll-rules': '設定各教練的計薪條件。',
  'staff-incentives': '管理行政獎金設定與月結。',
  'payroll-documents': '維護薪資文件。',
  evaluations: '記錄學員進度、教練評語與課程媒體。',
  insurance: '查核學員保險、課前聲明與法定代理人資料，追蹤待補項目。',
  'insurance-ledger': '登錄保費儲值、查閱分錄與確認每月對帳。',
  links: '建立有校區歸屬的連結，協助客人完成訂課。',
}

const inputClass = 'w-full rounded-lg border border-gray-200 bg-white px-3 py-2 text-sm text-gray-900 outline-none focus:ring-2 focus:ring-violet-300 dark:border-gray-600 dark:bg-gray-700 dark:text-white'
const cardClass = 'rounded-xl border border-gray-200 bg-white p-5 dark:border-gray-700 dark:bg-gray-800'
const disciplineNames: Record<string, string> = { snowboard: '單板', ski: '雙板', photo: '攝影' }
const displayPayrollDescription = (description: string) => description.replace(/\b(snowboard|ski|photo)\b/g, discipline => disciplineNames[discipline] || discipline)
const teachingHours = (lines: { line_type: string; quantity: string }[] = []) =>
  lines.filter(line => line.line_type === 'course').reduce((sum, line) => sum + Number(line.quantity), 0)
const payrollHoursNote = (line: { line_type: string; quantity: string; metadata?: Record<string, unknown> }) =>
  line.line_type === 'course' && line.metadata?.payroll_hours_source === 'template'
    ? `排課 ${Number(line.metadata.scheduled_hours)} 小時／依模板計薪 ${Number(line.quantity)} 小時`
    : ''
const notificationEvents: Record<string, string> = { order_created: '訂單成立', shared_class_ready: '團體班成班付款', payment_confirmed: '付款完成', pre_course: '課前提醒', missing_documents: '資料未完成', line_group: 'LINE 群組邀請', evaluation_due: '評量未完成' }
const immediateNotificationEvents = new Set(['order_created', 'shared_class_ready', 'payment_confirmed'])
const notificationChannels: Record<string, string> = { email: 'Email', line: 'LINE', in_app: '站內通知' }
const notificationTiming = (template: { event: string; days_before: number; repeat_interval_days: number }) =>
  `${immediateNotificationEvents.has(template.event) || !template.days_before ? '立即' : `提前 ${template.days_before} 天`}${template.event === 'missing_documents' ? template.repeat_interval_days ? ` · 未完成時每 ${template.repeat_interval_days} 天再提醒` : ' · 只提醒一次' : ''}`
const deliveryStatuses: Record<string, string> = { scheduled: '待發送', sending: '發送中／結果待確認', sent: '已發送', failed: '發送失敗', cancelled: '已取消' }

function useScopedCampuses() {
  const { data: adminMe } = useQuery({ queryKey: ['admin', 'me'], queryFn: fetchAdminMe })
  const canManageCampuses = hasAdminPermission(adminMe?.user, 'campuses')
  const { data: managedCampuses = [] } = useQuery({ queryKey: ['admin', 'campuses'], queryFn: fetchCampuses, enabled: canManageCampuses })
  const allCampuses = canManageCampuses ? managedCampuses : (adminMe?.user?.campuses || [])
  const selectedCampus = window.localStorage.getItem(campusScopeKey(currentClientCode())) || 'all'
  return {
    campuses: selectedCampus === 'all' ? allCampuses : allCampuses.filter(c => String(c.id) === selectedCampus),
    selectedCampus: selectedCampus === 'all' ? '' : selectedCampus,
  }
}

export default function OperationsHubPage({ initialTab = 'notifications', fixed = false, coachView = false }: { initialTab?: Tab; fixed?: boolean; coachView?: boolean }) {
  const [tab, setTab] = useState<Tab>(initialTab)
  // Fixed Console routes reuse this component instance; the route prop must win over stale tab state.
  const activeTab = fixed ? initialTab : tab
  const visibleTabs = fixed ? tabs.filter(item => item.id === initialTab) : tabs.filter(item => item.id !== 'insurance-ledger')
  const currentTab = tabs.find(item => item.id === activeTab) || tabs[0]
  const { data: adminMe } = useQuery({ queryKey: ['admin', 'me'], queryFn: fetchAdminMe, enabled: activeTab === 'notifications' && !coachView })
  const showOrderBalances = activeTab === 'notifications' && !coachView && adminMe?.user?.order_refund_charge_enabled === true
    && hasAdminPermission(adminMe.user, 'order_payments')
  const paymentsPath = `/${currentClientCode()}/console/orders/payments`
  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-gray-900 dark:text-white">{fixed ? currentTab.label : '進階營運'}</h1>
        <p className="mt-1 text-gray-500 dark:text-gray-400">{fixed ? descriptions[currentTab.id] : '通知、薪資、評量與代客訂課集中在這裡。'}</p>
      </div>
      {showOrderBalances && <nav aria-label="訂單差額" className="flex flex-wrap gap-4 text-sm font-semibold text-violet-700 dark:text-violet-300">
        <Link className="py-2 underline" to={`${paymentsPath}?balance_status=topup`}>查看待補款訂單</Link>
        <Link className="py-2 underline" to={`${paymentsPath}?balance_status=request_refund`}>查看退款待審核訂單</Link>
      </nav>}
      {!fixed && <div className="grid grid-cols-2 gap-2 rounded-xl bg-gray-100 p-2 dark:bg-gray-900 md:grid-cols-5">
        {visibleTabs.map((item) => <button key={item.id} onClick={() => setTab(item.id)} className={`flex items-center justify-center gap-2 rounded-lg px-3 py-2.5 text-sm font-semibold ${activeTab === item.id ? 'bg-white text-violet-600 shadow-sm dark:bg-gray-700' : 'text-gray-500 dark:text-gray-400'}`}><item.icon size={16} />{item.label}</button>)}
      </div>}
      {activeTab === 'notifications' && <NotificationsPanel />}
      {activeTab === 'payroll' && <PayrollPanel />}
      {activeTab === 'payroll-rules' && <PayrollRulesPanel />}
      {activeTab === 'staff-incentives' && <><StaffIncentiveRulesPanel /><StaffIncentiveStatementsPanel /></>}
      {activeTab === 'payroll-documents' && <PayrollDocumentSettingsPanel />}
      {activeTab === 'evaluations' && <EvaluationsPanel coachView={coachView} />}
      {activeTab === 'insurance' && <InsurancePanel />}
      {activeTab === 'insurance-ledger' && <InsuranceLedgerPanel />}
      {activeTab === 'links' && <BookingLinksPanel />}
    </div>
  )
}

function NotificationsPanel() {
  const qc = useQueryClient(); const notify = useNotification()
  const [composing, setComposing] = useState(false)
  const { data: notificationAdmin } = useQuery({ queryKey: ['admin', 'me'], queryFn: fetchAdminMe })
  const canCompose = (hasAdminPermission(notificationAdmin?.user, 'order_view') || hasAdminPermission(notificationAdmin?.user, 'member_directory'))
    && !['campus_manager', 'campus_principal'].includes(notificationAdmin?.user?.role || '')
  const { campuses, selectedCampus } = useScopedCampuses()
  const { data: templates = [], isLoading } = useQuery({ queryKey: ['admin', 'notification-templates'], queryFn: fetchNotificationTemplates })
  const { data: courseTemplates = [], isLoading: coursesLoading, isError: coursesError } = useQuery({ queryKey: ['admin', 'notification-templates', 'course-options'], queryFn: fetchNotificationCourseOptions })
  const { data: deliveries = [] } = useQuery({ queryKey: ['admin', 'notification-deliveries'], queryFn: fetchNotificationDeliveries })
  const emptyForm = () => ({ id: undefined as number | undefined, name: '', campus: selectedCampus, event: 'pre_course', channel: 'email', subject: '', body: '', days_before: '3', repeat_interval_days: '0', course_template_ids: [] as number[], show_order_number: false, show_customer_name: false, is_active: true })
  const [form, setForm] = useState(emptyForm)
  const paymentFieldsApply = form.event === 'payment_confirmed' && form.channel === 'email'
  const repeatInvalid = form.event === 'missing_documents' && (!/^\d+$/.test(form.repeat_interval_days) || Number(form.repeat_interval_days) > 365)
  const sharedClassLinkMissing = form.event === 'shared_class_ready' && form.is_active && !form.body.includes('{payment_url}')
  const recipientHint = form.event === 'missing_documents'
    ? '只提醒還有資料未完成的學員或家長；未綁定及尚未建立的學員名額由訂購人負責。同一位家長只通知一次。'
    : ['pre_course', 'line_group'].includes(form.event)
      ? '通知訂購人，以及實際參加這堂課的已綁定學員或家長；同帳號、同 Email 或同 LINE 帳號不重複通知。'
      : '通知這筆訂單的主要聯絡人，不會把付款連結寄給同行學員。'
  const save = useMutation({ mutationFn: () => saveNotificationTemplate({ ...form, campus: form.campus ? Number(form.campus) : null, days_before: immediateNotificationEvents.has(form.event) ? 0 : Number(form.days_before), repeat_interval_days: form.event === 'missing_documents' ? Number(form.repeat_interval_days) : 0, show_order_number: paymentFieldsApply && form.show_order_number, show_customer_name: paymentFieldsApply && form.show_customer_name }), onSuccess: () => { qc.invalidateQueries({ queryKey: ['admin', 'notification-templates'] }); setForm(emptyForm()); notify.success('通知範本已儲存') }, onError: (e: any) => notify.error(e?.response?.data?.repeat_interval_days?.[0] || e?.response?.data?.show_order_number?.[0] || e?.response?.data?.show_customer_name?.[0] || e?.response?.data?.body?.[0] || e?.response?.data?.channel?.[0] || e?.response?.data?.detail || e?.response?.data?.msg || '儲存失敗') })
  const edit = (template: (typeof templates)[number]) => {
    setForm({ id: template.id, name: template.name, campus: template.campus ? String(template.campus) : '', event: template.event, channel: template.channel, subject: template.subject, body: template.body, days_before: String(template.days_before), repeat_interval_days: String(template.repeat_interval_days || 0), course_template_ids: template.course_template_ids || [], show_order_number: !!template.show_order_number, show_customer_name: !!template.show_customer_name, is_active: template.is_active })
    window.scrollTo({ top: 0, behavior: 'smooth' })
  }
  const toggleCourse = (id: number) => setForm(current => ({ ...current, course_template_ids: current.course_template_ids.includes(id) ? current.course_template_ids.filter(value => value !== id) : [...current.course_template_ids, id] }))
  const courseLabel = (id: number) => {
    const course = courseTemplates.find(item => item.id === id)
    if (!course) return `課程 #${id}`
    return `${course.name}（${course.category_name} · #${id}）`
  }
  return <><section className={`${cardClass} mb-5 flex flex-wrap items-center justify-between gap-3`}><div><h2 className="font-semibold text-gray-900 dark:text-white">手動站內通知</h2><p className="mt-1 text-sm text-gray-500 dark:text-gray-400">針對單筆訂單或一位會員發送；先預覽，不會寄 Email／LINE。</p></div><button disabled={!canCompose} onClick={() => setComposing(true)} className="rounded-lg bg-violet-500 px-4 py-2 text-sm font-semibold text-white disabled:opacity-40">新增站內通知</button>{!canCompose && <p className="w-full text-xs text-gray-500 dark:text-gray-400">需要完整訂單或會員管理權限；校區摘要帳號請由行政人員協助。</p>}</section><div className="grid gap-5 xl:grid-cols-[380px_1fr]">
    <section className={cardClass}><div className="flex items-center justify-between gap-2"><h2 className="font-semibold text-gray-900 dark:text-white">{form.id ? '編輯通知範本' : '新增通知範本'}</h2>{form.id && <button type="button" onClick={() => setForm(emptyForm())} className="text-sm text-violet-700 hover:underline dark:text-violet-300">取消編輯</button>}</div><p className="mb-4 mt-1 text-xs text-gray-500 dark:text-gray-400">選事件、管道、課程與時間，系統會依校區自動排程。</p><div className="space-y-3">
      <label className="block text-sm font-medium text-gray-900 dark:text-white">範本名稱<input className={`${inputClass} mt-1`} placeholder="例如：課前三天提醒" value={form.name} onChange={e => setForm({ ...form, name: e.target.value })} /></label>
      <label className="block text-sm font-medium text-gray-900 dark:text-white">適用校區<select className={`${inputClass} mt-1`} value={form.campus} onChange={e => setForm({ ...form, campus: e.target.value })}>{!selectedCampus && <option value="">全部校區</option>}{campuses.map(c => <option key={c.id} value={c.id}>{c.name}</option>)}</select></label>
      <div className="grid grid-cols-2 gap-2"><label className="block text-sm font-medium text-gray-900 dark:text-white">何時通知<select className={`${inputClass} mt-1`} value={form.event} onChange={e => setForm({ ...form, event: e.target.value, channel: e.target.value === 'shared_class_ready' && form.channel === 'in_app' ? 'email' : form.channel, days_before: immediateNotificationEvents.has(e.target.value) ? '0' : immediateNotificationEvents.has(form.event) ? '3' : form.days_before })}><option value="order_created">訂單成立</option><option value="shared_class_ready">團體班成班付款</option><option value="payment_confirmed">付款完成</option><option value="pre_course">課前提醒</option><option value="missing_documents">資料未完成</option><option value="line_group">LINE 群組邀請</option><option value="evaluation_due">評量未完成</option></select></label><label className="block text-sm font-medium text-gray-900 dark:text-white">通知方式<select className={`${inputClass} mt-1`} value={form.channel} onChange={e => setForm({ ...form, channel: e.target.value })}><option value="email">Email</option><option value="line">LINE</option>{form.event !== 'shared_class_ready' && <option value="in_app">站內通知</option>}</select></label></div>
      <div role="status" className="rounded-lg bg-blue-50 p-3 text-sm leading-6 text-blue-900 dark:bg-blue-900/30 dark:text-blue-100"><p className="font-semibold">誰會收到？</p><p className="mt-1">{recipientHint}</p><p className="mt-2 text-xs">{form.channel === 'in_app' ? '會員登入後，在「通知中心」查看；不會另外寄 Email 或推播 LINE。' : form.channel === 'line' ? 'LINE 需要可推送的綁定帳號；未綁定者不會收到，建議另設 Email 範本。' : '訂購人使用訂單聯絡信箱，同行學員或家長使用會員帳號信箱。郵件送出成功後，同步到有權限會員的「通知中心」；未綁定者只收到 Email。'}</p></div>
      <fieldset className="rounded-lg border border-gray-200 p-3 dark:border-gray-600"><legend className="px-1 text-sm font-medium text-gray-900 dark:text-white">適用課程</legend><p className="mb-2 text-xs text-gray-500 dark:text-gray-400">不勾選代表所有課程；勾選後只通知指定課程。</p>{coursesLoading ? <p className="text-xs text-gray-500">載入課程中…</p> : coursesError ? <p role="alert" className="text-xs text-red-600">課程載入失敗，請重新整理後再儲存。</p> : <div className="max-h-40 space-y-1 overflow-y-auto">{courseTemplates.map(course => <label key={course.id} className="flex cursor-pointer items-start gap-2 rounded px-1 py-1 text-sm text-gray-800 hover:bg-gray-50 dark:text-gray-100 dark:hover:bg-gray-700"><input type="checkbox" className="mt-0.5 accent-violet-600" checked={form.course_template_ids.includes(course.id)} onChange={() => toggleCourse(course.id)} /><span>{courseLabel(course.id)}<span className="block text-xs text-gray-500 dark:text-gray-400">{course.resort_names?.join('、') || '全部雪場'}</span></span></label>)}{!courseTemplates.length && <p className="text-xs text-gray-500">尚無可選課程，請先建立課程模板。</p>}</div>}</fieldset>
      {immediateNotificationEvents.has(form.event) ? <p className="rounded-lg bg-blue-50 px-3 py-2 text-sm text-blue-800 dark:bg-blue-900/30 dark:text-blue-200">事件發生時立即排程，不需設定課前天數。{form.event === 'shared_class_ready' && '成班付款通知會寄給客人，內容必須包含專屬付款連結。'}</p> : <label className="block text-sm font-medium text-gray-900 dark:text-white">第一堂課前幾天發送<input className={`${inputClass} mt-1`} type="number" min="0" value={form.days_before} onChange={e => setForm({ ...form, days_before: e.target.value })} /><span className="mt-1 block text-xs font-normal text-gray-500 dark:text-gray-400">填 0 代表符合通知條件時立即排程。</span></label>}
      <label className="block text-sm font-medium text-gray-900 dark:text-white">通知主旨<input className={`${inputClass} mt-1`} placeholder="例如：上課提醒" value={form.subject} onChange={e => setForm({ ...form, subject: e.target.value })} /></label>
      <label className="block text-sm font-medium text-gray-900 dark:text-white">通知內容<textarea className={`${inputClass} mt-1 min-h-28`} value={form.body} onChange={e => setForm({ ...form, body: e.target.value })} /></label>
      {paymentFieldsApply && <fieldset data-testid="payment-fields" className="rounded-lg border border-gray-200 p-3 dark:border-gray-600"><legend className="px-1 text-sm font-medium text-gray-900 dark:text-white">信件顯示欄位</legend><div className="space-y-2"><label className="flex items-center gap-2 text-sm text-gray-800 dark:text-gray-100"><input type="checkbox" className="accent-violet-600" checked={form.show_order_number} onChange={e => setForm({ ...form, show_order_number: e.target.checked })} />顯示訂單號碼</label><label className="flex items-center gap-2 text-sm text-gray-800 dark:text-gray-100"><input type="checkbox" className="accent-violet-600" checked={form.show_customer_name} onChange={e => setForm({ ...form, show_customer_name: e.target.checked })} />顯示姓名</label></div><p className="mt-2 text-xs text-gray-500 dark:text-gray-400">未勾選的欄位整列不顯示。姓名只在校方於該筆訂單逐筆確認「收件人本人姓名」後顯示；未確認、姓名或收件地址變動、有行政副本（BCC）、站內通知與非本人收件時會省略。</p></fieldset>}
      {form.event === 'shared_class_ready' && <div className="flex flex-wrap items-center gap-2 text-xs"><button type="button" onClick={() => setForm({ ...form, body: `${form.body}${form.body ? '\n' : ''}{payment_url}` })} disabled={form.body.includes('{payment_url}')} className="rounded border border-violet-500 px-2 py-1 font-medium text-violet-700 disabled:opacity-50 dark:text-violet-300">插入專屬付款連結</button>{sharedClassLinkMissing && <span role="alert" className="text-red-600 dark:text-red-300">請在內容加入專屬付款連結後才能啟用。</span>}</div>}
      {form.event === 'missing_documents' && <label className="block text-sm font-medium text-gray-900 dark:text-white">未完成時，每隔幾天再提醒<input className={`${inputClass} mt-1`} type="number" min="0" max="365" step="1" value={form.repeat_interval_days} onChange={e => setForm({ ...form, repeat_interval_days: e.target.value })} aria-invalid={repeatInvalid} /><span className={`mt-1 block text-xs font-normal ${repeatInvalid ? 'text-red-600 dark:text-red-300' : 'text-gray-500 dark:text-gray-400'}`}>{repeatInvalid ? '請填 0～365 的整數。' : Number(form.repeat_interval_days) ? `每隔 ${Number(form.repeat_interval_days)} 天提醒一次；資料補齊或課程取消後停止，上課日期過後不再提醒。不會補寄錯過的次數。` : '填 0 只提醒一次；填 1 代表每天、填 3 代表每三天。'}</span></label>}
      <label className="flex items-center gap-2 text-sm text-gray-800 dark:text-gray-100"><input type="checkbox" className="accent-violet-600" checked={form.is_active} onChange={e => setForm({ ...form, is_active: e.target.checked })} />啟用此範本</label>
      <button disabled={!form.name || !form.body || sharedClassLinkMissing || repeatInvalid || save.isPending || coursesLoading || coursesError} onClick={() => save.mutate()} className="flex w-full items-center justify-center gap-2 rounded-lg px-4 py-2 text-sm font-semibold text-white disabled:opacity-40" style={{ backgroundColor: PRIMARY }}>{save.isPending ? <Loader2 className="animate-spin" size={16} /> : <Save size={16} />}{form.id ? '儲存修改' : '建立範本'}</button>
    </div></section>
    <div className="space-y-5"><section className={cardClass}><h2 className="mb-3 font-semibold text-gray-900 dark:text-white">目前範本</h2>{isLoading ? <Loader2 className="animate-spin" /> : <div className="space-y-2">{templates.map(t => <div key={t.id} className="rounded-lg border border-gray-100 p-3 text-sm dark:border-gray-700"><div className="flex items-start justify-between gap-2"><div className="flex min-w-0 flex-wrap items-center gap-2"><b className="break-all text-gray-900 dark:text-white">{t.name}</b><span className={`rounded-full px-2 py-0.5 text-xs ${t.is_active ? 'bg-green-50 text-green-700 dark:bg-green-900/40 dark:text-green-300' : 'bg-gray-100 text-gray-600 dark:bg-gray-700 dark:text-gray-300'}`}>{t.is_active ? '啟用中' : '已停用'}</span></div><div className="flex shrink-0 items-center gap-3"><span className="text-xs text-gray-500 dark:text-gray-400">已排程 {t.delivery_count} 次</span><button type="button" onClick={() => edit(t)} className="text-xs font-medium text-violet-700 hover:underline dark:text-violet-300" aria-label={`編輯 ${t.name}`}>編輯</button></div></div><p className="mt-1 text-xs text-gray-500 dark:text-gray-400">{notificationChannels[t.channel] || t.channel} · {notificationEvents[t.event] || t.event} · {notificationTiming(t)}</p><p className="mt-1 break-words text-xs text-gray-500 dark:text-gray-400">適用課程：{t.course_template_ids?.length ? t.course_template_ids.map(courseLabel).join('、') : '所有課程'}</p></div>)}{!templates.length && <Empty text="尚無範本，先用左側建立一個。" />}</div>}</section>
    <section className={cardClass}><h2 className="mb-3 font-semibold text-gray-900 dark:text-white">最近發送佇列</h2><div className="space-y-2">{deliveries.slice(0, 10).map(d => <div key={d.id} className="flex items-center justify-between gap-3 rounded-lg bg-gray-50 p-3 text-sm dark:bg-gray-900"><div className="min-w-0"><b className="break-words">{d.template_name}</b><p className="mt-1 text-xs font-medium text-violet-700 dark:text-violet-300">{notificationChannels[d.channel] || '通知'}{d.email_synced ? d.local_test ? '（Email 同步 · 本機測試）' : '（Email 同步）' : d.local_test ? '（本機郵件測試）' : d.manual ? '（手動）' : ''}</p><p className="break-all text-xs text-gray-500 dark:text-gray-400">{d.order_number || '會員通知'} · {d.channel === 'in_app' ? `會員 #${d.recipient}` : d.recipient}</p>{d.status === 'failed' && d.error_message && <p className="mt-1 text-xs text-red-600 dark:text-red-300">失敗原因：{d.error_message}</p>}</div><span className={`shrink-0 text-xs font-semibold ${d.status === 'failed' ? 'text-red-600 dark:text-red-300' : 'text-gray-600 dark:text-gray-300'}`}>{d.waiting_for_coach ? '等教練確認後才寄' : deliveryStatuses[d.status] || d.status}</span></div>)}{!deliveries.length && <Empty text="尚無待發送通知。" />}</div></section></div>
  </div>{composing && <ManualNotificationComposer onClose={() => setComposing(false)} />}</>
}

function PayrollRulesPanel() {
  const { data: coaches = [], isError: coachesError } = useQuery({ queryKey: ['admin', 'payroll-coaches'], queryFn: () => fetchPayrollCoaches() })
  const { data: rules = [], isLoading, isError } = useQuery({ queryKey: ['admin', 'pay-rules'], queryFn: fetchPayRules })
  return <PayRuleEditor rules={rules} coaches={coaches} loading={isLoading} failed={isError || coachesError} />
}

const payrollBatchSize = 5
const payrollLockedLabel: Record<string, string> = {
  review: '已送出，待教練確認', confirmed: '已確認', paid: '已發放',
}
type PayrollReview = {
  input: PayrollBatchInput
  campusName: string
  periods: string[]
  eligibleCount: number
  alreadyPaid?: boolean
  emptyDraft?: true
  restore?: PayrollRestoreCandidate[]
  overlappingArchivedDraft?: string[]
  unfinished?: PayrollUnfinishedCoach[]
}

function PayrollPanel() {
  const qc = useQueryClient(); const notify = useNotification()
  const { campuses, selectedCampus } = useScopedCampuses()
  const activeCampuses = campuses.filter(campus => campus.is_active)
  const { data: coaches = [], isError: coachesError } = useQuery({ queryKey: ['admin', 'payroll-coaches', 'referrals'], queryFn: () => fetchPayrollCoaches(true) })
  const { data: statements = [], isLoading } = useQuery({
    queryKey: ['admin', 'payroll'], queryFn: fetchPayrollStatements, retry: false,
  })
  const { first, last } = payrollMonthRange()
  const [form, setForm] = useState({ coaches: [] as number[], all: false, campus: selectedCampus, period_start: first, period_end: last })
  const period = { campus: Number(form.campus), period_start: form.period_start, period_end: form.period_end }
  const validPeriod = !!form.period_start && !!form.period_end && form.period_start <= form.period_end
  const { data: candidates, isError: candidatesError } = useQuery({
    queryKey: ['admin', 'payroll-batch-candidates', period.campus, period.period_start, period.period_end],
    queryFn: () => fetchPayrollCandidates(period),
    enabled: !!period.campus && validPeriod,
    retry: false,
  })
  const campusCoaches = new Map((form.campus ? coaches.filter(coach =>
    coach.campus_ids.includes(period.campus) || coach.referral_campus_ids?.includes(period.campus)) : [])
    .map(coach => [coach.id, coach.name]))
  for (const coach of candidates?.list ?? []) campusCoaches.set(coach.id, coach.name)
  const [detailId, setDetailId] = useState<number | null>(null)
  const detailRef = useRef<HTMLElement | null>(null)
  const [manual, setManual] = useState({ description: '', amount: '', lineId: null as number | null })
  const manualInputRef = useRef<HTMLInputElement | null>(null)
  const [pendingDelete, setPendingDelete] = useState<{ lineId: number | null; label: string } | null>(null)
  const deleteConfirmRef = useRef<HTMLButtonElement | null>(null)
  const [runError, setRunError] = useState('')
  const [selectedDrafts, setSelectedDrafts] = useState<number[]>([])
  const [batchResults, setBatchResults] = useState<PayrollBatchResult[]>([])
  const [unfinished, setUnfinished] = useState<PayrollUnfinishedCoach[]>([])
  const [checkingCandidates, setCheckingCandidates] = useState(false)
  const pendingPreview = useRef<object | null>(null)
  useEffect(() => () => { pendingPreview.current = null }, [])
  const [progress, setProgress] = useState<{ complete: number; total: number } | null>(null)
  const progressRef = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (progress?.complete === 0) progressRef.current?.scrollIntoView({ block: 'nearest' })
  }, [progress?.complete])
  const [review, setReview] = useState<PayrollReview | null>(null)
  const running = useRef(false)
  const reviewDialog = useAdminDialog(!!review, false, () => setReview(null))
  const detail = statements.find(statement => statement.id === detailId)
  useEffect(() => {
    if (detailId !== null) detailRef.current?.scrollIntoView({ behavior: 'auto', block: 'start' })
    setManual({ description: '', amount: '', lineId: null })
    setPendingDelete(null)
  }, [detailId])
  useEffect(() => { if (manual.lineId !== null) { manualInputRef.current?.focus({ preventScroll: true }); manualInputRef.current?.scrollIntoView({ behavior: 'auto', block: 'center' }) } }, [manual.lineId])
  useEffect(() => { if (pendingDelete) { deleteConfirmRef.current?.focus({ preventScroll: true }); deleteConfirmRef.current?.scrollIntoView({ behavior: 'auto', block: 'center' }) } }, [pendingDelete])
  const addManual = useMutation({ mutationFn: () => manual.lineId !== null ? editPayrollAdjustment(detailId!, manual.lineId, { description: manual.description, amount: Number(manual.amount) }) : addPayrollAdjustment(detailId!, { description: manual.description, amount: Number(manual.amount) }), onSuccess: () => { qc.invalidateQueries({ queryKey: ['admin', 'payroll'] }); notify.success(manual.lineId !== null ? '手動項目已修改，金額已更新' : '手動項目已加入薪資單'); setManual({ description: '', amount: '', lineId: null }) }, onError: (e: any) => notify.error(e?.response?.data?.msg || '儲存項目失敗') })
  const removePayroll = useMutation({ mutationFn: () => {
    if (!pendingDelete || detailId === null) throw new Error('請重新選擇要刪除的項目')
    return pendingDelete.lineId === null ? deletePayrollDraft(detailId) : removePayrollAdjustment(detailId, pendingDelete.lineId)
  }, onSuccess: () => { qc.invalidateQueries({ queryKey: ['admin', 'payroll'] }); if (pendingDelete?.lineId === null) setDetailId(null); setPendingDelete(null); setManual({ description: '', amount: '', lineId: null }); notify.success('已刪除，薪資資料已更新') }, onError: (e: any) => notify.error(e?.response?.data?.msg || '刪除失敗，資料尚未移除') })
  const adjustmentActions = (line: { id: number; line_type: string; description: string; total_amount: number }) => detail?.status === 'draft' && line.line_type === 'adjustment' ? <div className="mt-2 flex gap-4"><button type="button" aria-label={`編輯手動項目 ${line.description}`} disabled={addManual.isPending || removePayroll.isPending} className="min-h-10 text-sm font-medium text-violet-700 disabled:opacity-40 dark:text-violet-300" onClick={() => { setPendingDelete(null); setManual({ lineId: line.id, description: line.description, amount: String(line.total_amount) }) }}>編輯</button><button type="button" aria-label={`刪除手動項目 ${line.description}`} disabled={addManual.isPending || removePayroll.isPending} className="min-h-10 text-sm font-medium text-red-600 disabled:opacity-40 dark:text-red-300" onClick={() => setPendingDelete({ lineId: line.id, label: line.description })}>刪除</button></div> : null
  const updatePayrollList = (saved: PayrollStatement[], results: PayrollBatchResult[]) => {
    const locked = new Map(results.filter(row => row.status === 'skipped_locked').map(row => [row.statement_id, row.statement_status]))
    if (!saved.length && !locked.size) return
    qc.setQueryData<PayrollStatement[]>(['admin', 'payroll'], (current = []) => {
      const savedIds = new Set(saved.map(row => row.id))
      const rest = current.filter(row => !savedIds.has(row.id)).map(row => {
        const status = locked.get(row.id)
        return status ? { ...row, status } : row
      })
      return [...saved, ...rest].sort((a, b) =>
        b.period_start.localeCompare(a.period_start) || a.coach_name.localeCompare(b.coach_name, 'zh-TW'))
    })
  }
  const run = useMutation({
    mutationFn: async ({ input, emptyDraft, restore }: PayrollReview) => {
      const ids = input.mode === 'coaches' ? input.coach_ids : input.statement_ids
      for (let offset = 0; offset < ids.length; offset += payrollBatchSize) {
        const selected = ids.slice(offset, offset + payrollBatchSize)
        const confirmations = restore?.filter(row => selected.includes(row.coach_id)).map(
          ({ coach_id, token }) => ({ coach_id, token }),
        )
        const part = input.mode === 'coaches' ? { ...input, coach_ids: selected,
          ...(confirmations?.length ? { restore_confirmations: confirmations } : {}),
        } : { ...input, statement_ids: selected }
        let response: Awaited<ReturnType<typeof calculatePayrollBatch>>
        try {
          if (emptyDraft && part.mode === 'coaches') {
            const statement = await calculatePayroll({
              coach: selected[0], campus: part.campus, period_start: part.period_start,
              period_end: part.period_end, allow_empty_draft: true,
            })
            response = { results: [{
              status: 'calculated', coach_id: statement.coach, coach_name: statement.coach_name,
              statement_id: statement.id, period_start: statement.period_start, period_end: statement.period_end,
            }], statements: [statement] }
          } else {
            response = await calculatePayrollBatch(part)
          }
          const idsInResponse = new Set(response?.results?.map(row => input.mode === 'coaches' ? row.coach_id : row.statement_id))
          if (response?.results?.length !== selected.length || !selected.every(id => idsInResponse.has(id))) {
            throw new Error('薪資批次回應不完整')
          }
        } catch (error) {
          const reply = (error as AxiosError<{ msg?: string; detail?: string }>)?.response
          if (!reply || reply.status >= 500) {
            setRunError('第 ' + (offset + 1) + '～' + (offset + selected.length) +
              ' 筆結果未確定，後續批次已停止。請核對重新載入的薪資單。')
            await qc.invalidateQueries({ queryKey: ['admin', 'payroll'], exact: true })
          } else {
            setRunError(reply.data?.msg || reply.data?.detail || '計算失敗，請核對選取條件')
          }
          return
        }
        setBatchResults(current => [...current, ...response.results])
        updatePayrollList(response.statements ?? [], response.results)
        const updated = new Set(response.results.filter(row =>
          ['calculated', 'skipped_locked', 'not_accessible'].includes(row.status)).map(row => row.statement_id))
        setSelectedDrafts(current => current.filter(id => !updated.has(id)))
        setProgress({ complete: offset + selected.length, total: ids.length })
        if (response.results.some(row => row.status === 'restore_confirmation_required')) {
          setRunError('草稿或結算條件已變更，請重新確認還原名單。')
          return
        }
      }
    },
    retry: false,
  })
  const submit = async () => {
    if (!review || running.current) return
    running.current = true
    const input = review.input
    setReview(null)
    setRunError('')
    setBatchResults([])
    setUnfinished(review.unfinished ?? [])
    setProgress({ complete: 0, total: (input.mode === 'coaches' ? input.coach_ids : input.statement_ids).length })
    try {
      await run.mutateAsync(review)
    } finally {
      running.current = false
    }
  }
  const updateCalculationForm = (next: typeof form) => {
    pendingPreview.current = null
    setCheckingCandidates(false)
    setReview(null)
    setUnfinished([])
    setRunError('')
    setForm(next)
  }
  const reviewCalculation = async () => {
    if (pendingPreview.current || running.current || !period.campus || !validPeriod) return
    const request = {}
    pendingPreview.current = request
    setCheckingCandidates(true)
    setRunError('')
    try {
      const preview = await fetchPayrollCandidates(period)
      if (pendingPreview.current !== request) return
      const coachIds = form.all ? preview.list.map(coach => coach.id) : form.coaches
      if (!coachIds.length) {
        setBatchResults([])
        setProgress(null)
        setUnfinished(form.all ? preview.unfinished ?? [] : [])
        setRunError('本期沒有可結算項目')
        return
      }
      const eligibleCount = preview.list.filter(coach => coachIds.includes(coach.id)).length
      const restore = preview.restore_candidates?.filter(row => coachIds.includes(row.coach_id))
      const overlappingArchivedDraft = coachIds.filter(id => preview.overlapping_archived_draft_coach_ids?.includes(id)
        && !preview.locked_coach_ids.includes(id) && !preview.blocked_archive_coach_ids?.includes(id)
        && !restore?.some(row => row.coach_id === id))
        .map(id => campusCoaches.get(id) ?? preview.list.find(row => row.id === id)?.name ?? '')
        .filter(Boolean)
      const singleCoach = !form.all && coachIds.length === 1
      const alreadyPaid = singleCoach && preview.paid_coach_ids?.includes(coachIds[0]) === true
      const emptyDraft = singleCoach && !alreadyPaid && eligibleCount === 0
        && Array.isArray(preview.locked_coach_ids) && !preview.locked_coach_ids.includes(coachIds[0])
        && !preview.blocked_archive_coach_ids?.includes(coachIds[0])
      setReview({
        input: { ...period, mode: 'coaches', coach_ids: coachIds },
        campusName: activeCampuses.find(campus => campus.id === period.campus)?.name ?? '',
        periods: [period.period_start + '～' + period.period_end],
        eligibleCount,
        alreadyPaid,
        emptyDraft: emptyDraft || undefined,
        restore,
        overlappingArchivedDraft,
        unfinished: form.all ? preview.unfinished : undefined,
      })
    } catch (error) {
      if (pendingPreview.current !== request) return
      const reply = (error as AxiosError<{ msg?: string; detail?: string }>)?.response?.data
      setRunError(reply?.msg || reply?.detail || '無法核對本期可結算人數，請再試一次。')
    } finally {
      if (pendingPreview.current === request) {
        pendingPreview.current = null
        setCheckingCandidates(false)
      }
    }
  }
  const reviewDrafts = () => {
    if (!selectedCampusId || pendingPreview.current) return
    const drafts = statements.filter(row => selectedDrafts.includes(row.id) && row.campus === selectedCampusId)
    if (!drafts.length) return
    setReview({
      input: { mode: 'drafts', campus: selectedCampusId, statement_ids: drafts.map(row => row.id) },
      campusName: drafts[0].campus_name,
      periods: [...new Set(drafts.map(row => row.period_start + '～' + row.period_end))],
      eligibleCount: drafts.length,
    })
  }
  const selectedCampusId = Number(form.campus) || statements.find(row => selectedDrafts.includes(row.id))?.campus
  const selectDraft = (row: PayrollStatement) => row.status === 'draft' && <input
    type="checkbox" aria-label={`選取草稿 ${row.id}`} checked={selectedDrafts.includes(row.id)}
    disabled={run.isPending || (selectedCampusId != null && row.campus !== selectedCampusId)}
    onChange={event => {
      const checked = event.target.checked
      setSelectedDrafts(current => checked ? [...current, row.id] : current.filter(id => id !== row.id))
    }} />
  const batchLabels = { calculated: '草稿已儲存', skipped_locked: '薪資已鎖定，略過',
    missing_rule: '缺薪資規則', not_accessible: '無法存取，略過', no_work: '本期沒有可結算項目', failed: '計算失敗',
    restore_confirmation_required: '須重新確認還原', archive_blocked: '封存薪資單無法還原' }
  const payrollResorts = (row: PayrollStatement) => (
    <p className="text-xs text-gray-600 dark:text-gray-300">雪場：{row.resort_summary?.join('、') || '未留存'}</p>
  )
  const lineSource = (line: PayrollLine) => {
    const source = line.display_context
    const textClass = 'mt-1 break-words text-xs text-gray-600 dark:text-gray-300'
    if (line.line_type === 'course') {
      return <p className={textClass}>雪場：{source?.resort_name || '未留存'}</p>
    }
    if (line.line_type === 'referral') {
      // The API returns Taipei time and omits the clock for date-only imports.
      const ordered = source?.ordered_at?.slice(0, 16).replace('T', ' ')
      return <dl className={textClass}>
        {source && 'order_number' in source && <>
          <div><dt className="inline font-medium">訂單編號：</dt><dd className="inline">{source.order_number || '未留存'}</dd></div>
          <div><dt className="inline font-medium">{ordered ? '下單時間：' : '下單日期：'}</dt><dd className="inline">{ordered || source.ordered_date || '未留存'}</dd></div>
        </>}
        <div><dt className="inline font-medium">上課日期：</dt><dd className="inline">{source?.lesson_date || '未留存'}</dd></div>
        <div><dt className="inline font-medium">完課日期：</dt><dd className="inline">{source?.referral_completion_date || '未留存'}</dd></div>
      </dl>
    }
    if (line.line_type === 'specified' || line.line_type === 'assistance') {
      return <p className={textClass}>{line.line_type === 'specified' ? '指定課程日期：' : '裝備協助日期：'}{source?.service_date || '未留存'}</p>
    }
    return null
  }
  const hasOverlappingStatements = useMemo(() => statements.some((item, index) => statements.slice(index + 1).some(other =>
    item.coach === other.coach && item.campus === other.campus &&
    item.period_start <= other.period_end && other.period_start <= item.period_end
  )), [statements])
  return <div className="space-y-5">{coachesError && <p role="alert" className="rounded-lg border border-red-300 bg-red-50 p-3 text-sm text-red-700 dark:border-red-800 dark:bg-red-950 dark:text-red-300">教練清單載入失敗，請重新整理後再操作薪資。</p>}<section className={cardClass}><h2 className="font-semibold text-gray-900 dark:text-white">計算教練薪資</h2><p className="mb-4 mt-1 text-xs text-gray-500 dark:text-gray-400">完成課程才列入；時薪、指定費、介紹費、裝備協助與主管加給會分開計算。</p><div className="grid items-end gap-3 md:grid-cols-5">
    <Field label="校區"><select className={inputClass} value={form.campus} disabled={run.isPending} onChange={e => {
      updateCalculationForm({ ...form, campus: e.target.value, coaches: [], all: false }); setSelectedDrafts([])
    }}><option value="">請選校區</option>{activeCampuses.map(c => <option key={c.id} value={c.id}>{c.name}</option>)}</select></Field>
    <div className="space-y-2">
      <Field label="教練"><select multiple size={4} className={inputClass} value={form.coaches.map(String)}
        disabled={!form.campus || coachesError || form.all || run.isPending}
        onChange={e => updateCalculationForm({ ...form, coaches: Array.from(e.currentTarget.selectedOptions, option => Number(option.value)) })}>
        {[...campusCoaches].map(([id, name]) => <option key={id} value={id}>{name}</option>)}
      </select></Field>
      <label className="flex items-center gap-2 text-sm"><input type="checkbox" aria-label="本校區全部" checked={form.all}
        disabled={!form.campus || run.isPending} onChange={e => updateCalculationForm({ ...form, all: e.target.checked })} />本校區全部</label>
    </div>
    <Field label="結算開始日"><input className={inputClass} type="date" value={form.period_start} onChange={e => updateCalculationForm({ ...form, period_start: e.target.value })} /></Field>
    <Field label="結算結束日"><input className={inputClass} type="date" value={form.period_end} onChange={e => updateCalculationForm({ ...form, period_end: e.target.value })} /></Field>
    <button disabled={(!form.all && !form.coaches.length) || !form.campus || !validPeriod || checkingCandidates || run.isPending}
      onClick={reviewCalculation} className="rounded-lg px-4 py-2 text-sm font-semibold text-white disabled:opacity-40" style={{ backgroundColor: PRIMARY }}>{run.isPending ? '計算中…' : checkingCandidates ? '核對名單中…' : '開始計算'}</button>
  </div>{candidatesError && <p role="alert" className="mt-3 text-sm text-red-700">無法核對本期可結算人數，按「開始計算」可再次核對。</p>}
    </section>
    {review && <div className="fixed inset-0 z-[80] grid place-items-center bg-black/50 p-4">
      <section role="dialog" aria-modal="true" aria-labelledby="payroll-confirm-title" ref={reviewDialog} tabIndex={-1}
        className="w-full max-w-md space-y-4 rounded-xl bg-white p-5 shadow-xl dark:bg-gray-900">
        <h2 id="payroll-confirm-title" className="font-semibold">確認計算薪資</h2>
        <div className="space-y-1 text-sm">
          <p>校區：{review.campusName}</p>
          {review.periods.map(value => <p key={value}>期間：{value}</p>)}
          {review.alreadyPaid && <p>這位教練在所選校區與期間的薪資單已發放，將略過。</p>}
          {!review.alreadyPaid && (review.emptyDraft ? <p>這位本期沒有可結算項目，仍要開空白草稿嗎？</p> : <>
            <p>{review.input.mode === 'drafts' ? '已選草稿' : '本期符合'} {review.eligibleCount} {review.input.mode === 'drafts' ? '張' : '位'}</p>
            {review.input.mode === 'coaches' && review.input.coach_ids.length !== review.eligibleCount &&
              <p>已選 {review.input.coach_ids.length} 位。沒有可結算項目的教練會列為略過。</p>}
          </>)}
        </div>
        {!!review.overlappingArchivedDraft?.length && (
          <div role="status" className="rounded-md bg-amber-50 p-3 text-sm text-amber-900 dark:bg-amber-950 dark:text-amber-200">
            <p>這位教練有刪過的草稿</p>
            <p>{review.overlappingArchivedDraft.join('、')}。舊草稿與所選期間部分重疊，確認後會另外開新單。</p>
          </div>
        )}
        {!!review.restore?.length && <div className="rounded-md bg-amber-50 p-3 text-sm text-amber-900 dark:bg-amber-950 dark:text-amber-200">
          <p>{review.restore.length} 位的草稿之前刪除過，確認後會還原並重新計算，原本的手動項目會一起回來</p>
          <ul className="mt-1 max-h-36 list-disc overflow-y-auto pl-5">
            {review.restore.map(row => <li key={row.coach_id}>{row.name}</li>)}
          </ul>
        </div>}
        <div className="flex justify-end gap-3">
          <button type="button" className="min-h-11 rounded border px-3" onClick={() => setReview(null)}>取消</button>
          <button type="button" className="min-h-11 rounded bg-violet-700 px-3 text-white" onClick={submit}>{review.emptyDraft ? '確認開空白草稿' : '確認計算'}</button>
        </div>
      </section>
    </div>}
    {(progress || runError) && <div ref={progressRef} className="space-y-2 scroll-mt-20">
      {progress && <p role="status" className="text-sm">已完成 {progress.complete}／{progress.total}</p>}
      {runError && <p role="alert" className="rounded-lg border border-red-300 bg-red-50 px-3 py-2 text-sm text-red-700 dark:border-red-800 dark:bg-red-950 dark:text-red-300">{runError}</p>}
    </div>}
    {unfinished.length > 0 && <section className={cardClass} aria-labelledby="payroll-unfinished-title" aria-live="polite">
      <h2 id="payroll-unfinished-title" className="mb-2 font-semibold">僅有未標記完課，所以沒算進來</h2>
      <ul className="space-y-1 text-sm">
        {unfinished.map(coach => <li key={coach.id}>{coach.name} · 未標記完課 {coach.count} 堂</li>)}
      </ul>
    </section>}
    {batchResults.length > 0 && <section className={cardClass} aria-label="批次計薪結果" aria-live="polite">
      <h2 className="mb-2 font-semibold">批次計薪結果</h2>
      <ul className="divide-y divide-gray-200 text-sm dark:divide-gray-700">
        {batchResults.map(row => <li key={row.statement_id ?? 'coach-' + row.coach_id} className="py-2">
          <span className="font-medium">{row.coach_name || (row.statement_id ? '薪資單 #' + row.statement_id : '所選教練 #' + row.coach_id)}</span>
          {row.coach_name && row.statement_id && <span> · 薪資單 #{row.statement_id}</span>}
          {row.period_start && <span> · {row.period_start}～{row.period_end}</span>}
          <span> · {row.status === 'skipped_locked' && row.statement_status
            ? (payrollLockedLabel[row.statement_status] || batchLabels[row.status]) + '，略過'
            : row.restored ? '草稿已還原並重新計算' : batchLabels[row.status]}</span>
          {row.unfinished_lesson_count != null && <span className="block text-gray-600 dark:text-gray-300">
            未標記完課 {row.unfinished_lesson_count} 堂</span>}
          {row.reason && row.status !== 'no_work' && row.status !== 'skipped_locked' &&
            <span className="block text-gray-600 dark:text-gray-300">{row.reason}</span>}
        </li>)}
      </ul>
    </section>}
    <section className={cardClass}>
      <div className="mb-2 flex justify-between"><h2 className="font-semibold text-gray-900 dark:text-white">薪資單</h2><span className="text-sm text-gray-500 dark:text-gray-400">共 {statements.length} 張，請逐張核對</span></div>
      {statements.some(row => row.status === 'draft') && <div className="mb-3 flex flex-wrap items-center gap-3">
        <button type="button" disabled={!selectedDrafts.length || !selectedCampusId || checkingCandidates || run.isPending}
          onClick={reviewDrafts}
          className="rounded-lg border border-violet-300 px-3 py-2 text-sm font-semibold text-violet-700 disabled:opacity-40 dark:text-violet-200">
          更新選取的草稿
        </button>
        <span className="text-sm text-gray-500">勾選同一校區的草稿，已選 {selectedDrafts.length} 張</span>
      </div>}
      {hasOverlappingStatements && <p role="alert" className="mb-3 rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-sm text-amber-900 dark:border-amber-800 dark:bg-amber-950 dark:text-amber-200">現有薪資單有重疊期間，同一堂課可能重複出現。請逐張核對，勿直接加總或發放。</p>}
      {isLoading ? <Loader2 className="animate-spin" /> : statements.length ? <>
        <div className="space-y-3 md:hidden">{statements.map(s => <article key={s.id} className="rounded-xl border border-gray-200 p-4 dark:border-gray-700">
          {s.status === 'draft' && <label className="mb-2 flex items-center gap-2 text-sm">{selectDraft(s)}選取草稿</label>}
          <div className="flex items-start justify-between gap-3"><div className="min-w-0"><h3 className="font-semibold text-gray-900 dark:text-white">{s.coach_name}</h3><p className="text-xs text-gray-500 dark:text-gray-400">{s.campus_name} · {s.period_start}～{s.period_end}</p></div><strong className="shrink-0 text-sm text-gray-900 dark:text-white">計薪基準 NT$ {s.total_amount.toLocaleString()}</strong></div>
          <dl className="mt-3 grid grid-cols-2 gap-2 text-sm"><div><dt className="text-xs text-gray-500 dark:text-gray-400">計薪時數</dt><dd>{teachingHours(s.lines)} 小時</dd></div><div><dt className="text-xs text-gray-500 dark:text-gray-400">課程薪資</dt><dd>NT$ {s.course_pay.toLocaleString()}</dd></div><div className="col-span-2"><dt className="text-xs text-gray-500 dark:text-gray-400">指定費、介紹費、協助與加給</dt><dd>NT$ {(s.specified_fees + s.referral_commission + s.assistance_pay + s.supervisor_allowance).toLocaleString()}</dd></div></dl>
          {payrollResorts(s)}
          <button className="mt-3 w-full rounded-lg border border-violet-200 px-3 py-2 text-sm font-semibold text-violet-700 dark:text-violet-300" onClick={() => setDetailId(s.id)}>查看明細</button>
        </article>)}</div>
        <div className="hidden overflow-x-auto md:block"><table className="w-full min-w-[780px] text-left text-sm"><thead className="text-xs text-gray-500 dark:text-gray-400"><tr><th className="py-2 pr-3">選取草稿</th><th className="py-2">教練／校區</th><th>期間</th><th>計薪時數</th><th>課程</th><th>指定＋介紹＋協助＋加給</th><th className="text-right">台幣計薪基準</th><th className="text-right">操作</th></tr></thead><tbody>{statements.map(s => <tr key={s.id} className="border-t border-gray-100 dark:border-gray-700"><td className="pr-3">{selectDraft(s)}</td><td className="py-3"><b>{s.coach_name}</b><p className="text-xs text-gray-500 dark:text-gray-400">{s.campus_name}</p>{payrollResorts(s)}</td><td>{s.period_start}～{s.period_end}</td><td>{teachingHours(s.lines)} 小時</td><td>NT$ {s.course_pay.toLocaleString()}</td><td>NT$ {(s.specified_fees + s.referral_commission + s.assistance_pay + s.supervisor_allowance).toLocaleString()}</td><td className="text-right font-bold">NT$ {s.total_amount.toLocaleString()}</td><td className="text-right"><button className="whitespace-nowrap rounded-lg border border-violet-200 px-3 py-1 text-violet-700 dark:text-violet-300" onClick={() => setDetailId(s.id)}>查看明細</button></td></tr>)}</tbody></table></div>
      </> : <Empty text="尚無薪資單。選擇校區、教練與期間後開始計算。" />}
    </section>
    {detail && <section ref={detailRef} className={`${cardClass} scroll-mt-20`} aria-label="薪資明細">
      <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between"><h2 className="font-semibold text-gray-900 dark:text-white">{detail.coach_name} · {detail.period_start}～{detail.period_end}</h2><button onClick={() => setDetailId(null)} className="self-end rounded-lg px-3 py-2 text-sm text-gray-600 hover:bg-gray-100 dark:text-gray-300 dark:hover:bg-gray-700 sm:self-auto">關閉</button></div>
      <p className="mt-2 text-sm font-medium text-gray-900 dark:text-white">狀態：{({ draft: '草稿（可修改）', review: '待教練確認（已鎖定）', confirmed: '已確認（已鎖定）', paid: '已發放（已鎖定）' } as Record<string, string>)[detail.status] || detail.status}</p>
      <PayrollSettlementPanel key={`settlement-${detail.id}-${detail.total_amount}-${detail.settlement_snapshot?.reviewed_at}`} statement={detail}/>
      {currentClientCode() === 'snowland' && ['confirmed', 'paid'].includes(detail.status) &&
        <PayrollCourseSupplements key={detail.id} statementId={detail.id} />}
      <PayrollReviewActions key={`${detail.id}-${detail.review_token}-${detail.status}-${detail.settlement_snapshot?.reviewed_at}`} statement={detail} />
      <PayrollDocumentPanel key={`document-${detail.id}-${detail.document_digest}-${detail.signed_at}`} statement={detail} />
      <p className="my-2 text-xs text-gray-500 dark:text-gray-400">計薪合計 {teachingHours(detail.lines)} 小時（不等於實際排課時數）。以下為扣款前台幣計薪明細；實領請看「稅金與發放幣別」。介紹費以折扣後課程費計算。系統項目請調整規則後重新計算，草稿的手動項目可編輯或刪除。</p>
      {detail.status === 'draft' && <button type="button" disabled={removePayroll.isPending || addManual.isPending} className="mb-2 min-h-10 rounded-lg border border-red-300 px-3 py-2 text-sm font-medium text-red-700 disabled:opacity-40 dark:border-red-800 dark:text-red-300" onClick={() => setPendingDelete({ lineId: null, label: `${detail.coach_name} ${detail.period_start}～${detail.period_end}` })}>刪除這張草稿薪資單</button>}
      {pendingDelete && <div role="alert" className="my-3 rounded-lg border border-red-300 bg-red-50 p-4 text-sm text-red-900 dark:border-red-800 dark:bg-red-950 dark:text-red-200">
        <p className="break-words font-semibold">確認刪除：{pendingDelete.label}？</p>
        <p className="mt-1">{pendingDelete.lineId === null ? '這張草稿與明細將封存。日後選擇相同教練、校區與期間，按「開始計算」並確認後，可還原草稿與原手動項目，再重新計算。' : '只移除此手動項目，應付合計會一起更新。'}</p>
        <div className="mt-3 flex flex-wrap gap-3">
          <button type="button" ref={deleteConfirmRef} disabled={removePayroll.isPending} className="min-h-11 rounded-lg border border-gray-300 bg-white px-4 py-2 text-gray-800 dark:border-gray-600 dark:bg-gray-800 dark:text-white" onClick={() => setPendingDelete(null)}>保留，不刪除</button>
          <button type="button" disabled={removePayroll.isPending} className="min-h-11 rounded-lg bg-red-600 px-4 py-2 font-semibold text-white disabled:opacity-40" onClick={() => removePayroll.mutate()}>{removePayroll.isPending ? '刪除中…' : '確認刪除'}</button>
        </div>
      </div>}
      <div className="mt-3 space-y-2 md:hidden">{detail.lines?.map(line => <div key={line.id} className="rounded-lg border border-gray-200 p-3 text-sm dark:border-gray-700"><div className="flex items-start justify-between gap-3"><span className="min-w-0 break-words">{displayPayrollDescription(line.description)}</span><strong className="shrink-0">NT$ {line.total_amount.toLocaleString()}</strong></div><p className="mt-1 text-xs text-gray-500 dark:text-gray-400">{line.line_type === 'referral' ? `NT$ ${Number(line.unit_amount).toLocaleString()} × ${line.quantity}%` : `${line.quantity}${line.line_type === 'course' || line.line_type === 'assistance' ? ' 小時' : ' 項'} × NT$ ${Number(line.unit_amount).toLocaleString()}`}</p>{payrollHoursNote(line) && <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">{payrollHoursNote(line)}</p>}{lineSource(line)}{adjustmentActions(line)}</div>)}</div>
      <div className="mt-3 hidden overflow-x-auto md:block"><table className="w-full text-left text-sm"><thead><tr className="text-gray-500"><th className="py-2">項目</th><th>計算</th><th className="text-right">金額</th></tr></thead><tbody>{detail.lines?.map(line => <tr key={line.id} className="border-t border-gray-100 dark:border-gray-700"><td className="py-2">{displayPayrollDescription(line.description)}{payrollHoursNote(line) && <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">{payrollHoursNote(line)}</p>}{lineSource(line)}{adjustmentActions(line)}</td><td>{line.line_type === 'referral' ? `NT$ ${Number(line.unit_amount).toLocaleString()} × ${line.quantity}%` : `${line.quantity}${line.line_type === 'course' || line.line_type === 'assistance' ? ' 小時' : ' 項'} × NT$ ${Number(line.unit_amount).toLocaleString()}`}</td><td className="text-right">NT$ {line.total_amount.toLocaleString()}</td></tr>)}</tbody></table></div>
      {!detail.lines?.length && <p className="mt-3 text-sm text-amber-700 dark:text-amber-300">這張薪資單沒有課程明細。請核對期間內是否有已完成課程及對應薪資規則。</p>}
      <p className="mt-3 text-right font-semibold text-gray-900 dark:text-white">扣款前台幣計薪合計 NT$ {detail.total_amount.toLocaleString()}</p>
      {detail.status === 'draft' && <div className="mt-4 grid gap-2 border-t border-gray-200 pt-4 dark:border-gray-700 sm:grid-cols-[1fr_150px_auto]"><input ref={manualInputRef} aria-label="手動薪資項目說明" className={inputClass} placeholder="項目說明，例如本月日文協助費" value={manual.description} onChange={e => setManual({ ...manual, description: e.target.value })} /><input aria-label="手動薪資項目金額" className={inputClass} type="number" step="1" placeholder="金額，可填負數" value={manual.amount} onChange={e => setManual({ ...manual, amount: e.target.value })} /><div className="flex flex-wrap gap-2"><button disabled={!manual.description.trim() || !manual.amount || !Number.isInteger(Number(manual.amount)) || Number(manual.amount) === 0 || addManual.isPending || removePayroll.isPending} onClick={() => addManual.mutate()} className="min-h-11 rounded-lg bg-violet-600 px-4 py-2 text-sm font-semibold text-white disabled:opacity-40">{addManual.isPending ? '儲存中…' : manual.lineId !== null ? '儲存手動項目' : '新增手動項目'}</button>{manual.lineId !== null && <button type="button" disabled={addManual.isPending} className="min-h-11 px-3 text-sm text-gray-600 dark:text-gray-300" onClick={() => setManual({ description: '', amount: '', lineId: null })}>取消編輯</button>}</div></div>}
    </section>}
  </div>
}

type EvaluationSearch = EvaluationDateFilters & { search: string }
const evaluationDateLabels = { ordered: '下單日期', lesson: '上課日期' }

function EvaluationFilterForm({ dateFilters, search, apply, reset }: {
  dateFilters: EvaluationDateFilters
  search: string
  apply: (filters: EvaluationSearch) => void
  reset: () => void
}) {
  const [start, setStart] = useState(dateFilters.date_from || '')
  const [end, setEnd] = useState(dateFilters.date_to || '')
  return <form className="mb-4 grid grid-cols-2 items-end gap-3 sm:flex sm:flex-wrap" onSubmit={event => {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    apply({ date_field: form.get('date_field') === 'lesson' ? 'lesson' : 'ordered',
      date_from: start || null, date_to: end || null, search: String(form.get('search') || '').trim() })
  }} onReset={() => {
    setStart(dateFilters.date_from || '')
    setEnd(dateFilters.date_to || '')
    reset()
  }}>
    <label className="col-span-2 text-sm font-medium text-gray-900 dark:text-white">日期依據
      <select name="date_field" defaultValue={dateFilters.date_field} className={`${inputClass} mt-1 block min-h-11`}>
        <option value="ordered">下單日期</option><option value="lesson">上課日期</option>
      </select>
    </label>
    <label className="text-sm font-medium text-gray-900 dark:text-white">開始日期
      <input type="date" required max={end || undefined} value={start} onChange={event => setStart(event.target.value)} className={`${inputClass} mt-1 block min-h-11`} />
    </label>
    <label className="text-sm font-medium text-gray-900 dark:text-white">結束日期
      <input type="date" required min={start || undefined} value={end} onChange={event => setEnd(event.target.value)} className={`${inputClass} mt-1 block min-h-11`} />
    </label>
    <label className="col-span-2 min-w-0 text-sm font-medium text-gray-900 dark:text-white">訂單編號或學員姓名
      <input type="search" name="search" defaultValue={search} className={`${inputClass} mt-1 block min-h-11`} />
    </label>
    <button type="submit" className="min-h-11 rounded-lg bg-violet-700 px-3 py-2 text-sm font-semibold text-white">套用篩選</button>
    <button type="reset" className="min-h-11 rounded-lg border px-3 py-2 text-sm dark:border-gray-600">恢復預設</button>
  </form>
}

function EvaluationsPanel({ coachView = false }: { coachView?: boolean }) {
  const qc = useQueryClient()
  const [searchParams] = useSearchParams()
  const evaluationsUrl = useSiteLink(coachView ? '/console/my/evaluations' : '/console/evaluations')
  const booking = searchParams.get('booking')
  const [evaluationDate, setEvaluationDate] = useState('')
  const [filters, setFilters] = useState<EvaluationSearch>()
  const [pagination, setPagination] = useState({ booking, page: 1 })
  const page = pagination.booking === booking ? pagination.page : 1
  const client = currentClientCode()
  const campus = window.localStorage.getItem(campusScopeKey(client)) || 'all'
  const params = booking ? { booking, page } : { ...filters, page }
  const { data, isLoading, isPlaceholderData, isError, refetch } = useQuery<EvaluationPage>({
    queryKey: [coachView ? 'coach' : 'admin', 'evaluations', client, campus, coachView ? null : params],
    queryFn: async () => coachView ? { list: await fetchCoachEvaluations() } : fetchEvaluations(params),
    placeholderData: coachView ? undefined : keepPreviousData,
  })
  const rubricKey = ['assessment-rubric', client, coachView]
  const rubric = useQuery({ queryKey: rubricKey, queryFn: () => fetchAssessmentRubric(coachView) })
  const visibleRows = (isPlaceholderData ? [] : data?.list || []).filter(row => (!booking || String(row.booking) === booking)
    && (!coachView || booking || !evaluationDate || row.course_date?.slice(0, 10) === evaluationDate))
  const dateFilters = !coachView && !booking ? data?.date_filters : undefined
  const dateGroups = new Map<string, Evaluation[]>()
  if (dateFilters) {
    for (const row of visibleRows) {
      const date = dateFilters.date_field === 'ordered' ? row.order_date || '日期未提供' : row.course_date
      const group = dateGroups.get(date)
      if (group) group.push(row)
      else dateGroups.set(date, [row])
    }
  }
  const emptyText = booking ? '這堂課目前沒有可查看的學員評量。' : coachView
    ? evaluationDate ? '選擇的上課日期沒有學員評量。' : '目前沒有自己的已完課學員評量。'
    : dateFilters ? '這個日期範圍與搜尋條件沒有符合的學員評量。' : '尚無課程評量。課程建立學員資料後即可開始填寫。'
  const currentPage = data?.page || 1
  const totalPages = data?.total_pages || 0
  const renderCards = (rows: Evaluation[]) => <div className="grid gap-3 xl:grid-cols-2">{rows.map(row =>
    <EvaluationCard key={`${row.id}-${Boolean(row.completed_at)}`} row={row} coachView={coachView} rubric={rubric.data}
      albumUrl={dateFilters ? `${evaluationsUrl}?booking=${row.booking}` : undefined} />)}</div>
  return <section className={cardClass}>
    <h2 className="font-semibold text-gray-900 dark:text-white">{booking ? '這堂課的學員評量' : '學員進度與課程紀錄'}</h2>
    <p className="mb-4 mt-1 text-xs text-gray-500 dark:text-gray-400">{coachView ? '每堂開始後可以儲存私人草稿。整組課程結束後，可分開送出評量和確認完課。私人草稿只有教練端與授權後台可查看。' : '評量依角色開放填寫；行政可查看內容並補上照片／影片，不更改教學紀錄。'}</p>
    {booking && <Link to={evaluationsUrl} className="mb-3 inline-flex min-h-11 items-center text-sm font-semibold text-violet-700 hover:underline dark:text-violet-300">查看全部評量</Link>}
    {booking && /^\d+$/.test(booking) && <CoachCourseAlbum key={booking} bookingId={Number(booking)} coachView={coachView} />}
    {!coachView && client === 'snowland' && booking && /^\d+$/.test(booking) &&
      <ScopedLessonTeachingContent key={booking} booking={Number(booking)} client={client} coachView={false} />}
    {dateFilters && <EvaluationFilterForm
      key={JSON.stringify([client, campus, dateFilters, filters?.search])}
      dateFilters={dateFilters} search={filters?.search || ''}
      apply={value => { setFilters(value); setPagination({ booking, page: 1 }) }}
      reset={() => { setFilters(undefined); setPagination({ booking, page: 1 }) }} />}
    {!booking && !dateFilters && visibleRows.length > 0 && <div className="mb-3 flex flex-wrap gap-2">
      {[...new Map(visibleRows.map(row => [row.booking, row])).values()].map(row =>
        <Link key={row.booking} className="inline-flex min-h-11 items-center rounded-lg border border-violet-200 px-3 text-sm font-semibold text-violet-700 dark:text-violet-200"
          to={`${evaluationsUrl}?booking=${row.booking}`}>課程相簿：{row.course_date} · {row.order_number}</Link>)}
    </div>}
    {coachView && !booking && <div className="mb-4 flex flex-wrap items-end gap-2">
      <label className="text-sm font-medium text-gray-900 dark:text-white">依上課日期找評量
        <input aria-label="依上課日期找評量" type="date" value={evaluationDate} onChange={event => setEvaluationDate(event.target.value)} className="mt-1 block min-h-11 rounded-lg border border-gray-300 bg-white px-3 dark:border-gray-600 dark:bg-gray-800" />
      </label>
      {evaluationDate && <button type="button" onClick={() => setEvaluationDate('')} className="min-h-11 px-3 text-sm text-violet-700 dark:text-violet-300">顯示全部日期</button>}
    </div>}
    {rubric.data?.can_edit && <AssessmentSettings config={rubric.data} onSaved={value => qc.setQueryData(rubricKey, value)} reload={rubric.refetch} />}
    {rubric.isError && <p role="alert" className="mb-3 text-sm text-red-700 dark:text-red-300">技術評量設定載入失敗。<button type="button" onClick={() => void rubric.refetch()} className="ml-2 min-h-11 underline">重試</button></p>}
    {coachView && (!booking || /^\d+$/.test(booking)) &&
      <CoachCourseCompletionPanel client={client} booking={booking} date={evaluationDate} rubric={rubric.data} evaluationsUrl={evaluationsUrl} />}
    {isLoading || isPlaceholderData ? <Loader2 aria-label="載入評量" className="animate-spin" /> : isError ? <div role="alert" className="rounded-lg border border-red-200 bg-red-50 p-4 text-sm text-red-700 dark:border-red-800 dark:bg-red-900/20 dark:text-red-300"><p>評量載入失敗，請重新載入。</p><button type="button" onClick={() => void refetch()} className="mt-3 min-h-11 rounded-lg border border-red-300 px-3 py-2 font-semibold dark:border-red-700">重新載入</button></div> : <>
      {!visibleRows.length ? <Empty text={emptyText} /> : dateFilters ? <div className="space-y-5">{[...dateGroups].map(([date, rows]) =>
        <section key={date}>
          <h3 className="mb-2 border-b border-gray-200 pb-2 text-sm font-semibold text-gray-900 dark:border-gray-700 dark:text-white">{evaluationDateLabels[dateFilters.date_field]} {date}</h3>
          {renderCards(rows)}
        </section>)}</div> : renderCards(visibleRows)}
      {data?.page && <nav aria-label="評量分頁" className="mt-4 flex flex-wrap items-center gap-2 text-sm text-gray-700 dark:text-gray-300">
        <span>共 {data.total} 筆評量</span>
        {totalPages > 1 && <>
          <button type="button" disabled={currentPage <= 1} onClick={() => setPagination({ booking, page: currentPage - 1 })} className="min-h-11 rounded-lg border px-3 py-1.5 disabled:opacity-40">上一頁</button>
          <span>{currentPage} / {totalPages}</span>
          <button type="button" disabled={currentPage >= totalPages} onClick={() => setPagination({ booking, page: currentPage + 1 })} className="min-h-11 rounded-lg border px-3 py-1.5 disabled:opacity-40">下一頁</button>
        </>}
      </nav>}
    </>}
  </section>
}

function CoachCourseCompletionPanel({ client, booking, date, rubric, evaluationsUrl }: {
  client: string; booking: string | null; date: string; rubric?: RubricConfig; evaluationsUrl: string
}) {
  const qc = useQueryClient()
  const notify = useNotification()
  const queryKey = ['coach', 'course-completion', client, booking]
  // 不自動重抓：課程開始或結束後，由使用者按「重新整理」取得最新完課狀態。
  const courses = useQuery({
    queryKey,
    queryFn: () => fetchCoachCourseCompletion(booking),
  })
  const confirm = useMutation({
    mutationFn: confirmCoachCourseCompletion,
    onSuccess: async response => {
      notify.success(response.msg)
      await Promise.all([
        qc.invalidateQueries({ queryKey: ['coach', 'course-completion', client] }),
        qc.invalidateQueries({ queryKey: ['lesson-content', client] }),
        qc.invalidateQueries({ queryKey: ['coach', 'evaluations'] }),
        qc.invalidateQueries({ queryKey: ['admin', 'orders'] }),
        qc.invalidateQueries({ queryKey: ['admin', 'evaluations'] }),
        qc.invalidateQueries({ queryKey: ['admin', 'payroll'] }),
      ])
    },
    onError: (error: any) => {
      notify.error(error?.response?.data?.msg || '完課確認失敗，請稍後再試')
      void courses.refetch()
    },
  })
  const visibleCourses = courses.data?.filter(course => booking || !date || course.sessions.some(session => session.date === date)) || []
  return <section aria-label="課程完課確認" className="mb-5 space-y-3">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h3 className="font-semibold">課程完課確認</h3>
      <button type="button" disabled={courses.isFetching} onClick={() => void courses.refetch()}
        className="min-h-11 rounded-lg border border-gray-300 px-3 py-1.5 text-sm text-gray-700 disabled:opacity-40 dark:border-gray-600 dark:text-gray-200">
        {courses.isFetching && !courses.isLoading ? '更新中…' : '重新整理'}
      </button>
    </div>
    {courses.isLoading && <Loader2 aria-label="載入完課確認" className="animate-spin" />}
    {courses.isError && <p role="alert" className="text-sm text-red-700 dark:text-red-300">無法載入完課狀態。<button type="button" onClick={() => void courses.refetch()} className="ml-2 min-h-11 underline">重試</button></p>}
    {!courses.isLoading && !courses.isError && !visibleCourses.length && <p className="text-sm text-gray-500 dark:text-gray-400">目前沒有待確認完課的課程。</p>}
    {visibleCourses.some(course => course.completion_evidence_mode) &&
      <p className="text-sm text-gray-600 dark:text-gray-300">到上課時間後，可逐堂點「開始課程」填寫。整組課程結束後，請依課組顯示的完課方式確認完成。</p>}
    {visibleCourses.map(course => <section key={course.reservation_id} className="space-y-3 rounded-xl border border-gray-200 p-3 dark:border-gray-700">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <h4 className="break-words font-semibold">{course.order_number}{course.course_name && ` · ${course.course_name}`}</h4>
          {course.completion_evidence_mode === undefined && <p className="mt-1 text-sm text-gray-600 dark:text-gray-300">{course.sessions.map(session => `${session.date} ${session.start_time.slice(0, 5)}–${session.end_time.slice(0, 5)}`).join('、')}</p>}
          {course.completion_evidence_mode && <p className="mt-2 text-sm text-gray-600 dark:text-gray-300">{completionEvidenceLabels[course.completion_evidence_mode]}</p>}
          {course.blocked_reason && <p className="mt-2 text-sm text-gray-600 dark:text-gray-300">{course.blocked_reason}</p>}
          {course.completed && <p className="mt-2 text-sm text-emerald-800 dark:text-emerald-200">已確認完課</p>}
        </div>
        {!course.completed && <button type="button" disabled={confirm.isPending || Boolean(course.blocked_reason)
          || course.sessions.some(session => session.completion_missing?.length)}
          onClick={() => confirm.mutate(course.reservation_id)}
          className="min-h-11 rounded-lg bg-violet-600 px-3 py-2 text-sm font-semibold text-white disabled:opacity-40">
          {confirm.isPending && confirm.variables === course.reservation_id ? '處理中…' : '確認已授課完成'}
        </button>}
      </div>
      {course.sessions.some(session => session.completion_missing?.length) && <ul aria-label="各堂完課缺件" className="space-y-1 text-sm text-amber-800 dark:text-amber-300">
        {course.sessions.filter(session => session.completion_missing?.length).map(session => (
          <li key={session.id}>{session.date} {session.start_time.slice(0, 5)} 缺少{session.completion_missing?.join('、')}</li>
        ))}
      </ul>}
      {course.completion_evidence_mode === undefined && course.sessions.filter(session => !session.can_save_draft && session.draft_blocked_reason
        && (booking ? String(session.id) === booking : !date || session.date === date)).map(session =>
        <p key={session.id} className="text-sm text-gray-600 dark:text-gray-300">
          {session.date} {session.start_time.slice(0, 5)} · {session.draft_blocked_reason}
        </p>)}
      {course.completion_evidence_mode === undefined && course.evaluations.filter(row => booking ? String(row.booking) === booking : !date || row.course_date === date).map(row =>
        <EvaluationCard key={`${row.booking}-${row.member}-${Boolean(row.completed_at)}`} row={row} coachView rubric={rubric} pendingCourseCanSubmit={!course.blocked_reason} />)}
      {course.completion_evidence_mode !== undefined && course.sessions.filter(session => booking ? String(session.id) === booking : !date || session.date === date).map(session => {
        const timeslot = `${session.date} ${session.start_time.slice(0, 5)}–${session.end_time.slice(0, 5)}`
        if (course.completed || !session.can_save_draft) return (
          <div key={session.id} className="space-y-2">
            <p className="text-sm text-gray-600 dark:text-gray-300">{timeslot}{!course.completed && session.draft_blocked_reason && ` · ${session.draft_blocked_reason}`}</p>
            {course.completed && client === 'snowland' && booking && <ScopedLessonTeachingContent booking={session.id} client={client} coachView readOnly />}
          </div>
        )
        const evaluations = course.evaluations.filter(row => row.booking === session.id)
        const hasDraft = evaluations.some(row => row.is_coach_draft)
        const allSubmitted = evaluations.length > 0 && evaluations.every(row => row.completed_at)
        const action = allSubmitted ? '查看評量' : hasDraft ? '繼續填寫評量' : '開始課程'
        return <details key={session.id} className="group/lesson rounded-lg border border-gray-200 dark:border-gray-700">
          <summary className="flex min-h-11 cursor-pointer list-none flex-wrap items-center justify-between gap-x-3 gap-y-1 rounded-lg px-3 py-2 text-sm marker:content-none focus-visible:outline-violet-600 [&::-webkit-details-marker]:hidden">
            <span>{timeslot}</span>
            <span className="font-semibold text-violet-700 group-open/lesson:hidden dark:text-violet-300">{action}</span>
            <span className="hidden font-semibold text-violet-700 group-open/lesson:inline dark:text-violet-300">收合本堂評量</span>
          </summary>
          <div className="space-y-3 p-3 pt-1">
            {session.teaching_content !== undefined && !allSubmitted && <p className="text-sm text-gray-600 dark:text-gray-300">請記下本堂教學內容，評語可以留白。課後請準備本堂的私有照片，影片選填。</p>}
            {session.teaching_content !== undefined &&
              <LessonTeachingContent client={client} booking={session.id} coachView initial={session.teaching_content} />}
            {session.has_private_photo !== undefined && <div className="flex flex-wrap items-center gap-x-3 text-sm">
              <p className={session.has_private_photo ? 'text-emerald-700 dark:text-emerald-300' : 'text-amber-800 dark:text-amber-300'}>
                {session.has_private_photo ? '本堂已有私有照片。' : '本堂尚缺至少一張私有照片。'}
              </p>
              {!booking && <Link to={`${evaluationsUrl}?booking=${session.id}`} className="inline-flex min-h-11 items-center font-semibold text-violet-700 hover:underline dark:text-violet-300">開啟本堂相簿</Link>}
            </div>}
            {!evaluations.length && <p className="text-sm text-gray-600 dark:text-gray-300">這堂課目前沒有可填寫的學員評量。</p>}
            {evaluations.map(row => (
              <EvaluationCard key={`${row.member}-${Boolean(row.completed_at)}`} row={row} coachView rubric={rubric}
                pendingCourseCanSubmit={!course.blocked_reason} notesOptional
                initiallyEditing={evaluations.length === 1 && row.can_edit_assessment && !row.completed_at} />
            ))}
          </div>
        </details>
      })}
    </section>)}
  </section>
}

function EvaluationDisplayNameEditor({ member, name, coachView }: { member: number; name: string | null; coachView: boolean }) {
  const qc = useQueryClient()
  const notify = useNotification()
  const [draft, setDraft] = useState<string>()
  const save = useMutation({
    mutationFn: (value: string) => saveEvaluationDisplayName(member, value, coachView),
    onSuccess: async () => {
      await Promise.all([
        qc.invalidateQueries({ queryKey: ['coach', 'evaluations'] }),
        qc.invalidateQueries({ queryKey: ['coach', 'course-completion'] }),
        qc.invalidateQueries({ queryKey: ['admin', 'evaluations'] }),
      ])
      setDraft(undefined)
      notify.success('學員顯示名已儲存')
    },
    onError: (error: AxiosError<{ evaluation_display_name?: string; detail?: string; msg?: string }>) => {
      const data = error.response?.data
      notify.error(data?.evaluation_display_name || data?.detail || data?.msg || '學員顯示名未儲存，請稍後再試')
    },
  })
  if (draft === undefined) return <button type="button" onClick={() => setDraft(name || '')}
    className="min-h-11 text-xs font-semibold text-violet-700 hover:underline dark:text-violet-300">編輯學員顯示名</button>
  const tooLong = Array.from(draft.trim()).length > 60
  return <form className="mt-3 space-y-2" onSubmit={event => {
    event.preventDefault()
    if (!save.isPending && !tooLong) save.mutate(draft.trim())
  }}>
    <Field label="學員顯示名"><input autoFocus className={inputClass} value={draft} disabled={save.isPending}
      onChange={event => setDraft(event.target.value)} aria-invalid={tooLong} /></Field>
    <p className="text-xs text-gray-600 dark:text-gray-300">{tooLong ? '評量顯示名最多 60 字。' : '留空會恢復原本的顯示名稱。'}</p>
    <div className="flex flex-wrap gap-2">
      <button type="submit" disabled={save.isPending || tooLong} className="min-h-11 rounded-lg bg-violet-600 px-3 text-xs font-semibold text-white disabled:opacity-40">{save.isPending ? '儲存中…' : '儲存顯示名'}</button>
      <button type="button" disabled={save.isPending} onClick={() => setDraft(undefined)} className="min-h-11 px-3 text-xs text-gray-700 dark:text-gray-200">取消</button>
    </div>
  </form>
}

function EvaluationCard({ row, coachView = false, rubric, albumUrl, pendingCourseCanSubmit, initiallyEditing = false, notesOptional = false }: {
  row: Evaluation | PendingEvaluation; coachView?: boolean; rubric?: RubricConfig; albumUrl?: string; pendingCourseCanSubmit?: boolean
  initiallyEditing?: boolean; notesOptional?: boolean
}) {
  const qc = useQueryClient(); const notify = useNotification()
  const canEditAssessment = row.can_edit_assessment === true
  const pendingCourse = pendingCourseCanSubmit !== undefined
  const canSubmit = pendingCourseCanSubmit ?? true
  const canSaveDraft = coachView && canEditAssessment && !row.completed_at
  const canOpenEditor = canSubmit || canSaveDraft
  const rating = Number(row.self_assessment?.satisfaction_rating)
  const hasRating = Number.isInteger(rating) && rating >= 1 && rating <= 5
  const feedback = typeof row.self_assessment?.satisfaction_feedback === 'string' ? row.self_assessment.satisfaction_feedback : ''
  const [editing, setEditing] = useState(initiallyEditing)
  const [notes, setNotes] = useState(row.coach_notes || '')
  const [progress, setProgress] = useState(learningProgressToText(row.learning_progress || {}))
  const [selectedTrails, setSelectedTrails] = useState<string[]>(Array.isArray(row.trail_names) ? row.trail_names : [])
  const [extraTrails, setExtraTrails] = useState('')
  const trailOptions = Array.from(new Set([...(row.available_trails || []), ...(row.trail_names || []), ...selectedTrails]))
  const trails = Array.from(new Set([...selectedTrails, ...extraTrails.split(/[、,\n]/).map(value => value.trim()).filter(Boolean)]))
  const [mediaUrl, setMediaUrl] = useState('')
  const [mediaType, setMediaType] = useState<'photo' | 'video'>('photo')
  const [uploading, setUploading] = useState(false)
  const [skillEntries, setSkillEntries] = useState<SkillEntries>(row.skill_snapshot?.entries || {})
  const [savedDraftContent, setSavedDraftContent] = useState<string>()
  const hasDraft = row.is_coach_draft || savedDraftContent !== undefined
  const formContent = JSON.stringify([notes, progress, trails, skillEntries])
  const storedContent = savedDraftContent ?? JSON.stringify([
    row.coach_notes || '', learningProgressToText(row.learning_progress || {}), row.trail_names || [], row.skill_snapshot?.entries || {},
  ])
  const draftChanged = formContent !== storedContent
  const skillConfig = row.skill_snapshot || rubric
  const hasSkills = Object.values(skillEntries).some(entry => Object.keys(entry.scores).length || entry.next_steps.length)
  const skillChanged = JSON.stringify(skillEntries) !== JSON.stringify(row.skill_snapshot?.entries || {})
  const hasProgress = Object.values(learningProgressFromText(progress)).some(value => value.trim())
  const hasTrails = trails.length > 0
  const trailError = trails.length > 100 ? '完成雪道最多100條，請減少後再儲存。' : trails.some(name => name.length > 120) ? '每條雪道名稱最多120字，請縮短後再儲存。' : ''
  const canComplete = canEditAssessment ? Boolean(notes.trim() || hasProgress || hasTrails || hasSkills) && !trailError : Boolean(mediaUrl.trim())
  const mediaUrlError = mediaUrl.trim() && (() => {
    try { const url = new URL(mediaUrl.trim()); return !['http:', 'https:'].includes(url.protocol) || !url.hostname }
    catch { return true }
  })()
  const save = useMutation({ mutationFn: async (action: 'draft' | 'submit') => {
    const learning_progress = learningProgressFromText(progress)
    const skills = skillChanged && skillConfig ? { skill_review: { revision: skillConfig.revision, entries: skillEntries } } : {}
    const content = { coach_notes: notes, learning_progress, trail_names: trails, ...skills }
    if (action === 'draft') {
      await savePendingEvaluation(row.booking, row.member, content)
      return formContent
    }

    const media = mediaUrl.trim() ? { new_media: { media_type: mediaType, url: mediaUrl.trim(), is_public: false } } : {}
    const data = canEditAssessment ? { ...content, completed_at: new Date().toISOString(), ...media } : media
    if (pendingCourse) await savePendingEvaluation(row.booking, row.member, data)
    else if (row.id !== null) await updateEvaluation(row.id, data, coachView)
  }, onSuccess: (savedContent, action) => {
    qc.invalidateQueries({ queryKey: [coachView ? 'coach' : 'admin', 'evaluations'] })
    if (pendingCourse) qc.invalidateQueries({ queryKey: ['coach', 'course-completion'] })
    if (action === 'draft') {
      setSavedDraftContent(savedContent)
      return
    }
    setSelectedTrails(trails); setExtraTrails('')
    setSavedDraftContent(undefined); setEditing(false); setMediaUrl('')
    notify.success(canEditAssessment ? '評量已儲存' : '課程附件已加入，評量內容未變更')
  }, onError: (e: any) => {
    const data = e?.response?.data
    const alreadySubmitted = data?.code === 'evaluation_already_submitted'
    if (pendingCourse || alreadySubmitted) void qc.invalidateQueries({ queryKey: ['coach', 'course-completion'] })
    if (alreadySubmitted) {
      setEditing(false)
      void qc.invalidateQueries({ queryKey: ['coach', 'evaluations'] })
    }
    notify.error(data?.new_media?.url?.[0] || data?.skill_review?.[0] || data?.completed_at?.[0]
      || data?.detail || (Array.isArray(data?.msg) ? data.msg[0] : data?.msg) || '資料未儲存，請稍後再試')
  } })
  return <article className="rounded-xl border border-gray-100 p-4 dark:border-gray-700">
    <div className="flex items-start justify-between gap-3">
      <div className="min-w-0">
        <b className="break-words">{row.member_name}{!row.evaluation_display_name && row.member_nickname && `（${row.member_nickname}）`}</b>
        {!pendingCourse && <p className="mt-1 break-all text-xs text-violet-700 dark:text-violet-300">{row.order_number}</p>}
        <p className="mt-1 text-xs text-gray-600 dark:text-gray-300">{!coachView && row.order_date ? `下單日期 ${row.order_date} · 上課日期 ${row.course_date}` : row.course_date} · {row.course_name || '未設定課程'}</p>
        <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">{row.campus_name || '未指定校區'} · {row.resort_name || '未指定雪場'} · 教練：{row.coach_name || '尚未指定'}</p>
      </div>
      {canOpenEditor && <button disabled={uploading || save.isPending} onClick={() => setEditing(!editing)} className="min-h-11 shrink-0 rounded-lg border border-violet-200 px-3 py-1.5 text-xs font-semibold text-violet-700 disabled:opacity-40 dark:border-violet-400 dark:text-violet-300">{editing ? '收起' : canEditAssessment ? '填寫評量' : '管理課程附件'}</button>}
    </div>
    {editing && canSaveDraft && hasDraft && <p role="status" className="mt-2 text-sm text-gray-700 dark:text-gray-300">
      {draftChanged ? '有未儲存的變更。' : canSubmit ? '草稿已儲存，你可以稍後再送出。' : '草稿已儲存，整組課程結束後才能送出。'}
    </p>}
    {canEditAssessment && row.evaluation_display_name !== undefined &&
      <EvaluationDisplayNameEditor member={row.member} name={row.evaluation_display_name} coachView={coachView} />}
    {albumUrl && <Link to={albumUrl} aria-label={`開啟課程相簿，${row.course_date}，${row.order_number}`} className="inline-flex min-h-11 items-center text-sm font-semibold text-violet-700 hover:underline dark:text-violet-300">開啟課程相簿</Link>}
    {(!editing || !canEditAssessment) && <><p className="mt-3 whitespace-pre-wrap break-words text-sm text-gray-600 dark:text-gray-300">{row.coach_notes || '尚無評語'}</p>{learningProgressToText(row.learning_progress || {}) && <p className="mt-2 whitespace-pre-wrap break-words text-xs text-gray-600 dark:text-gray-300">學習進度：{learningProgressToText(row.learning_progress || {})}</p>}{row.trail_names?.length > 0 && <p className="mt-2 text-xs text-gray-500 dark:text-gray-400">完成雪道：{row.trail_names.join('、')}</p>}<p className="mt-2 text-xs text-gray-500 dark:text-gray-400">媒體 {row.media?.length || 0} 個 · {row.completed_at ? '已完成' : hasDraft ? '已有草稿' : '待填寫'}{!canEditAssessment && ' · 評量僅供查看，可另外加入課程附件'}</p></>}
    {(!editing || !canEditAssessment) && row.skill_snapshot && <SkillSnapshotSummary snapshot={row.skill_snapshot} />}
    {editing && canOpenEditor && <div className="mt-4 space-y-3">
      {canEditAssessment && <>
      {skillConfig && <SkillReviewFields rubric={skillConfig.rubric} entries={skillEntries} onChange={setSkillEntries} />}
      <Field label={notesOptional ? '給學員的教練評語（選填）' : '給學員的教練評語'}><textarea className={`${inputClass} min-h-24`} value={notes} onChange={e => setNotes(e.target.value)} placeholder="用簡單、鼓勵的方式說明這堂課的表現" /></Field>
      <Field label="學習進度（每行一項，例如：煞車：已完成）"><textarea className={`${inputClass} min-h-20`} value={progress} onChange={e => setProgress(e.target.value)} placeholder={'煞車：已完成\n轉彎：持續練習'} /></Field>
      <fieldset className="rounded-lg border border-gray-200 p-3 dark:border-gray-700"><legend className="px-1 text-sm font-medium text-gray-900 dark:text-white">完成雪道（可複選）</legend><p className="mb-2 text-xs text-gray-500 dark:text-gray-400">勾選這堂課實際完成的雪道；名單由「基本設定 → 雪場管理」維護。</p>{trailOptions.length ? <div className="grid gap-2 sm:grid-cols-2">{trailOptions.map(name => <label key={name} className="flex min-h-11 cursor-pointer items-center gap-2 rounded-lg border border-gray-200 px-3 py-2 text-sm text-gray-900 dark:border-gray-600 dark:text-white"><input type="checkbox" checked={selectedTrails.includes(name)} onChange={event => setSelectedTrails(previous => event.target.checked ? [...previous, name] : previous.filter(value => value !== name))} className="h-4 w-4 shrink-0 accent-violet-600" /><span className="break-words">{name}{!(row.available_trails || []).includes(name) && <span className="ml-1 text-xs text-gray-500 dark:text-gray-400">（原有記錄）</span>}</span></label>)}</div> : <p className="text-sm text-gray-500 dark:text-gray-400">這個雪場尚未設定雪道名單，可先在下方補填。</p>}<div className="mt-3"><Field label="其他完成雪道（選填）"><input className={`${inputClass} min-h-11`} value={extraTrails} onChange={event => setExtraTrails(event.target.value)} placeholder="清單沒有的雪道可在此補填，多條用頓號或逗號分隔" /></Field></div></fieldset>
      {trailError && <p role="alert" className="text-sm text-red-600 dark:text-red-300">{trailError}</p>}
      </>}
      {canSubmit && <>
      {!coachView && row.id !== null && <CourseFileUploader evaluationId={row.id} coachView={coachView} onBusyChange={setUploading} />}
      <Field label={canSaveDraft ? '送出時加入照片或影片網址（選填）' : '照片或影片網址（選填）'}><div className="grid gap-2 sm:grid-cols-[120px_1fr]"><select className={`${inputClass} min-h-11`} value={mediaType} onChange={e => setMediaType(e.target.value as 'photo' | 'video')}><option value="photo">照片</option><option value="video">影片</option></select><input className={`${inputClass} min-h-11`} type="url" value={mediaUrl} onChange={e => setMediaUrl(e.target.value)} placeholder="https://..." /></div></Field>
      {mediaUrlError && <p role="alert" className="text-xs text-red-600 dark:text-red-300">請輸入以 http:// 或 https:// 開頭的完整照片／影片網址。</p>}
      <p className="text-xs text-gray-500 dark:text-gray-400">加入後，這筆課程的學員與後台可查看；不會自動公開在官網。</p>
      {!canComplete && !trailError && <p className="text-xs text-amber-700 dark:text-amber-300">{canEditAssessment ? '請先填寫技術評量、教練評語、學習進度或完成雪道其中一項。' : '可選檔上傳，或填入照片／影片網址；加入附件不會更改評量內容或完成狀態。'}</p>}
      </>}
      <div className="flex flex-wrap gap-2">
        {canSaveDraft && <button type="button" disabled={save.isPending || Boolean(trailError) || (!canComplete && row.id === null)}
          onClick={() => save.mutate('draft')}
          className="min-h-11 rounded-lg border border-violet-300 px-4 py-2 text-sm font-semibold text-violet-700 disabled:opacity-40 dark:text-violet-300">
          {save.isPending && save.variables === 'draft' ? '儲存中…' : '儲存草稿'}
        </button>}
        {canSubmit && <button type="button" disabled={uploading || save.isPending || !canComplete || Boolean(mediaUrlError)}
          onClick={() => save.mutate('submit')} className="flex min-h-11 flex-auto items-center justify-center gap-2 rounded-lg px-4 py-2 text-sm font-semibold text-white disabled:opacity-40" style={{ backgroundColor: PRIMARY }}>
          {save.isPending && save.variables === 'submit' ? <Loader2 className="animate-spin" size={16} /> : <Save size={16} />}
          {canEditAssessment ? (coachView ? '送出評量' : '儲存並標示完成') : '加入附件網址'}
        </button>}
      </div>
    </div>}
    {!coachView && canEditAssessment && row.id !== null && <EvaluationLearnerLink evaluationId={row.id} />}
    {row.media?.length > 0 && <div aria-label="已加入的課程附件" className="mt-4 grid grid-cols-1 gap-3 sm:grid-cols-2">{row.media.map(media => <div key={media.id} className="min-w-0 rounded-lg border border-gray-200 p-2 dark:border-gray-700">{media.media_type === 'video' ? <video controls preload="metadata" className="aspect-video w-full rounded bg-black object-contain" src={media.url} /> : <a href={media.url} target="_blank" rel="noreferrer" aria-label="開啟課程照片原圖"><img loading="lazy" className="aspect-video w-full rounded bg-gray-100 object-contain dark:bg-gray-900" src={media.url} alt={media.caption || '課程照片'} /></a>}<p className="mt-2 text-xs text-gray-500 dark:text-gray-400">{media.caption || (media.media_type === 'video' ? '課程影片' : '課程照片')} · {media.is_public ? '已公開' : '私密附件'}</p></div>)}</div>}
    {coachView && !pendingCourse && <section aria-label="學員課後回饋" className="mt-4 rounded-lg border border-gray-200 bg-gray-50 p-3 dark:border-gray-600 dark:bg-gray-900/40"><h3 className="text-sm font-semibold text-gray-900 dark:text-white">學員課後回饋<span className="ml-2 text-xs font-normal text-gray-500 dark:text-gray-400">唯讀</span></h3>{hasRating ? <><p className="mt-2 text-sm font-semibold text-amber-700 dark:text-amber-300" aria-label={`學員評分 ${rating} / 5 分`}>{'★'.repeat(rating)}{'☆'.repeat(5 - rating)}　{rating} / 5 分</p><p className="mt-2 break-words whitespace-pre-wrap text-sm text-gray-700 dark:text-gray-300">{feedback || '學員未留下文字意見。'}</p></> : <p className="mt-2 text-sm text-gray-500 dark:text-gray-400">學員尚未提交課後評價。</p>}</section>}
  </article>
}

function CourseFileUploader({ evaluationId, coachView, onBusyChange }: { evaluationId: number; coachView: boolean; onBusyChange: (busy: boolean) => void }) {
  const qc = useQueryClient()
  const input = useRef<HTMLInputElement>(null)
  const [file, setFile] = useState<File | null>(null)
  const [percent, setPercent] = useState(0)
  const [message, setMessage] = useState('')
  const { data: limits, isError, refetch } = useQuery({ queryKey: ['course-upload-limits', coachView, evaluationId], queryFn: () => fetchCourseUploadLimits(evaluationId, coachView) })
  const limit = limits && file ? (/\.(mp4|mov|webm)$/i.test(file.name) || file.type.startsWith('video/') ? limits.video_limit_bytes : limits.photo_limit_bytes) : 0
  const tooLarge = Boolean(file && limit && file.size > limit)
  const upload = useMutation({
    mutationFn: () => uploadCourseFile(evaluationId, file!, coachView, setPercent),
    onMutate: () => { onBusyChange(true); setPercent(0); setMessage('') },
    onSuccess: async () => { setFile(null); if (input.current) input.current.value = ''; setMessage('附件已上傳，學員登入後即可查看。'); await qc.invalidateQueries({ queryKey: [coachView ? 'coach' : 'admin', 'evaluations'] }) },
    onError: (error: any) => setMessage(error?.response?.data?.msg || '上傳未完成，請檢查連線後重試；原評量內容不受影響。'),
    onSettled: () => onBusyChange(false),
  })
  return <section aria-label="上傳課程照片或影片" className="rounded-lg border border-gray-200 bg-gray-50 p-3 dark:border-gray-600 dark:bg-gray-900/40">
    <label className="block text-sm font-semibold text-gray-900 dark:text-white">選擇課程照片或影片<input ref={input} type="file" accept="image/jpeg,image/png,image/webp,video/mp4,video/quicktime,video/webm" disabled={upload.isPending} onChange={event => { setFile(event.target.files?.[0] || null); setMessage(''); upload.reset() }} className="mt-2 block min-h-11 w-full min-w-0 text-sm text-gray-700 file:mr-3 file:rounded-lg file:border-0 file:bg-violet-100 file:px-3 file:py-2 file:text-violet-800 dark:text-gray-200" /></label>
    <p className="mt-2 text-xs leading-6 text-gray-500 dark:text-gray-400">{limits ? `${limits.formats.join('、')}；照片上限 ${Math.round(limits.photo_limit_bytes / 1048576)} MB、影片 ${Math.round(limits.video_limit_bytes / 1048576)} MB。` : '正在讀取檔案限制…'}每次上傳一個檔案，成功後可繼續新增；附件立即保存，不會更改評語或評量完成狀態，也不會自動公開在官網。</p>
    {isError && <p role="alert" className="text-sm text-red-600 dark:text-red-300">無法讀取上傳設定。<button className="ml-2 min-h-11 underline" onClick={() => refetch()}>重新載入</button></p>}
    {tooLarge && <p role="alert" className="mt-2 text-sm text-red-600 dark:text-red-300">檔案超過上限 {Math.round(limit / 1048576)} MB，請選擇較小的檔案。</p>}
    {upload.isPending && <div role="status" className="mt-3 text-sm text-violet-700 dark:text-violet-300"><p>{percent === 100 ? '傳送完成，正在檢查與儲存…' : `正在上傳 ${percent}%`}</p><progress aria-label="附件上傳進度" className="mt-2 h-2 w-full" max={100} value={percent} /></div>}
    {message && <p role={upload.isError ? 'alert' : 'status'} className={`mt-2 break-words text-sm ${upload.isError ? 'text-red-600 dark:text-red-300' : 'text-emerald-700 dark:text-emerald-300'}`}>{message}</p>}
    <button type="button" disabled={!file || !limits || tooLarge || upload.isPending} onClick={() => upload.mutate()} className="mt-3 min-h-11 rounded-lg bg-violet-600 px-4 py-2 text-sm font-semibold text-white disabled:opacity-40">{upload.isPending ? '上傳中…' : upload.isError ? '重試上傳' : '上傳附件'}</button>
  </section>
}

function BookingLinksPanel() {
  const qc = useQueryClient(); const notify = useNotification()
  const [searchParams, setSearchParams] = useSearchParams()
  const clientCode = currentClientCode()
  const editKey = searchParams.get('staff_edit')
  const consoleUrl = `/${clientCode}/console/booking-links`
  const prepareUrl = `/${clientCode}/booking?staff_prepare=1`
  const useCart = editKey ? getStaffBookingDraftStore(clientCode, editKey) : useBookingStore
  const { cart, clearCart } = useCart()
  type FeeOverride = NonNullable<StaffBookingLink['cart_snapshot'][number]['courses'][number]['coachFeeOverride']>
  const [feeOverrides, setFeeOverrides] = useState<Record<string, FeeOverride | null>>({})
  const feeKey = (group: StaffBookingLink['cart_snapshot'][number], course: typeof group.courses[number]) =>
    JSON.stringify([clientCode, editKey, group.id, group.campusId, group.resort, group.coach,
      course.courseTemplateId, course.date, course.timeSlotId, course.timeSlotStart, course.timeSlotEnd])
  const pricedCart = useMemo(() => !Object.keys(feeOverrides).length ? cart : cart.map(group => ({
    ...group,
    courses: group.courses.map(course => {
      const key = feeKey(group, course)
      const decision = key in feeOverrides ? feeOverrides[key] : course.coachFeeOverride
      return {...course, coachFeeOverride: decision ?? undefined}
    }),
  })), [cart, feeOverrides, clientCode, editKey])
  const hasFees = pricedCart.some(group => group.courses.some(course => course.coachFeeOverride))
  const missingFeeReason = pricedCart.some(group =>
    group.courses.some(course => course.coachFeeOverride && !course.coachFeeOverride.reason.trim()))
  const { campuses, selectedCampus } = useScopedCampuses()
  const activeCampuses = campuses.filter(campus => campus.is_active)
  const linksKey = ['admin', 'staff-booking-links']
  const { data, isLoading, isFetching, error, refetch } = useQuery({ queryKey: linksKey, queryFn: fetchStaffBookingLinks })
  const rows = data?.list ?? []
  const [holdCapacity, setHoldCapacity] = useState(true)
  const [conflicts, setConflicts] = useState<SlotFullResponse['conflicts']>([])
  const editing = rows.find(row => `${row.id}:${row.snapshot_version}` === editKey && row.can_edit)
  const tomorrow = datetimeLocalAfterHours(24)
  const [form, setForm] = useState({ campus: selectedCampus, title: '', expires_at: tomorrow })
  const selectedCartCampus = cart[0]?.campusId
  const cartCampusMatches = cart.length > 0 && cart.every(group => group.campusId === selectedCartCampus && group.courses.length > 0)
  useEffect(() => {
    if (selectedCartCampus && activeCampuses.some(campus => campus.id === selectedCartCampus)) {
      setForm(current => ({ ...current, campus: String(selectedCartCampus) }))
    }
  }, [selectedCartCampus, activeCampuses.map(campus => campus.id).join(',')])
  const showLinkError = (error: any, fallback: string) => {
    const body = error?.response?.data
    if (Array.isArray(body?.conflicts) && body.conflicts.length) {
      setConflicts(body.conflicts)
      return
    }
    const detail = body?.cart_snapshot || body?.expires_at || body?.msg || body?.detail
    notify.error((Array.isArray(detail) ? detail[0] : detail) || fallback)
  }
  const holdChoice = data?.can_create_hold ? holdCapacity : undefined
  const holdOption = data?.can_create_hold && <label className="mt-3 flex min-h-11 items-center gap-2 text-sm">
    <input type="checkbox" checked={holdCapacity} onChange={event => { setHoldCapacity(event.target.checked); setConflicts([]) }} />
    先保留名額（私人課）
  </label>
  const conflictList = conflicts.length > 0 && <div role="alert" className="mt-3 rounded-lg border border-red-200 p-3 text-sm text-red-700 dark:text-red-300">
    <p className="font-semibold">以下堂次無法保留</p>
    <ul className="mt-1 list-disc space-y-1 pl-5">{conflicts.map((slot, index) =>
      <li key={index}>{slot.template_name} · {slot.message_zh}</li>,
    )}</ul>
  </div>
  const newLinkData = () => {
    const expires = new Date(form.expires_at)
    if (Number.isNaN(expires.getTime())) throw new Error('請選擇連結到期時間')
    return {
      campus: Number(form.campus), title: form.title, expires_at: expires.toISOString(),
      cart_snapshot: pricedCart, hold_capacity: holdChoice,
    }
  }
  const previewNew = useMutation({
    mutationFn: async () => ({cart: pricedCart, price: await previewNewStaffBookingLink(newLinkData())}),
    onError: error => showLinkError(error, '試算失敗'),
  })
  const newQuote = previewNew.data?.cart === pricedCart ? previewNew.data.price : undefined
  const create = useMutation({
    mutationFn: () => createStaffBookingLink({
      ...newLinkData(),
      expected_quote: newQuote ? {subtotal: newQuote.subtotal, total: newQuote.total} : undefined,
    }),
    onMutate: () => setConflicts([]),
    onSuccess: () => {
      invalidateAfterHoldChange(qc, linksKey)
      clearCart()
      setFeeOverrides({})
      setHoldCapacity(true)
      setForm(current => ({ ...current, title: '' }))
      notify.success('已建立含課程明細的訂課連結')
    },
    onError: error => showLinkError(error, '建立連結失敗'),
  })
  const editPayload = { cart_snapshot: pricedCart, snapshot_version: editing?.snapshot_version ?? 0 }
  const showEditError = (error: unknown) => {
    showLinkError(error, '修改連結失敗')
    qc.invalidateQueries({ queryKey: linksKey })
  }
  const preview = useMutation({
    mutationFn: async () => ({ cart: pricedCart, price: await previewStaffBookingLink(editing!.id, editPayload) }),
    onError: showEditError,
  })
  const quote = preview.data?.cart === pricedCart ? preview.data.price : undefined
  const update = useMutation({
    mutationFn: () => updateStaffBookingLink(editing!.id, { ...editPayload, hold_capacity: holdChoice }, quote!),
    onMutate: () => setConflicts([]),
    onSuccess: () => {
      clearCart()
      invalidateAfterHoldChange(qc, linksKey)
      setHoldCapacity(true)
      setSearchParams({}, { replace: true })
      notify.success('已更新代客訂課連結，客人可使用原連結')
    },
    onError: error => {
      preview.reset()
      showEditError(error)
    },
  })
  const release = useMutation({
    mutationFn: releaseStaffBookingLinkHold,
    onSuccess: () => {
      invalidateAfterHoldChange(qc, linksKey)
      notify.success('已釋放名額保留')
    },
    onError: error => showLinkError(error, '釋放名額保留失敗'),
  })
  const editHref = (key: string) => `${prepareUrl}&staff_edit=${encodeURIComponent(key)}`
  const startEdit = (row: StaffBookingLink) => {
    const key = `${row.id}:${row.snapshot_version}`
    getStaffBookingDraftStore(clientCode, key).setState({
      staffLinkToken: row.token,
      cart: row.cart_snapshot.map((group, index) => ({
        ...group, id: group.id || `staff-${row.id}-${index}`, campusId: row.campus,
      })),
    })
  }
  const cartGroupLine = (group: StaffBookingLink['cart_snapshot'][number], index: number) => <li key={group.id || index} className="flex flex-wrap items-center gap-1">
    <DisciplineBadge discipline={disciplineFromText(group.courseCategory)} />
    <span>{group.resortName} · {(group.courses || []).map(course => `${course.courseTemplateName} ${course.date}`).join('、')} · {group.peopleCount} 人</span>
  </li>
  const feeEditor = data?.can_adjust_lesson_fee && pricedCart.length > 0 && (
    <fieldset className="my-4 space-y-2 rounded-lg border border-gray-200 p-3 dark:border-gray-600">
      <legend className="px-1 text-sm font-semibold">逐堂指定費</legend>
      {pricedCart.flatMap(group => group.courses.map(course => {
        const key = feeKey(group, course)
        const decision = course.coachFeeOverride
        return <div key={key} className="grid gap-2 sm:grid-cols-2">
          <Field label={`${course.courseTemplateName} ${course.date} ${course.timeSlotStart ?? ''}`}>
            <select className={inputClass} value={decision?.mode ?? 'inherit'} onChange={event => {
              const mode = event.target.value
              setFeeOverrides(previous => ({...previous, [key]: mode === 'charge' || mode === 'waive'
                ? {mode, reason: decision?.reason ?? ''} : null}))
            }}>
              <option value="inherit">沿用</option>
              <option value="charge">按規則收</option>
              <option value="waive">免收</option>
            </select>
          </Field>
          {decision && <Field label="逐堂調整原因">
            <input className={inputClass} maxLength={1000} value={decision.reason} onChange={event => {
              const reason = event.target.value
              setFeeOverrides(previous => ({...previous, [key]: {...decision, reason}}))
            }}/>
          </Field>}
        </div>
      }))}
    </fieldset>
  )
  const deactivate = useMutation({
    mutationFn: deactivateStaffBookingLink,
    onSuccess: () => {
      invalidateAfterHoldChange(qc, linksKey)
      notify.success('已停用訂課連結')
    },
    onError: error => showLinkError(error, '停用連結失敗'),
  })
  const amount = (value: number) => `NT$ ${value.toLocaleString()}`
  const difference = (value: number) => `${value > 0 ? '+' : ''}${value.toLocaleString()}`
  const copy = async (url: string) => {
    const bookingUrl = new URL(url, window.location.origin)
    const publicUrl = new URL(`${bookingUrl.pathname}${bookingUrl.search}${bookingUrl.hash}`, window.location.origin)
    try {
      await navigator.clipboard.writeText(publicUrl.toString())
      notify.success('連結已複製')
    } catch {
      notify.error('無法複製連結，請檢查瀏覽器權限')
    }
  }
  if (isLoading) return <p role="status" className="py-8 text-sm text-gray-500 dark:text-gray-400">正在確認代客連結狀態…</p>
  if (error) return <section role="alert" className={cardClass}>
    <p className="text-sm text-red-700 dark:text-red-300">代客連結狀態載入失敗，請重新載入後再操作，不代表沒有建立過連結。</p>
    <button type="button" disabled={isFetching} aria-busy={isFetching} onClick={() => refetch()} className="mt-3 min-h-11 rounded-lg border border-violet-300 px-4 text-sm font-semibold text-violet-700 disabled:cursor-wait disabled:opacity-60 dark:text-violet-300">{isFetching ? '正在重新載入…' : '重新載入連結狀態'}</button>
  </section>
  const validEditCart = editing && cartCampusMatches && selectedCartCampus === editing.campus
  return <div className="space-y-5">
    {editKey ? <section className={cardClass}>
      {editing ? <>
        <h2 className="font-semibold text-gray-900 dark:text-white">修改代客訂課連結</h2>
        <p className="mt-2 text-sm">{editing.title} · 已選 {cart.length} 組課程</p>
        <ul className="mt-2 space-y-1 text-sm">
          {cart.map(cartGroupLine)}
        </ul>
        {cart.length > 0 && !validEditCart && <p role="alert" className="mt-2 text-sm text-red-600">請選擇原校區且有課程的組別。</p>}
        {feeEditor}
        {holdOption}
        {conflictList}
        {quote && <div role="status" className="mt-4 rounded-lg bg-gray-50 p-4 text-sm dark:bg-gray-900">
          {quote.previous_subtotal !== null && <p>原小計 {amount(quote.previous_subtotal)}</p>}
          <p>新小計 {amount(quote.subtotal)}{quote.subtotal_difference !== null && `（差額 ${difference(quote.subtotal_difference)}）`}</p>
          {!!quote.groups?.length && <StaffPriceGroups groups={quote.groups} />}
          <p>自動折扣 {amount(quote.discount_total)}</p>
          {quote.previous_total !== null && <p>原試算金額 {amount(quote.previous_total)}</p>}
          <p className="font-semibold">新試算金額 {amount(quote.total)}{quote.total_difference !== null && `（差額 ${difference(quote.total_difference)}）`}</p>
        </div>}
        <div className="mt-4 flex flex-wrap items-center gap-2">
          <a href={editHref(editKey)} className="rounded-lg border border-violet-200 px-3 py-2 text-sm font-semibold text-violet-600">回選課畫面</a>
          <button type="button" disabled={!validEditCart || missingFeeReason || preview.isPending || update.isPending} onClick={() => preview.mutate()} className="rounded-lg border border-violet-200 px-3 py-2 text-sm font-semibold text-violet-600 disabled:opacity-40">{preview.isPending ? '試算中…' : '試算金額'}</button>
          <button type="button" disabled={!validEditCart || !quote || preview.isPending || update.isPending} onClick={() => update.mutate()} className="rounded-lg px-4 py-2 text-sm font-semibold text-white disabled:opacity-40" style={{ backgroundColor: PRIMARY }}>{update.isPending ? '儲存中…' : '儲存修改'}</button>
          <Link to={consoleUrl} onClick={clearCart} className="px-3 py-2 text-sm underline">取消修改</Link>
        </div>
      </> : <div role="alert">
        <p>連結已更新或無法修改，請從下方清單重新開啟。</p>
        <Link to={consoleUrl} onClick={clearCart} className="mt-2 inline-block text-sm underline">返回連結清單</Link>
      </div>}
    </section> : <section className={cardClass}>
      <h2 className="font-semibold text-gray-900 dark:text-white">建立代客訂課連結</h2>
      <p className="mb-4 mt-1 text-xs text-gray-500 dark:text-gray-400">先幫客人選好課程，再建立連結。客人登入後會直接看到訂單明細，填完資料即可送出及付款。</p>
      <a href={prepareUrl} className="mb-4 inline-flex items-center gap-2 rounded-lg border border-violet-300 px-4 py-2 text-sm font-semibold text-violet-700 dark:text-violet-300"><Plus size={16} />先幫客人選課</a>
      <div className="mb-4 rounded-lg border border-gray-200 bg-gray-50 p-3 text-sm text-gray-700 dark:border-gray-600 dark:bg-gray-900 dark:text-gray-200">
        {cart.length ? <><b>已選 {cart.length} 組課程</b><ul className="mt-2 space-y-1">{cart.map(cartGroupLine)}</ul></> : '尚未選課。按「先幫客人選課」，完成後回到此頁建立連結。'}
      </div>
      {cart.length > 0 && !cartCampusMatches && <p role="alert" className="mb-3 text-sm text-red-600">同一連結只能包含同一校區且有課程的組別，請回選課畫面調整。</p>}
      {feeEditor}
      <div className="grid items-end gap-3 md:grid-cols-4">
        <Field label="訂單歸屬校區"><select className={inputClass} value={form.campus} onChange={e => setForm({ ...form, campus: e.target.value })}><option value="">請選校區</option>{activeCampuses.map(c => <option key={c.id} value={c.id}>{c.name}</option>)}</select></Field>
        <Field label="用途／客人名稱"><input className={inputClass} placeholder="例如：王小姐三日課" value={form.title} onChange={e => setForm({ ...form, title: e.target.value })} /></Field>
        <Field label="連結失效時間"><input className={inputClass} type="datetime-local" value={form.expires_at} onChange={e => setForm({ ...form, expires_at: e.target.value })} /></Field>
        <button disabled={!cartCampusMatches || Number(form.campus) !== selectedCartCampus || !form.title || create.isPending || missingFeeReason || (hasFees && !newQuote)} onClick={() => create.mutate()} className="flex items-center justify-center gap-2 rounded-lg px-4 py-2 text-sm font-semibold text-white disabled:opacity-40" style={{ backgroundColor: PRIMARY }}><Plus size={16} />建立連結</button>
      </div>
      {data?.can_adjust_lesson_fee && hasFees && <div className="mt-3 space-y-2">
        <button type="button" className="min-h-11 rounded-lg border border-violet-300 px-4 text-sm font-semibold"
          disabled={!cartCampusMatches || Number(form.campus) !== selectedCartCampus || !form.title || missingFeeReason || previewNew.isPending}
          onClick={() => previewNew.mutate()}>試算逐堂指定費</button>
        {newQuote && <div role="status" className="text-sm">
          <StaffPriceGroups groups={newQuote.groups ?? []}/>
          <p>整單試算 {amount(newQuote.total)}</p>
        </div>}
      </div>}
      {holdOption}
      {conflictList}
    </section>}
    <section className={cardClass}>
      <div className="space-y-3">
        {rows.map(row => <div key={row.id} className="flex flex-col gap-3 rounded-lg border border-gray-100 p-4 dark:border-gray-700 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <b>{row.title}</b><p className="text-xs text-gray-500 dark:text-gray-400">{!row.is_active ? '已停用' : row.is_available ? '可使用' : '不可使用'} · 到期 {new Date(row.expires_at).toLocaleString()}</p>
            {row.has_lesson_fee_snapshot && <p className="text-xs text-gray-500 dark:text-gray-400">含逐堂指定費快照</p>}
            {!!row.cart_snapshot?.length && <ul className="mt-1 space-y-0.5 text-sm text-gray-700 dark:text-gray-200">{row.cart_snapshot.map(cartGroupLine)}</ul>}
            {!!row.capacity_holds?.length && <details className="mt-2 text-sm">
              <summary className="cursor-pointer font-semibold text-violet-700 dark:text-violet-300">
                已保留名額 · {row.capacity_holds.length} 堂 · 保留至 {new Date(row.capacity_holds[0].expires_at).toLocaleString()}
              </summary>
              <ul className="mt-1 space-y-1">
                {row.capacity_holds.map(hold => <li key={hold.id}>
                  {hold.date} {hold.start_time}–{hold.end_time} · {hold.resort_name} · {hold.template_name}
                </li>)}
              </ul>
            </details>}
          </div>
          <div className="flex flex-wrap gap-2">
            {row.can_edit && <a href={editHref(`${row.id}:${row.snapshot_version}`)} onClick={() => startEdit(row)} className="rounded-lg border border-violet-200 px-3 py-2 text-sm font-semibold text-violet-600">修改</a>}
            <button disabled={!row.is_available} onClick={() => copy(row.url)} className="rounded-lg border border-violet-200 px-3 py-2 text-sm font-semibold text-violet-600 disabled:opacity-40">複製連結</button>
            {row.can_edit && <button type="button" disabled={deactivate.isPending} onClick={() => {
              if (window.confirm('確定停用這個連結？客人將無法再使用，連結及快照會保留。')) deactivate.mutate(row.id)
            }} className="min-h-11 rounded-lg border border-amber-300 px-3 py-2 text-sm font-semibold text-amber-800 dark:text-amber-200">停用連結</button>}
            {data?.can_release_hold && !!row.capacity_holds?.length && <button type="button" disabled={release.isPending} onClick={() => {
              if (window.confirm('確定釋放這個連結保留的名額？釋放後，其他客人可以預訂這些時段。')) release.mutate(row.id)
            }} className="min-h-11 rounded-lg border border-amber-300 px-3 py-2 text-sm font-semibold text-amber-800 disabled:opacity-40 dark:text-amber-200">釋放保留</button>}
          </div>
        </div>)}
        {!rows.length && <Empty text="尚未建立連結。" />}
      </div>
    </section>
  </div>
}

const insuranceStatuses = { pending: '尚未投保', checking: '對資料中', processing: '處理中', insured: '已投保完成', ineligible: '不符投保資格' } satisfies Record<InsuranceProcessingStatus, string>
const insuranceStatusColors = { pending: 'bg-amber-100 text-amber-900 dark:bg-amber-900/40 dark:text-amber-200', checking: 'bg-blue-100 text-blue-900 dark:bg-blue-900/40 dark:text-blue-200', processing: 'bg-violet-100 text-violet-900 dark:bg-violet-900/40 dark:text-violet-200', insured: 'bg-green-100 text-green-900 dark:bg-green-900/40 dark:text-green-200', ineligible: 'bg-rose-100 text-rose-900 dark:bg-rose-900/40 dark:text-rose-200' }
const insuranceStatusLabel = (status: string) => Object.prototype.hasOwnProperty.call(insuranceStatuses, status)
  ? insuranceStatuses[status as InsuranceProcessingStatus] : '待行政確認'
const canProcessInsurance = (row: { can_process_insurance?: boolean; can_mark_complete: boolean }) => row.can_process_insurance ?? row.can_mark_complete
const insuranceBlocked = (row: InsuranceRecord) => row.insurance_qualification?.status === 'ineligible'
  || row.insurance_qualification?.reason === 'needs_manual_review'

// 說明「已投保完成」或保費為何不能操作。只讀取列表／明細已有的旗標，順序與下方選項／金額欄的判斷一致，不改任何規則。
function insuranceBlockReason(row: InsuranceRecordDetail, target: 'insured' | 'premium'): string {
  const qualification = row.insurance_qualification
  if (insuranceBlocked(row)) {
    return qualification?.reason === 'needs_manual_review'
      ? '資格待核對：已有投保紀錄但資格已變，請先核對投保紀錄。'
      : `不符投保資格（${(qualification?.label || '').replace('不投保：', '') || '資格不符'}），不能開始或確認投保。`
  }
  if (row.insurance_cutoff_error) return '已過加保截止，不能新增保險。'
  if (target === 'insured') {
    if (row.insurance_processing_status === 'ineligible') return '目前為不符投保資格，需先改回「對資料中」並儲存復原。'
    if (row.insurance_id_needs_review) return '證件待核對：請先補齊或更正有效證件。'
    if (qualification?.status === 'review') return '資格待核對：缺少出生日期或上課日，請先補齊。'
    return ''
  }
  const policy = row.premium_policy
  if (policy && !policy.can_edit) {
    return policy.enabled
      ? '無保費扣款權限（或預付保費帳本的帳戶、幣別尚未就緒），目前只能更新投保進度。'
      : '保費帳本已停用，不能新增或變更保費，目前只能更新投保進度。'
  }
  return ''
}

function InsuranceQualification({row}: {row: InsuranceRecord}) {
  return row.insurance_qualification && <span className="rounded bg-gray-100 px-2 py-1 dark:bg-gray-700">投保資格：{row.insurance_qualification.label}</span>
}

function InsurancePanel() {
  const qc = useQueryClient(); const notify = useNotification()
  const { data: adminMe } = useQuery({ queryKey: ['admin', 'me'], queryFn: fetchAdminMe })
  const ledgerUrl = useSiteLink('/console/insurance/ledger')
  const [status, setStatus] = useState('all')
  const [processingStatus, setProcessingStatus] = useState('all')
  const [selectedDate, setSelectedDate] = useState('')
  const [reminder, setReminder] = useState<{id:number;field:'insurance'|'waiver'}|null>(null)
  const [expandedId, setExpandedId] = useState<number | null>(null)
  const [showIneligible, setShowIneligible] = useState(false)
  const [search, setSearch] = useState('')
  const [appliedSearch, setAppliedSearch] = useState('')
  const [page, setPage] = useState(1)
  // Debounce only: apply the typed search and reset paging in one render so a
  // search started on page 2+ sends a single request. Never repeats on its own.
  useEffect(() => {
    const next = search.trim()
    if (next === appliedSearch) return
    const timer = window.setTimeout(() => { setAppliedSearch(next); setPage(1); setExpandedId(null) }, 300)
    return () => window.clearTimeout(timer)
  }, [search, appliedSearch])
  // Filters, search and paging run on the server; the console never loads the whole list.
  const query = { status, includeIneligible: showIneligible, processingStatus, courseDate: selectedDate, search: appliedSearch, page }
  const { data, isLoading, isError, error, refetch } = useQuery({
    queryKey: ['admin', 'insurance-records', query],
    queryFn: () => fetchInsuranceRecords(query),
    placeholderData: keepPreviousData,
    retry: false, refetchOnWindowFocus: false, refetchOnReconnect: false, refetchInterval: false,
  })
  const visibleRows = data?.rows ?? []
  const total = data?.total ?? 0
  const pageSize = INSURANCE_PAGE_SIZE
  const pageCount = Math.max(data?.totalPages ?? 1, 1)
  const currentPage = Math.min(data?.page ?? page, pageCount)
  // 訂單摘要與「哪些訂單有學員列」都由伺服器依全部頁計算，本頁只負責依訂單分組顯示。
  const visibleOrders = insuranceVisibleOrders(data?.orders ?? [], data?.listedOrderIds ?? [], { status, processingStatus, search: appliedSearch })
  const dayOrderIds = data?.dayOrderIds ?? []
  const dayOnlyOrders = selectedDate ? insuranceDayOrders(dayOrderIds, visibleOrders, selectedDate) : []
  const exportList = useMutation({
    mutationFn: () => exportInsuranceRecords(status, showIneligible, processingStatus, selectedDate, search),
    onSuccess: (blob) => {
      const url = URL.createObjectURL(blob)
      const link = document.createElement('a')
      link.href = url
      link.download = 'insurance-records.csv'
      link.click()
      window.setTimeout(() => URL.revokeObjectURL(url), 1000)
    },
    onError: () => notify.error('保險名單匯出失敗，請稍後重試'),
  })
  const complete = useMutation({ mutationFn: ({ id, field }: { id: number; field: 'insurance' | 'waiver' }) => completeInsuranceRecord(id, field), onSuccess: (_, { id }) => { qc.invalidateQueries({ queryKey: ['admin', 'insurance-records'] }); qc.invalidateQueries({ queryKey: ['admin', 'insurance-detail', id] }); notify.success('完成狀態已更新') }, onError: (e: any) => notify.error(e?.response?.data?.msg || '更新失敗') })
  return <section className={cardClass}>
    <div className="flex flex-col gap-3 lg:flex-row lg:items-start lg:justify-between">
      <div><h2 className="font-semibold text-gray-900 dark:text-white">保險與聲明書資料</h2><p className="mt-1 text-xs text-gray-500 dark:text-gray-400">先核對學員資料，再開啟「查看資料」更新投保進度。資料填齊不等於已投保；紙本確認也不等於線上簽署。</p></div>
      <div className="flex flex-col flex-wrap gap-2 sm:flex-row">
        {hasAdminPermission(adminMe?.user, 'insurance_ledger_finance') && <Link className="min-h-11 rounded-lg border border-violet-300 px-3 py-2 text-sm font-semibold text-violet-700 dark:text-violet-300" to={ledgerUrl}>保費帳本</Link>}
        <label className="sr-only" htmlFor="insurance-status">資料完成狀態</label>
        <select id="insurance-status" className={`${inputClass} sm:w-auto`} value={status} onChange={event => { setStatus(event.target.value); setPage(1); setExpandedId(null) }}><option value="missing">待補資料</option><option value="all">全部資料</option><option value="completed">已標記完成</option></select>
        <select aria-label="投保作業狀態" className={`${inputClass} sm:w-auto`} value={processingStatus} onChange={event => { setProcessingStatus(event.target.value); setPage(1); setExpandedId(null) }}><option value="all">全部投保進度</option>{Object.entries(insuranceStatuses).filter(([value]) => value !== 'ineligible' || showIneligible).map(([value,label]) => <option key={value} value={value}>{label}</option>)}</select>
        <label className="flex min-h-11 items-center gap-2 text-sm text-gray-700 dark:text-gray-200">
          <input type="checkbox" checked={showIneligible} onChange={event => {
            setShowIneligible(event.target.checked)
            if (!event.target.checked && processingStatus === 'ineligible') setProcessingStatus('all')
            setPage(1)
            setExpandedId(null)
          }} />
          顯示不符投保資格者
        </label>
        <button type="button" className={`${inputClass} sm:w-auto`} disabled={isLoading || isError || exportList.isPending} onClick={() => exportList.mutate()}>
          {exportList.isPending ? '匯出中…' : '匯出名單 CSV'}
        </button>
        <input aria-label="搜尋學員、訂單或校區" className={`${inputClass} sm:max-w-xs`} placeholder="搜尋學員、訂單或校區" value={search} onChange={event => setSearch(event.target.value)} />
      </div>
    </div>
    {isLoading ? <Loader2 aria-label="載入資料中" className="mt-4 animate-spin" /> : isError ? <div role="alert" className="mt-4 text-sm text-red-600 dark:text-red-400">{insuranceListError(error)}<button className="ml-3 min-h-11 underline" onClick={() => refetch()}>重新載入</button></div> : <>
      <InsuranceCalendar counts={data?.calendar ?? {}} orders={data?.orders ?? []} orderCount={selectedDate ? dayOrderIds.length + dayOnlyOrders.length : undefined} showIneligible={showIneligible} selectedDate={selectedDate} onSelect={date=>{setSelectedDate(date);setPage(1);setExpandedId(null)}} />
      <div className="mt-4 space-y-4">{groupInsuranceRows(visibleRows).map(group => <section key={group.key} className={`space-y-3 rounded-lg border border-l-4 border-gray-200 p-3 dark:border-gray-700 ${insuranceOrderColor(group.key)}`}>
        <InsuranceOrderHeader rows={group.rows} />
        <InsuranceExtraDays order={data?.orders?.find(order => order.order_id === group.key)} canManage={data?.canManageExtraDays} />
        {group.rows.map(row => <div key={row.id} className="rounded-lg border border-gray-200 p-4 dark:border-gray-700">
        <div className="flex flex-col gap-3 md:flex-row md:items-center md:justify-between">
          <div className="min-w-0"><b className="text-gray-900 dark:text-white">{row.member_name}</b><p className="break-words text-xs text-gray-500 dark:text-gray-400">{[row.sn || row.order_number, row.campus_name, row.course_dates.join('、')].filter(Boolean).join(' · ')}</p><p className="mt-2 text-xs text-gray-600 dark:text-gray-300">學員投保資料：{insuranceBlocked(row) ? '暫停收件' : row.insurance_id_needs_review ? '證件待核對' : row.insurance_requires_update ? '題目已更新，待補' : row.insurance_completed_at ? '已填寫／已確認' : '待補'}　聲明書：{row.waiver_requires_resign ? '需重新簽署（課程或文件已更新）' : row.waiver_completed_at ? '已完成／已確認' : '待補'}</p><p className="mt-2 flex flex-wrap items-center gap-2 text-xs text-gray-600 dark:text-gray-300"><span className={`rounded px-2 py-1 ${insuranceStatusColors[row.insurance_processing_status] ?? ''}`}><span className="sr-only">投保進度：</span>{insuranceStatusLabel(row.insurance_processing_status)}</span><InsuranceQualification row={row} /><span>投保金額：{row.insurance_premium_amount === null ? '尚未填寫' : `${row.insurance_premium_currency} ${row.insurance_premium_amount}`}</span></p></div>
          <div className="flex flex-wrap gap-2">
            <button aria-expanded={expandedId === row.id} aria-controls={`insurance-detail-${row.id}`} onClick={() => setExpandedId(expandedId === row.id ? null : row.id)} className="min-h-11 rounded-lg border border-gray-300 px-3 py-2 text-xs font-semibold text-gray-700 dark:border-gray-600 dark:text-gray-200">{expandedId === row.id ? '收合資料' : '查看資料'}</button>
            {row.can_remind && !insuranceBlocked(row) && !row.insurance_cutoff_error && row.insurance_processing_status !== 'ineligible' && (!row.insurance_completed_at || row.insurance_requires_update) && <button onClick={()=>setReminder({id:row.id,field:'insurance'})} className="min-h-11 rounded-lg border border-violet-300 px-3 py-2 text-xs font-semibold text-violet-700 dark:border-violet-500 dark:text-violet-200">提醒補學員投保資料</button>}
            {row.can_remind && (!row.waiver_completed_at || row.waiver_requires_resign) && <button onClick={()=>setReminder({id:row.id,field:'waiver'})} className="min-h-11 rounded-lg border border-violet-300 px-3 py-2 text-xs font-semibold text-violet-700 dark:border-violet-500 dark:text-violet-200">{row.waiver_requires_resign ? '提醒重新簽署' : '提醒補聲明書'}</button>}
            {row.can_mark_complete && insuranceBlocked(row) && <button disabled title={row.insurance_qualification?.label} className="min-h-11 rounded-lg bg-blue-600 px-3 py-2 text-xs font-semibold text-white opacity-50">標記學員投保資料已確認</button>}
            {row.can_mark_complete && !insuranceBlocked(row) && !row.insurance_cutoff_error && !row.insurance_completed_at && !row.insurance_id_needs_review && <button disabled={complete.isPending} onClick={() => complete.mutate({ id: row.id, field: 'insurance' })} className="min-h-11 rounded-lg bg-blue-600 px-3 py-2 text-xs font-semibold text-white disabled:opacity-50">標記學員投保資料已確認</button>}
            {row.can_mark_complete && !row.waiver_completed_at && !row.waiver_requires_resign && <button disabled={complete.isPending} onClick={() => complete.mutate({ id: row.id, field: 'waiver' })} className="min-h-11 rounded-lg bg-emerald-600 px-3 py-2 text-xs font-semibold text-white disabled:opacity-50">標記聲明書完成</button>}
          </div>
        </div>
        {row.insurance_cutoff_error && <p className="mt-2 text-xs text-amber-800 dark:text-amber-200">{row.insurance_cutoff_error}</p>}
        <InsuranceSyncPending row={row} canResolve={data?.canManageExtraDays} />
        {!row.can_mark_complete && <p className="mt-3 text-xs text-gray-500 dark:text-gray-400">學員填寫資料與聲明書僅供查看，不能修改或標記完成。{canProcessInsurance(row) && '可在「查看資料」維護投保作業回報。'}</p>}
        {expandedId === row.id && <InsuranceDetail id={row.id} />}
      </div>)}
      </section>)}{currentPage === 1 && dayOnlyOrders.map(order => <section key={order.order_id} className={`space-y-2 rounded-lg border border-l-4 border-gray-200 p-3 dark:border-gray-700 ${insuranceOrderColor(order.order_id)}`}>
        <InsuranceOrderHeader order={order} />
        <InsuranceExtraDays order={order} canManage={data?.canManageExtraDays} />
        <p className="text-xs text-gray-500 dark:text-gray-400">{insuranceIsExtraDay(order, selectedDate) ? '這天是加保日，僅顯示整張訂單摘要；清除日期篩選可查看學員名單，匯出 CSV 會包含此單學員。' : '這天沒有符合目前篩選的學員資料，僅顯示整張訂單摘要。'}</p>
      </section>)}{!visibleRows.length && !dayOnlyOrders.length && <Empty text={data?.baseTotal ? '找不到符合條件的學員。' : status === 'missing' ? '目前沒有待補的學員；可切換全部資料查看。' : '目前沒有符合完成狀態的學員資料。'} />}</div>
      {total > pageSize && <div className="mt-4 flex flex-wrap items-center justify-between gap-3 text-xs text-gray-500 dark:text-gray-400"><span>共 {total} 位，顯示第 {(currentPage - 1) * pageSize + 1}–{Math.min(currentPage * pageSize, total)} 位</span><div className="flex gap-2"><button disabled={currentPage === 1} onClick={() => { setPage(Math.max(currentPage - 1, 1)); setExpandedId(null) }} className="min-h-11 rounded-lg border border-gray-200 px-3 py-2 disabled:opacity-40 dark:border-gray-600">上一頁</button><span className="px-2 py-2">{currentPage} / {pageCount}</span><button disabled={currentPage === pageCount} onClick={() => { setPage(Math.min(currentPage + 1, pageCount)); setExpandedId(null) }} className="min-h-11 rounded-lg border border-gray-200 px-3 py-2 disabled:opacity-40 dark:border-gray-600">下一頁</button></div></div>}
    </>}
    {reminder && <InsuranceReminderDialog {...reminder} onClose={()=>{setReminder(null);qc.invalidateQueries({queryKey:['admin','insurance-records']})}} />}
  </section>
}

// The server explains errors it can name (e.g. 「系統已更新，請重新整理頁面」 for a request
// without paging); timeouts and network errors keep the generic text.
function insuranceListError(error: unknown) {
  const msg = (error as { response?: { data?: { msg?: unknown } } } | null)?.response?.data?.msg
  return typeof msg === 'string' && msg.trim() ? msg : '資料載入失敗，請稍後重試。'
}

function PreCourseAnswerSummary({ snapshot }: {snapshot?: PreCourseFormSnapshot}) {
  const sections = [snapshot?.insurance, snapshot?.waiver]
  if (!sections.some(section => section?.questions.length)) return null
  return <dl className="my-3 space-y-2 text-sm">
    {sections.flatMap(section => section?.questions.map(question => {
      const answer = section.answers[question.key]
      return <div key={question.key}>
        <dt className="font-medium">{question.title}</dt>
        <dd className="whitespace-pre-wrap break-words">{Array.isArray(answer) ? answer.join('、') : answer || '未填寫'}</dd>
      </div>
    }) ?? [])}
  </dl>
}

function InsuranceDetail({ id }: { id: number }) {
  const { data, isLoading, isError, refetch } = useQuery({ queryKey: ['admin', 'insurance-detail', id], queryFn: () => fetchInsuranceRecord(id), gcTime: 0 })
  const fields = [['full_name', data?.insurance_document && data.insurance_qualification?.status !== 'ineligible' ? '被保險人姓名（與證件一致）' : '學員姓名'], ['nickname', '學員暱稱'], ['birth_date', '出生年月日（西元）'], ...(!data?.insurance_document ? [['id_number', '身分證／護照號碼']] : []), ['email', '學員 Email'], ['address', '通訊地址'], ['phone', '聯絡電話'], ['emergency_contact', '緊急聯絡人姓名'], ['emergency_phone', '緊急聯絡人電話'], ['guardian_name', '法定代理人姓名'], ['guardian_id_number', '法定代理人身分證統一編號'], ['guardian_relationship', '與學員的關係']]
  return <div id={`insurance-detail-${id}`} className="mt-4 border-t border-gray-200 pt-4 dark:border-gray-700">
    {isLoading ? <p role="status" className="text-sm text-gray-500 dark:text-gray-400">正在載入學員資料…</p> : isError || !data ? <p role="alert" className="text-sm text-red-600 dark:text-red-400">無法載入這位學員的資料。<button onClick={() => refetch()} className="ml-3 min-h-11 underline">重試</button></p> : <>
      {data.insurance_qualification && <p className="mb-3 text-sm"><InsuranceQualification row={data} /></p>}
      <dl className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">{fields.map(([key, label]) => <div key={key}><dt className="text-xs text-gray-500 dark:text-gray-400">{label}</dt><dd className="mt-1 break-all text-sm text-gray-900 dark:text-white">{data.insurance_data?.[key] || (key === 'email' ? data.member_email : '') || '尚未填寫'}</dd></div>)}</dl>
      {data.insurance_document && <InsuranceDocument row={data} />}
      <PreCourseAnswerSummary snapshot={data.pre_course_answers} />
      <div className="mt-5 rounded-lg bg-gray-50 p-4 text-sm text-gray-700 dark:bg-gray-900 dark:text-gray-200">
        {data.waiver_requires_resign && <p role="status" className="mb-3 rounded-lg bg-amber-50 p-3 text-amber-900 dark:bg-amber-900/30 dark:text-amber-200">課程或聲明書已更新，請會員重新簽署。下方舊簽名不代表已同意新版課程；改期留底可在歷史紀錄查看。</p>}
        <p>簽署身分：{data.insurance_data?.waiver_signer_role === 'guardian' ? '法定代理人' : data.waiver_signature ? '學員本人' : '尚未線上簽署'}</p>
        <p className="mt-2 break-all">線上簽署姓名：{data.waiver_signature || (data.waiver_completed_at ? '人工標記完成（無線上簽名紀錄）' : '尚未簽署')}</p>
        <p className="mt-2 break-all">簽署文件版本：{data.waiver_document_version || '無線上版本紀錄'}</p>
        <p className="mt-2">聲明書完成時間：{data.waiver_completed_at ? new Date(data.waiver_completed_at).toLocaleString('zh-TW') : '尚未完成'}</p>
        <p className="mt-2">宣傳影像授權：{data.media_consent === 'agree' ? '同意公開宣傳' : data.media_consent === 'decline' ? '不同意公開宣傳' : '尚未選擇'}</p>
        {Boolean(data.online_signatures?.length) && <details className="mt-3">
          <summary className="min-h-11 cursor-pointer py-3 font-semibold">查看電子簽名紀錄</summary>
          {data.online_signatures?.map(signature => <section key={signature.id} className="mt-3 space-y-2 border-t border-gray-200 py-3 dark:border-gray-700">
            <p>{signature.signer_name}（{signature.signer_role === 'guardian' ? '法定代理人' : '學員本人'}） · {new Date(signature.signed_at).toLocaleString('zh-TW')}</p>
            <p>版本 {signature.document_version} · {signature.media_consent === 'agree' ? '同意公開宣傳' : '不同意公開宣傳'}</p>
            <WaiverSignaturePreview strokes={signature.strokes} label="手寫簽名" />
            <PreCourseAnswerSummary snapshot={signature.form_snapshot} />
            <details><summary className="min-h-11 cursor-pointer py-3">查看簽署時的聲明書</summary>
              <p className="max-h-72 overflow-y-auto whitespace-pre-wrap break-words">{signature.document_snapshot}</p>
            </details>
          </section>)}
        </details>}
        {data.waiver_document_snapshot && <details className="mt-3"><summary className="min-h-11 cursor-pointer py-3 font-semibold">查看當時簽署的聲明書內容</summary><div className="mt-2 max-h-72 overflow-y-auto whitespace-pre-wrap break-words rounded-lg border border-gray-200 bg-white p-4 leading-7 dark:border-gray-700 dark:bg-gray-800">{data.waiver_document_snapshot}</div></details>}
      </div>
      <p className="mt-3 text-xs text-gray-500 dark:text-gray-400">原簽名與所簽文件會保留，供日後核對。</p>
      {Boolean(data.document_history?.length) && <details className="mt-4 rounded-lg border border-gray-200 p-3 dark:border-gray-600"><summary className="min-h-11 cursor-pointer py-3 font-semibold">查看改期／換課的簽署與投保留底（{data.document_history.length} 筆）</summary>{data.document_history.map(row=><section key={row.id} className="mt-3 space-y-2 border-t border-gray-200 pt-3 text-sm dark:border-gray-600"><p>第 {row.version} 版 · {new Date(row.created_at).toLocaleString('zh-TW')}</p><p className="break-words">原因：{row.reason}</p><p>原課程：{row.snapshot.previous_courses.map(course=>course.date).join('、')}</p><p>原簽署：{row.snapshot.waiver_signature || '無線上簽名'} · {row.snapshot.waiver_document_version || '無版本'}</p><p>原投保：{insuranceStatusLabel(row.snapshot.insurance_processing_status)} · {row.snapshot.insurance_premium_amount===null?'無原保費':`${row.snapshot.insurance_premium_currency} ${row.snapshot.insurance_premium_amount}`}</p><details><summary className="min-h-11 cursor-pointer py-3">查看原簽署文件</summary><p className="max-h-72 overflow-y-auto whitespace-pre-wrap break-words">{row.snapshot.waiver_document_snapshot || '無線上文件'}</p></details></section>)}</details>}
      {data.insurance_processing_status === 'ineligible' && data.premium_policy?.has_unreversed_deduction && <p className="mt-4 rounded-lg bg-amber-50 p-2 text-sm text-amber-900 dark:bg-amber-950 dark:text-amber-200">帳本仍有此學員未沖正的扣款，需由財務確認是否沖正。</p>}
      {canProcessInsurance(data) && (data.insurance_processing_status !== 'ineligible' || data.insurance_eligibility?.can_restore) && <InsuranceProcessingForm key={`${data.id}-${data.insurance_processing_updated_at || 'new'}`} row={data} />}
    </>}
  </div>
}

function InsuranceDocument({ row }: { row: InsuranceRecordDetail }) {
  const qc = useQueryClient()
  const notify = useNotification()
  const document = row.insurance_document!
  const detailKey = ['admin', 'insurance-detail', row.id]
  const number = row.insurance_data.id_number
  const savedType = Object.entries(insuranceIdTypes).find(([type]) => type === row.insurance_data.id_type)
  const [draft, setDraft] = useState<{ id_type: string; id_number: string; reason: string; expected_version: number } | null>(null)
  const [copying, setCopying] = useState(false)
  const [error, setError] = useState('')
  const valid = !!draft && isValidInsuranceId(draft.id_type, draft.id_number)
  const save = useMutation({
    mutationFn: () => correctInsuranceDocument(row.id, { ...draft!, id_number: normalizeInsuranceId(draft!.id_number) }),
    onSuccess: async () => {
      setDraft(null)
      await Promise.all([
        qc.invalidateQueries({ queryKey: detailKey }),
        qc.invalidateQueries({ queryKey: ['admin', 'insurance-records'] }),
      ])
      notify.success('證件已更正')
    },
    onError: (failure: any) => {
      setError(failure?.response?.data?.msg || '無法更正，請確認證件及原因後重試')
      if (failure?.response?.status === 409) {
        setDraft(null)
        void qc.invalidateQueries({ queryKey: detailKey })
      }
    },
  })
  const copyNumber = async () => {
    setCopying(true)
    try {
      const value = fetchInsuranceDocumentNumber(row.id).then(response => response.id_number)
      if (typeof ClipboardItem !== 'undefined' && navigator.clipboard?.write) {
        await navigator.clipboard.write([new ClipboardItem({
          'text/plain': value.then(text => new Blob([text], { type: 'text/plain' })),
        })])
      } else {
        await navigator.clipboard.writeText(await value)
      }
      notify.success('證件號碼已複製')
    } catch (failure: any) {
      notify.error(failure?.response?.data?.msg || '無法複製證件號碼，請確認瀏覽器剪貼簿權限')
      if (failure?.response?.status === 409) void qc.invalidateQueries({ queryKey: detailKey })
    } finally {
      setCopying(false)
    }
  }
  return <section className="mt-4 rounded-lg border border-gray-200 p-4 text-sm dark:border-gray-600">
    <div className="flex flex-wrap items-center gap-3">
      <p><b>{savedType?.[1] ?? '保險證件'}</b>　{number || '尚未填寫'}</p>
      {row.insurance_id_needs_review && !insuranceBlocked(row) && <span className="rounded bg-amber-50 px-2 py-1 text-amber-900">證件待核對</span>}
      {(number || insuranceBlocked(row)) && <button type="button" disabled={copying || insuranceBlocked(row)} title={insuranceBlocked(row) ? row.insurance_qualification?.label : undefined} className="min-h-11 underline disabled:opacity-50" onClick={copyNumber}>複製證件號碼</button>}
      {document.can_correct && !document.locked && !draft && <button type="button" disabled={save.isPending} className="min-h-11 font-semibold text-violet-700 underline dark:text-violet-300 disabled:opacity-40" onClick={() => {
        setError('')
        setDraft({ id_type: savedType?.[0] ?? '', id_number: '', reason: '', expected_version: document.version })
      }}>更正證件</button>}
    </div>
    {document.locked && <p className="mt-2 text-gray-600 dark:text-gray-300">{insuranceIdLocked}</p>}
    {draft && <form className="mt-3 space-y-3" onSubmit={event => {
      event.preventDefault()
      if (valid && draft.reason.trim() && !save.isPending) save.mutate()
    }}>
      <fieldset disabled={save.isPending || document.locked} className="grid gap-3 sm:grid-cols-2">
        <Field label="證件類型"><select className={inputClass} value={draft.id_type} onChange={event => setDraft({ ...draft, id_type: event.target.value })} required>
          <option value="">請選擇證件類型</option>
          {Object.entries(insuranceIdTypes).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select></Field>
        <Field label={draft.id_type === 'national_id' ? '身分證統一編號' : draft.id_type === 'resident_certificate' ? '居留證統一證號' : '證件號碼'}><input className={inputClass} type="password" autoComplete="off" required value={draft.id_number} aria-invalid={!!draft.id_number && !valid} onChange={event => setDraft({ ...draft, id_number: event.target.value })} /></Field>
        <ul className="list-disc space-y-1 pl-5 text-xs text-gray-600 dark:text-gray-300 sm:col-span-2">{insuranceIdHints.map(hint => <li key={hint}>{hint}</li>)}</ul>
        {draft.id_number && !valid && <p role="alert" className="text-red-600 dark:text-red-400 sm:col-span-2">{insuranceIdError}</p>}
        <div className="sm:col-span-2"><Field label="更正原因"><input className={inputClass} required maxLength={500} value={draft.reason} onChange={event => setDraft({ ...draft, reason: event.target.value })} /></Field></div>
      </fieldset>
      <div className="flex gap-3">
        <button type="button" disabled={save.isPending} className="min-h-11 px-3 underline" onClick={() => { setDraft(null); setError('') }}>取消</button>
        <button type="submit" disabled={!valid || !draft.reason.trim() || save.isPending || document.locked} className="min-h-11 rounded-lg bg-violet-600 px-4 py-2 font-semibold text-white disabled:opacity-40">{save.isPending ? '儲存中…' : '儲存更正'}</button>
      </div>
    </form>}
    {error && <p role="alert" className="mt-2 text-red-600 dark:text-red-400">{error}</p>}
  </section>
}

function InsuranceProcessingForm({ row }: { row: InsuranceRecordDetail }) {
  const qc = useQueryClient(); const notify = useNotification()
  const [status, setStatus] = useState(row.insurance_processing_status)
  const [amount, setAmount] = useState(row.insurance_premium_amount ?? '')
  const [currency, setCurrency] = useState(row.insurance_premium_currency)
  const [confirmed, setConfirmed] = useState(false)
  const [correctionNote, setCorrectionNote] = useState('')
  const key = useInsuranceRequestKey()
  const policy = row.premium_policy
  const blocked = insuranceBlocked(row)
  const canEditPremium = !blocked && !row.insurance_cutoff_error && (policy?.can_edit ?? true)
  const markingIneligible = status === 'ineligible'
  const wasIneligible = row.insurance_processing_status === 'ineligible'
  const eligibilityOnly = markingIneligible || wasIneligible
  const options = Object.entries(insuranceStatuses).filter(([value]) => {
    if (row.insurance_cutoff_error && (value === 'processing' || value === 'insured')) return false
    if (value === 'insured' && row.insurance_id_needs_review && row.insurance_processing_status !== 'insured') return false
    if (value === 'insured' && row.insurance_qualification?.status === 'review' && row.insurance_processing_status !== 'insured') return false
    if (wasIneligible) {
      return value === 'ineligible' || (value === 'checking' && row.insurance_eligibility?.can_restore)
    }
    if (blocked) return value === row.insurance_processing_status
    return value !== 'ineligible' || row.insurance_eligibility?.can_mark
  })
  const insuredReason = !options.some(([value]) => value === 'insured') ? insuranceBlockReason(row, 'insured') : ''
  const premiumReason = !canEditPremium ? insuranceBlockReason(row, 'premium') : markingIneligible ? '已選擇不符投保資格，不登錄保費。' : wasIneligible ? '原為不符投保資格，需先儲存復原為「對資料中」後，才能登錄或變更保費。' : ''
  const needsConfirmation = status === 'insured' && row.insurance_processing_status !== 'insured'
  const oldAmount = row.insurance_premium_amount ?? ''
  const premiumChanged = !eligibilityOnly && (
    (amount === '' || oldAmount === '' ? amount !== oldAmount : Number(amount) !== Number(oldAmount))
    || currency !== row.insurance_premium_currency
  )
  const changed = status !== row.insurance_processing_status || premiumChanged
  const willDeduct = !!policy?.enabled && premiumChanged && Number(amount) > 0
  const needsCorrection = willDeduct && policy?.correction_required
  const validPremium = (!currency || /^[A-Z]{3}$/.test(currency)) && (!amount || (Number.isFinite(Number(amount)) && Number(amount) >= 0 && Number(amount) <= 99999999.99 && /^[A-Z]{3}$/.test(currency)))
  const valid = options.some(([value]) => value === status) && (eligibilityOnly || validPremium)
    && (!needsConfirmation || confirmed) && (!needsCorrection || correctionNote.trim()) && (!premiumChanged || canEditPremium)
    && !(row.insurance_id_needs_review && premiumChanged && Number(amount) > 0)
  const save = useMutation({
    mutationFn: () => {
      const data = {
        status,
        premium_amount: markingIneligible ? null : wasIneligible ? row.insurance_premium_amount : amount || null,
        currency: markingIneligible ? '' : wasIneligible ? row.insurance_premium_currency : currency,
        expected_updated_at: row.insurance_processing_updated_at,
        confirm_insured: confirmed,
      }
      if (!willDeduct) return saveInsuranceProcessing(row.id, data)
      const request = { ...data, correction_note: correctionNote.trim() }
      return saveInsuranceProcessing(row.id, { ...request, idempotency_key: key.forPayload(request) })
    },
    onSuccess: () => { qc.invalidateQueries({ queryKey: ['admin','insurance-records'] }); qc.invalidateQueries({ queryKey: ['admin','insurance-detail',row.id] }); qc.invalidateQueries({ queryKey: ['admin','insurance-ledger'] }); notify.success('投保作業紀錄已儲存；系統不會自動投保') },
    onError: (error: any) => { if (error?.response?.status === 409) qc.invalidateQueries({ queryKey: ['admin','insurance-detail',row.id] }); notify.error(String(error?.response?.data?.msg || Object.values(error?.response?.data || {})[0] || '儲存失敗，請重新核對')) },
  })
  return <form onSubmit={event => { event.preventDefault(); if (changed && valid && !save.isPending) save.mutate() }} className="mt-5 rounded-lg border border-gray-200 p-4 dark:border-gray-600">
    <h3 className="font-semibold text-gray-900 dark:text-white">投保作業回報</h3>
    <p className="mt-2 break-words text-sm text-gray-700 dark:text-gray-200">適用上課日：{row.course_dates.join('、') || '無上課日'}</p>
    {!!row.order_extra_days?.length && <p className="mt-1 break-words text-sm font-medium text-cyan-800 dark:text-cyan-200">加保日：{row.order_extra_days.map(item => item.note ? `${item.date}（${item.note}）` : item.date).join('、')}</p>}
    <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">同一筆學員紀錄的各個上課日共用這個進度，其他課程組各自回報。</p>
    <p className="mb-4 mt-1 text-xs text-gray-500 dark:text-gray-400">這是人工作業紀錄，不會向保險公司送件，也不會改動學員資料或聲明書。金額未知可留空，不會當作0元。</p>
    {row.insurance_id_needs_review && <p className="mb-3 text-sm text-amber-800 dark:text-amber-200">請先核對證件，才能標記已投保或登錄正保費。</p>}
    <fieldset disabled={save.isPending} className="grid gap-3 sm:grid-cols-3">
      <Field label="投保進度"><select className={`${inputClass} min-h-11`} value={status} onChange={event => { setStatus(event.target.value as typeof status); setConfirmed(false) }}>
        {!options.some(([value]) => value === status) && <option value={status} disabled>{insuranceStatusLabel(status)}</option>}
        {options.map(([value,label]) => <option key={value} value={value}>{label}</option>)}
      </select>{insuredReason && <p role="status" className="mt-1 text-xs text-amber-800 dark:text-amber-200">無法選「已投保完成」：{insuredReason}</p>}</Field>
      <Field label="投保金額（選填）"><input className={`${inputClass} min-h-11`} type="number" min="0" max="99999999.99" step="0.01" disabled={eligibilityOnly || !canEditPremium} value={eligibilityOnly ? oldAmount : amount} onChange={event => {
        setAmount(event.target.value)
        if (policy?.enabled) setCurrency(event.target.value === '' ? '' : policy.currency)
      }} /></Field>
      <Field label="幣別代碼"><input className={`${inputClass} min-h-11`} maxLength={3} pattern="[A-Z]{3}" placeholder={policy?.currency || '例如 TWD、JPY'} required={!eligibilityOnly && amount !== ''} disabled={eligibilityOnly || !canEditPremium || policy?.enabled} value={eligibilityOnly ? row.insurance_premium_currency : currency} onChange={event => setCurrency(event.target.value.toUpperCase())} /></Field>
    </fieldset>
    {row.insurance_cutoff_error && <p role="status" className="mt-2 text-sm text-amber-800 dark:text-amber-200">{row.insurance_cutoff_error}</p>}
    {blocked && <p className="mt-2 text-sm text-amber-800 dark:text-amber-200">{row.insurance_qualification?.label}，無法變更投保金額。</p>}
    {!blocked && !row.insurance_cutoff_error && premiumReason && <p role="status" className="mt-2 text-sm text-amber-800 dark:text-amber-200">無法登錄投保金額：{premiumReason}</p>}
    {!eligibilityOnly && policy?.retained_deduction && <p className="mt-2 rounded-lg bg-amber-50 p-2 text-sm text-amber-900 dark:bg-amber-950 dark:text-amber-200">帳本仍有此學員未沖正的扣款。請核對是否有新支出，再登錄新保費。</p>}
    {policy?.deduction_reversed && <p className="mt-2 text-sm text-gray-600 dark:text-gray-300">這筆保費原扣款已由帳本沖正，保費紀錄仍保留供核對。</p>}
    {willDeduct && <p className="mt-2 text-sm text-gray-600 dark:text-gray-300">{needsCorrection
      ? '儲存後將沖正原扣款，並以更正金額重新扣款。'
      : policy?.legacy_premium ? '將以新金額全額扣款，不會只扣差額。' : '儲存後將自預付保費帳本扣款。'}</p>}
    {needsCorrection && <Field label="更正原因"><input className={inputClass} required maxLength={1000} disabled={save.isPending} value={correctionNote} onChange={event => setCorrectionNote(event.target.value)} /></Field>}
    {needsConfirmation && <label className="mt-4 flex min-h-11 items-center gap-2 text-sm text-gray-700 dark:text-gray-200"><input type="checkbox" checked={confirmed} disabled={save.isPending} onChange={event => setConfirmed(event.target.checked)} />我已在保險公司完成投保，本次僅記錄結果</label>}
    <button type="submit" disabled={!changed || !valid || save.isPending} className="mt-4 min-h-11 rounded-lg bg-violet-600 px-4 py-2 text-sm font-semibold text-white disabled:opacity-40">{save.isPending ? '儲存中…' : '儲存投保進度'}</button>
    {row.insurance_processing_updated_at && <p className="mt-2 text-xs text-gray-500 dark:text-gray-400">最後更新：{new Date(row.insurance_processing_updated_at).toLocaleString('zh-TW')}</p>}
  </form>
}

function Empty({ text }: { text: string }) { return <div className="py-8 text-center text-sm text-gray-400">{text}</div> }
function Field({ label, children }: { label: string; children: ReactNode }) { return <label className="block"><span className="mb-1 block text-xs font-semibold text-gray-600 dark:text-gray-300">{label}</span>{children}</label> }

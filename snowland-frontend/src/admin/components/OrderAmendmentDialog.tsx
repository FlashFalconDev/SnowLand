import { useEffect, useRef, useState } from 'react'
import { useQueries, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import AmendmentNoticeStatus from '../../components/AmendmentNoticeStatus'
import { confirmOrderAmendment, fetchOrderAmendmentOptionPrices, fetchOrderAmendmentOptions, type OrderAmendmentOptionPrices, type OrderAmendmentPriceField, previewOrderAmendment, type Order, type OrdersPage, type OrderAmendmentCoachConflict, type OrderAmendmentCourse, type OrderAmendmentEditorItem, type OrderAmendmentItem, type OrderAmendmentQuote, type OrderAmendmentResortChange, type OrderAmendmentResult, type PreservedAmendmentBalance } from '../api/orders'
import AmendmentPriceBreakdown, { signedMoney } from './AmendmentPriceBreakdown'
import OriginalEquipmentCoverageFields from './OriginalEquipmentCoverageFields'
import { confirmPartialCancellation, previewPartialCancellation, type PartialCancellationQuote } from '../api/orders'

const field='mt-1 min-h-11 w-full rounded-lg border border-gray-300 bg-white px-3 py-2 text-sm text-gray-900 disabled:opacity-50 dark:border-gray-600 dark:bg-gray-900 dark:text-gray-100'
const button='min-h-11 rounded-lg border border-gray-300 px-4 py-2 text-sm disabled:opacity-40 dark:border-gray-600'
import { formatPaymentValue as money } from '../../utils/settlementPreview'
const levels=['no_exp','level1','level2','level3','level4','level5','level6']
const resortPreserveConflict = '保價換雪場時不可同時變更計價條件。請拆成兩次改單，或勾選「依目標雪場另計差額」。'

function timeInSeconds(time: string): number {
  const [hour, minute, second = '0'] = time.split(':')
  return Number(hour) * 3600 + Number(minute) * 60 + Number(second)
}

type EditorTemplate = OrderAmendmentEditorItem['templates'][number]

function templateLabel(name: string, hours: number, categoryName?: string) {
  const category = categoryName?.trim() || '板類待核對'
  return `${name.includes(category) ? '' : `${category}・`}${name}・${hours}小時`
}

function templateGroups(templates: EditorTemplate[], originalType: number | null, originalId?: number) {
  const groups = new Map<number, { label: string; templates: EditorTemplate[] }>()
  for (const template of templates) {
    if (!template.is_active && template.id !== originalId) continue
    const group = groups.get(template.course_type_id) ?? { label: template.course_type_name || '課程', templates: [] }
    group.templates.push(template)
    groups.set(template.course_type_id, group)
  }
  return [...groups.entries()].sort(([a], [b]) => Number(b === originalType) - Number(a === originalType))
}

function selectTemplate(
  course: OrderAmendmentCourse, templateId: number, templates: EditorTemplate[], original?: OrderAmendmentCourse,
): OrderAmendmentCourse {
  const old = templates.find(row => row.id === course.template_id)
  const template = templates.find(row => row.id === templateId)
  const next = { ...course, template_id: templateId }
  if (!template || old?.duration_hours === template.duration_hours) return next
  if (original?.template_id === templateId) {
    return { ...next, start_time: original.start_time, end_time: original.end_time }
  }
  const start = (original ?? course).start_time
  const startSeconds = timeInSeconds(start)
  const sessions = [...(template.sessions ?? [])].sort((a, b) => a.start_time.localeCompare(b.start_time))
  const session = sessions.find(row => timeInSeconds(row.start_time) === startSeconds)
    ?? sessions.find(row => timeInSeconds(row.start_time) < startSeconds && startSeconds < timeInSeconds(row.end_time))
    ?? sessions[0]
  if (session) return { ...next, ...session }
  if (!start) return next
  const endSeconds = startSeconds + template.duration_hours * 3600
  const end = endSeconds < 86400 ? new Date(endSeconds * 1000).toISOString().slice(11, start.length > 5 ? 19 : 16) : ''
  return { ...next, start_time: start, end_time: end }
}

const coachConflictLabels: Record<string, string> = {
  other_booking: '教練已有其他課程',
  same_order_booking: '同訂單其他組已占用',
  staff_link_hold: '代客保留時段',
  on_leave: '教練已有核准假別',
  outside_employment: '教練不在職',
  overlapping_lessons: '同組課程時段重疊',
}

function coachConflictMessage(message: string, details: OrderAmendmentCoachConflict[] = []): string {
  const timeLabel = (time: string) => time.replace(/^(\d{2}:\d{2}):00$/, '$1')
  return [message, ...details.map(lesson => {
    const reasons = lesson.reason_codes.map(code => coachConflictLabels[code] ?? '時段衝突').join('、')
    return `第 ${lesson.lesson_number} 堂｜${lesson.date} ${timeLabel(lesson.start_time)}–${timeLabel(lesson.end_time)}｜${reasons}`
  })].join('\n')
}

function errorMessage(e:any):string {
  const body=e?.response?.data
  if (Array.isArray(body?.coach_conflicts)) {
    return coachConflictMessage(body.detail ?? body.changes ?? '指定教練無法接課', body.coach_conflicts)
  }
  if(body?.changes && typeof body.changes === 'object') {
    const messages = (value: unknown): string[] => value && typeof value === 'object'
      ? Object.values(value).flatMap(messages)
      : typeof value === 'string' ? [value] : []
    return messages(body.changes).join('\n')
  }
  if(body) return Object.entries(body).map(([key,value])=>`${['detail','msg','changes','non_field_errors'].includes(key)?'':`${key}：`}${Array.isArray(value)?value.join('、'):typeof value==='object'?JSON.stringify(value):String(value)}`).join('\n')
  return '無法確認伺服器結果。請保留此視窗，使用相同識別碼重試，不要另開一筆修改。'
}
/** 資料庫可能是「客人指定、但沒有教練」：下拉要如實顯示，不能讓畫面看起來是「不指定」而草稿仍是指定。 */
export function designatedWithoutCoach(draft:Pick<OrderAmendmentItem,'is_preferred_coach'|'preferred_coach_id'>|null|undefined){
  return Boolean(draft?.is_preferred_coach&&!draft.preferred_coach_id)
}
export function designationSelectValue(draft:Pick<OrderAmendmentItem,'is_preferred_coach'|'preferred_coach_id'>){
  return draft.is_preferred_coach?String(draft.preferred_coach_id||''):'none'
}
export function designationChange(value:string):Pick<OrderAmendmentItem,'is_preferred_coach'|'preferred_coach_id'|'reprice_coach_fee'>{
  if(value==='none')return {is_preferred_coach:false,preferred_coach_id:null,reprice_coach_fee:false}
  return {is_preferred_coach:true,preferred_coach_id:value===''?null:Number(value),reprice_coach_fee:false}
}
function initialDraft(item:OrderAmendmentEditorItem):OrderAmendmentItem {
  return {reservation_id:item.reservation_id,number_of_people:item.number_of_people,language:item.language,equipment:item.equipment,
    equipment_assistance_time_slot_id:item.equipment_assistance_time_slot_id,is_preferred_coach:item.is_preferred_coach,preferred_coach_id:item.preferred_coach_id,
    reprice_coach_fee:false,discount_amount:item.discount_amount,ability_level_counts:{...item.ability_level_counts},retained_member_ids:item.members.map(member=>member.id),
    courses:item.courses.map(({booking_id,template_id,date,start_time,end_time})=>({booking_id,template_id,date,start_time,end_time}))}
}
function PreservedBalances({balances}:{balances?:PreservedAmendmentBalance[]}) {
  if (!balances?.length) return null
  return <div className="text-sm">
    <p>原有差額仍待處理</p>
    <ul className="list-inside list-disc">{balances.map(({amount,currency},index)=><li key={index}>
      {amount>0?'待補款':'待退款'} {money(Math.abs(amount),currency)}
    </li>)}</ul>
  </div>
}

const tripStatuses: Record<string,string> = {pending:'待核准',approved:'已排車',driving:'用車中'}
const tripPurposes: Record<string,string> = {lesson:'課程用車',business:'其他公用',shopping:'生活採買',private:'私用'}

function ResortPreview({move}:{move:OrderAmendmentResortChange}) {
  const {vehicle}=move
  return <section className="space-y-2 text-sm">
    <p className="font-semibold">{move.previous_name} → {move.new_name}</p>
    <p>目標教練：{move.coach_name||'尚未排課'}</p>
    <p>目標雪場標準價（折抵前）：{money(move.standard_amount)}</p>
    <p>沿用原折抵後與原應收相比：{move.standard_difference>0?'+':''}{money(move.standard_difference)}</p>
    <p>本次計價：{move.reprice?'依目標雪場另計差額':'沿用原議定應收'}</p>
    {vehicle.review_required&&<div className="space-y-2 rounded-lg border border-amber-400 p-3">
      <p className="font-medium">排車、集合與通知待核對</p>
      {vehicle.target_needs_vehicle&&<p>目標堂次尚有時段缺少對應排車。請先到車輛管理安排用車或核對接送方式。</p>}
      {vehicle.shared_occupancy>0&&<p>相近時段另有 {vehicle.shared_occupancy} 筆跨校區共用車輛占用。</p>}
      {!!vehicle.trips.length&&<>
        <p>同校區相近時段的行程，請核對哪些行程需要調整。既有行程須由承辦更新。</p>
        <ul className="list-disc space-y-1 pl-5">{vehicle.trips.map(trip=>{
          const location=trip.resort_id===move.previous_id?move.previous_name:trip.resort_id===move.new_id?move.new_name:'同校區其他用車'
          return <li key={trip.id}>行程 #{trip.id} · {location} · {tripPurposes[trip.purpose]} · {tripStatuses[trip.status]} · {trip.start.slice(0,16).replace('T',' ')} ～ {trip.end.slice(0,16).replace('T',' ')}（日本時間）</li>
        })}</ul>
      </>}
      <p>請核對集合地點及通知。排車資料更新後，請重新預覽再確認。</p>
    </div>}
  </section>
}

// Request numbers live at module level so closing and reopening the dialog never repeats one (a repeat would reuse an old query key).
let repriceSeq = 0
export default function OrderAmendmentDialog({orderId,onClose,paymentsHref,canNegotiate=false}:{
  orderId:number;onClose:()=>void;paymentsHref?:string;canNegotiate?:boolean
}) {
  const {data,isLoading,error:loadError,refetch}=useQuery({queryKey:['admin','order-amendment-options',orderId],queryFn:()=>fetchOrderAmendmentOptions(orderId),retry:false,gcTime:0})
  const splitPurchaseBlock = data?.split_purchase_blocked_reason
  const [selected,setSelected]=useState<number|null>(null),[draft,setDraft]=useState<OrderAmendmentItem|null>(null)
  const [quote,setQuote]=useState<OrderAmendmentQuote|null>(null),[result,setResult]=useState<OrderAmendmentResult|null>(null)
  const [reason,setReason]=useState(''),[reviewed,setReviewed]=useState(false),[reschedule,setReschedule]=useState(false)
  const [pending,setPending]=useState(false),[error,setError]=useState(''),[uncertain,setUncertain]=useState(false)
  const [operationsReviewed,setOperationsReviewed]=useState(false),[notifyCustomer,setNotifyCustomer]=useState(false)
  const [cancellingGroup, setCancellingGroup] = useState(false)
  const [cancellationQuote, setCancellationQuote] = useState<PartialCancellationQuote | null>(null)
  const [refund, setRefund] = useState('')
  const [negotiation, setNegotiation] = useState<{ amount: string; reason: string } | null>(null)
  const [originalFee, setOriginalFee] = useState({ amount: '', reason: '' })
  const key=useRef(crypto.randomUUID()),busy=useRef(false),dialog=useRef<HTMLDivElement>(null),content=useRef<HTMLDivElement>(null),qc=useQueryClient()
  // Price tags are read-only and fetched once per menu, only when the user opens that menu, so every option
  // gets its amount. No automatic retry or refresh: a failure shows a manual button.
  const [openedMenus, setOpenedMenus] = useState<string[]>([])
  // The designation quote is not a menu: it targets the selected, checked coach only. Every check starts a new
  // run, so an older response or error can never reach the label; unchecking or changing coach drops the quote.
  const [repriceRun, setRepriceRun] = useState(0)
  const openMenu = (field: OrderAmendmentPriceField, bookingId?: number, coachId?: number) => {
    // A lesson added in this editor has no booking yet: the server cannot price it, so it keeps the preview wording.
    if (field === 'templates' && !bookingId) return
    const menu = `${selected}|${field}|${bookingId ?? ''}|${coachId ?? ''}`
    setOpenedMenus(list => list.includes(menu) ? list : [...list, menu])
  }
  const startReprice = () => setRepriceRun(++repriceSeq)
  const repriceCoachId = selected !== null && draft?.reprice_coach_fee && draft.is_preferred_coach ? draft.preferred_coach_id : null
  const repriceQuery = repriceCoachId ? [{
    queryKey: ['admin', 'order-amendment-option-prices', orderId, 'coach_reprice', selected, repriceCoachId, repriceRun],
    queryFn: () => fetchOrderAmendmentOptionPrices(orderId, selected!, 'coach_reprice' as OrderAmendmentPriceField, undefined, repriceCoachId),
    enabled: true, retry: false, gcTime: 0, staleTime: Infinity,
    refetchOnWindowFocus: false, refetchOnReconnect: false, refetchOnMount: false,
  }] : []
  const priceQueries = useQueries({
    queries: [...openedMenus.filter(menu => menu.startsWith(`${selected}|`)).map(menu => {
      const [, field, bookingId, coachId] = menu.split('|')
      return {
        queryKey: ['admin', 'order-amendment-option-prices', orderId, menu],
        queryFn: () => fetchOrderAmendmentOptionPrices(orderId, selected!, field as OrderAmendmentPriceField, bookingId ? Number(bookingId) : undefined, coachId ? Number(coachId) : undefined),
        enabled: selected !== null, retry: false, gcTime: 0, staleTime: Infinity,
        refetchOnWindowFocus: false, refetchOnReconnect: false, refetchOnMount: false,
      }
    }), ...repriceQuery],
  })
  const optionPricesFailed = priceQueries.some(query => query.isError)
  const refetchPrices = () => priceQueries.forEach(query => { if (query.isError) void query.refetch() })
  const optionPrices = priceQueries.reduce<OrderAmendmentOptionPrices | undefined>((all, query) => query.data ? {
    ...(all ?? query.data),
    currency: query.data.currency,
    equipment: query.data.equipment ?? all?.equipment ?? null,
    coaches: { ...all?.coaches, ...query.data.coaches },
    coach_reprice: { ...all?.coach_reprice, ...query.data.coach_reprice },
    templates: { ...all?.templates, ...query.data.templates },
  } : all, undefined)
  const item=data?.items.find(row=>row.reservation_id===selected)
  const reconciledAddition = item?.lesson_sources !== undefined && Boolean(draft?.courses.some(course => course.booking_id === null))
  const sourceSelectionIncomplete = reconciledAddition && Boolean(!item?.lesson_source_token || item?.lesson_source_error || draft?.courses.some(course =>
    course.booking_id === null && item?.lesson_sources?.some(member =>
      !member.options.some(source => course.source_origin_ids?.includes(source.id)))))
  const resortBlockedReason = item?.resort_blocked_reason
  const resortPaymentBlocked = !item?.resort_options?.length && (
    resortBlockedReason === '請先核對付款、退款或結清原有差額，再更換雪場' ||
    resortBlockedReason === '已送出刷卡付款表單，請先從訂單對帳確認付款結果'
  )
  const target=item?.resort_options?.find(row=>row.id===draft?.resort_id)
  const settings=target??item
  const resortMoves=quote?.items.flatMap(row=>row.resort_change?[row.resort_change]:[])??[]
  const requiresOperationsReview=quote?.payment_review_required||resortMoves.some(row=>row.vehicle.review_required)
  const coachChanged=Boolean(draft&&item&&(draft.is_preferred_coach!==item.is_preferred_coach||draft.preferred_coach_id!==item.preferred_coach_id))
  const priceBasisChanged = Boolean(target && draft && item && (
    draft.number_of_people !== item.number_of_people || draft.language !== item.language || draft.equipment !== item.equipment
    || (draft.equipment_assistance_time_slot_id ?? null) !== (item.equipment_assistance_time_slot_id ?? null)
    || (draft.equipment_assistance_time_slot_id != null && draft.equipment !== 'purchaseAssistanceTime')
    || coachChanged || draft.removed_booking_ids?.length || draft.courses.some(course => {
      const original = item.courses.find(row => row.booking_id === course.booking_id)
      return !original || course.date !== original.date
        || timeInSeconds(course.end_time) - timeInSeconds(course.start_time) !== timeInSeconds(original.end_time) - timeInSeconds(original.start_time)
    })
  ))
  const preserveConflict = priceBasisChanged && !draft?.reprice_resort
  const negotiationAvailable = Boolean(canNegotiate && target && data?.negotiated_difference_available)
  const negotiationConflict = Boolean(priceBasisChanged || (draft && item && (
    draft.retained_member_ids?.length !== item.members.length
    || item.members.some(member => !draft.retained_member_ids?.includes(member.id))
    || Object.entries(draft.ability_level_counts ?? {}).some(([key, count]) => count !== (item.ability_level_counts?.[key] ?? 0))
    || Object.entries(item.ability_level_counts ?? {}).some(([key, count]) => count !== (draft.ability_level_counts?.[key] ?? 0))
  )))
  const negotiationAmount = negotiation && /^[+-]?[0-9]+$/.test(negotiation.amount.trim()) ? Number(negotiation.amount) : null
  const validNegotiationAmount = negotiationAmount !== null && negotiationAmount >= -2147483648 && negotiationAmount <= 2147483647
  const negotiationInvalid = Boolean(negotiation && (
    !negotiationAvailable || negotiationConflict || !validNegotiationAmount || !negotiation.reason.trim()
  ))
  const originalFeeUnknown = item?.coach_fee_known === false && !target
  const canBackfillFee = canNegotiate && originalFeeUnknown
  const enteringOriginalFee = canBackfillFee && Boolean(originalFee.amount.trim() || originalFee.reason.trim())
  const originalFeeAmount = /^[0-9]+$/.test(originalFee.amount.trim()) ? Number(originalFee.amount) : null
  const validOriginalFee = originalFeeAmount !== null && originalFeeAmount <= 2147483647 && Boolean(originalFee.reason.trim())
  const originalFeeInvalid = (enteringOriginalFee && !validOriginalFee)
    || Boolean(originalFeeUnknown && draft?.reprice_coach_fee && !validOriginalFee)
  const hasLessonFeeOverride = draft?.courses.some(course => course.coach_fee_override != null)
  const canChargeZeroCoachFee = Boolean(item?.can_charge_original_zero_coach_fee && draft && !target && !splitPurchaseBlock
    && !coachChanged && !hasLessonFeeOverride && !draft.replacement_coach_id
    && !draft.courses.some(course => item.waived_coach_fee_template_ids?.includes(course.template_id)))
  const missingLessonFeeReason = draft?.courses.some(course =>
    course.coach_fee_override && !course.coach_fee_override.reason?.trim())
  const quotedOriginalFee = quote?.items[0]?.original_coach_fee
  const feeReviewBlocker = quote?.items[0]?.fee_review_blocker
  const coverageOption = canNegotiate && !target && !splitPurchaseBlock ? item?.original_equipment_coverage_option : undefined
  const coverage = draft?.original_equipment_coverage
  const coverageInvalid = Boolean(coverage && (
    !coverageOption || coverageOption.blocked_reason || draft?.equipment !== 'purchaseAssistanceTime'
    || !draft.equipment_assistance_time_slot_id || draft.discount_amount !== item?.discount_amount
    || !coverage.booking_id || !draft.courses.some(course => course.booking_id === coverage.booking_id)
    || !coverage.reference.trim() || !coverage.reason.trim()
  ))
  // A tag prices one change on the saved order. With any other edit in the draft it is only an estimate.
  const unchanged = (...except: ('coach' | 'equipment' | 'course')[]) => Boolean(item && draft && !target && !enteringOriginalFee && !coverage
    && !draft.charge_original_zero_coach_fee && !hasLessonFeeOverride && draft.number_of_people === item.number_of_people && draft.language === item.language
    && draft.discount_amount === item.discount_amount && !draft.removed_booking_ids?.length
    && draft.retained_member_ids?.length === item.members.length
    && levels.every(level => (draft.ability_level_counts?.[level] ?? 0) === (item.ability_level_counts?.[level] ?? 0))
    && (except.includes('coach') || !coachChanged)
    && (except.includes('equipment') || (draft.equipment === item.equipment
      && (draft.equipment_assistance_time_slot_id ?? null) === (item.equipment_assistance_time_slot_id ?? null)))
    && draft.courses.length === item.courses.length
    && (except.includes('course') || draft.courses.every(course => {
      const original = item.courses.find(row => row.booking_id === course.booking_id)
      return original && course.template_id === original.template_id && course.date === original.date
        && course.start_time === original.start_time && course.end_time === original.end_time
    })))
  const priceTag = (amount: number | null | undefined, reliable: boolean) => {
    if (optionPricesFailed) return '（依試算）'
    if (!optionPrices?.currency) return ''
    if (!reliable || amount === null || amount === undefined) return '（依試算）'
    return amount > 0 ? `（${signedMoney(amount, optionPrices.currency)}）` : ''
  }
  const templateTag = (course: OrderAmendmentCourse, templateId: number) => {
    const original = item?.courses.find(row => row.booking_id === course.booking_id)
    if (original?.template_id === templateId) return ''
    // Only this lesson may differ from the saved order for its tag to apply.
    const others = Boolean(unchanged('course') && original && draft?.courses.every(row => {
      if (row.booking_id === course.booking_id) return row.date === original.date
      const saved = item?.courses.find(value => value.booking_id === row.booking_id)
      return saved && row.template_id === saved.template_id && row.date === saved.date
        && row.start_time === saved.start_time && row.end_time === saved.end_time
    }))
    // The server priced one time selection. Any other selection waits for the preview.
    const priced = optionPrices?.templates?.[String(course.booking_id)]?.[String(templateId)]
    const chosen = selectTemplate(course, templateId, settings?.templates ?? [], original)
    const sameTimes = Boolean(priced && timeInSeconds(chosen.start_time) === timeInSeconds(priced.start_time)
      && timeInSeconds(chosen.end_time) === timeInSeconds(priced.end_time))
    return priceTag(priced?.amount, others && sameTimes)
  }
  const coachTagReliable = unchanged('coach')
  const todayInTaipei = new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Taipei' }).format(new Date())
  const repriceTag = draft?.is_preferred_coach && draft.preferred_coach_id
    ? priceTag(optionPrices?.coach_reprice?.[String(draft.preferred_coach_id)], coachTagReliable) : ''
  const keepsOriginalPrice=quote?.items.every(row=>row.price_mode==='preserve')
  const coachAvailability = quote?.items[0]?.coach_availability
  const coachFeeChange=quote?.items[0]?.coach_fee_change
  const quotedAddonFee=quote?.items[0]?.addon_fee
  const resultBalance=result?.settlement?.balance_amount??result?.balance_amount??0
  const resultNegotiated = result?.adjustment_details?.kind === 'resort_negotiated_difference'
  const resultBalanceLabel = resultBalance > 0 ? (resultNegotiated?'本次協商補款':'待補款')
    : resultBalance < 0 ? (resultNegotiated?'本次協商退款':'待退款')
    : resultNegotiated?'本次協商不收退':'本次沒有待收退差額'
  const refundAmount = /^[0-9]+$/.test(refund) ? Number(refund) : null
  const refundFits = refundAmount !== null && cancellationQuote !== null && refundAmount <= cancellationQuote.max_refund_amount
  const canConfirmCancellation = refundFits && cancellationQuote.refund_allowed && refundAmount === cancellationQuote.refund_amount
  useEffect(()=>{const focus=document.activeElement as HTMLElement|null,overflow=document.body.style.overflow;document.body.style.overflow='hidden';dialog.current?.focus();return()=>{document.body.style.overflow=overflow;focus?.focus()}},[])
  useEffect(()=>{if(result)dialog.current?.focus()},[result])
  useEffect(()=>{if(quote||result)content.current?.scrollTo?.({top:0})},[quote,result])
  const invalidateQuote=()=>{setQuote(null);setReviewed(false);setOperationsReviewed(false);setError('');key.current=crypto.randomUUID()}
  const choose=(id:number)=>{const row=data?.items.find(value=>value.reservation_id===id);if(!row)return;setSelected(id);setDraft(initialDraft(row));setNotifyCustomer(false);setNegotiation(null);setOriginalFee({ amount: '', reason: '' });invalidateQuote()}
  const edit=(patch:Partial<OrderAmendmentItem>)=>{setDraft(value=>value?{...value,replacement_coach_id:undefined,...patch}:value);invalidateQuote()}
  const editNegotiation=(next:typeof negotiation)=>{setNegotiation(next);invalidateQuote()}
  const choosePriceMode=(mode:'preserve'|'reprice'|'negotiate')=>{
    setNegotiation(mode==='negotiate'?{amount:'',reason:''}:null)
    edit({reprice_resort:mode==='reprice'})
  }
  const withFeeInputs = (change: OrderAmendmentItem): OrderAmendmentItem => {
    if (change.charge_original_zero_coach_fee && (!canChargeZeroCoachFee || change.replacement_coach_id)) {
      change = { ...change, charge_original_zero_coach_fee: undefined }
    }
    if (change.original_equipment_coverage && change.equipment_assistance_time_slot_id) {
      const mark = change.original_equipment_coverage
      change = {...change, original_equipment_coverage: {...mark, slot_id: change.equipment_assistance_time_slot_id,
        reference: mark.reference.trim(), reason: mark.reason.trim()}}
    }
    if (negotiation && negotiationAmount !== null) {
      return { ...change, negotiated_difference: { amount: negotiationAmount, reason: negotiation.reason.trim() } }
    }
    if (canBackfillFee && validOriginalFee && originalFeeAmount !== null) {
      return { ...change, original_coach_fee: { amount: originalFeeAmount, reason: originalFee.reason.trim() } }
    }
    return change
  }
  const editOriginalFee = (value: typeof originalFee) => {
    setOriginalFee(value)
    invalidateQuote()
  }
  const chooseResort=(id:number)=>{
    if(!item||!draft)return
    const destination=item.resort_options.find(row=>row.id===id)
    const choices=destination??item
    const requestedCoach=destination?draft.preferred_coach_id:item.preferred_coach_id
    const keepCoach=requestedCoach&&choices.coaches.some(coach=>coach.id===requestedCoach)
    const courses=draft.courses.map(course=>{
      const original=item.courses.find(row=>row.booking_id===course.booking_id)
      const originalTemplate=item.templates.find(template=>template.id===(original?.template_id??course.template_id))
      const sameDuration=choices.templates.filter(template=>template.duration_hours===originalTemplate?.duration_hours)
      const template=choices.templates.find(row=>row.id===course.template_id)
        ??(!destination?choices.templates.find(row=>row.id===original?.template_id):undefined)
        ??(sameDuration.length===1?sameDuration[0]:undefined)
      return {...course,template_id:template?.id??0}
    })
    setReschedule(false)
    setNegotiation(null)
    setOriginalFee({ amount: '', reason: '' })
    edit({
      resort_id:destination?.id,reprice_resort:false,reprice_coach_fee:false,charge_original_zero_coach_fee:false,courses,
      preferred_coach_id:splitPurchaseBlock?item.preferred_coach_id:keepCoach?requestedCoach:null,
      is_preferred_coach:splitPurchaseBlock?item.is_preferred_coach:Boolean(keepCoach),
      equipment_assistance_time_slot_id:destination&&!splitPurchaseBlock?null:item.equipment_assistance_time_slot_id,
      original_equipment_coverage:undefined,
      discount_amount:item.discount_amount,
    })
  }
  const addCourse=()=>{
    if(!draft)return
    const last=draft.courses[draft.courses.length-1]
    edit({lesson_source_token:item?.lesson_source_token,
      courses:[...draft.courses,{booking_id:null,template_id:last?.template_id||0,date:'',start_time:last?.start_time||'',end_time:last?.end_time||''}]})
  }
  const removeCourse=(index:number)=>{
    if(!draft||draft.courses.length<2)return
    const {booking_id}=draft.courses[index]
    edit({courses:draft.courses.filter((_,i)=>i!==index),removed_booking_ids:booking_id===null?draft.removed_booking_ids:[...(draft.removed_booking_ids||[]),booking_id]})
  }
  const preview=async(nextDraft = draft)=>{
    if(!nextDraft||busy.current||preserveConflict||negotiationInvalid||originalFeeInvalid||coverageInvalid)return
    if(nextDraft.courses.some(course=>!course.template_id||!course.date||!course.start_time||!course.end_time)){setError('請填完每堂課的模板、日期和時間。');return}
    if(sourceSelectionIncomplete){setError('請逐一核對每堂新增課程的學員來源。');return}
    const counts=Object.values(nextDraft.ability_level_counts||{}).reduce((a,b)=>a+b,0)
    if(counts!==nextDraft.number_of_people){setError('各程度人數加總必須等於新的人數。');return}
    if((nextDraft.retained_member_ids?.length||0)>(nextDraft.number_of_people||0)){setError('請取消勾選退出學員，保留人數不能超過新的人數。');return}
    busy.current=true;setPending(true);setError('');setQuote(null);setReviewed(false);setOperationsReviewed(false)
    try{setQuote(await previewOrderAmendment(orderId,[withFeeInputs(nextDraft)]))}catch(e){setError(errorMessage(e))}finally{busy.current=false;setPending(false)}
  }
  const chooseReplacement = (id?: number) => {
    if (!draft) return
    edit({ replacement_coach_id: id })
    return preview({ ...draft, replacement_coach_id: id })
  }
  const confirm=async()=>{
    if(!draft||!quote?.quote_token||negotiationInvalid||originalFeeInvalid||coverageInvalid||quote.items?.some(row=>row.coach_availability?.blocked)||!reviewed||!reason.trim()||busy.current||(requiresOperationsReview&&!operationsReviewed))return
    busy.current=true;setPending(true);setError('')
    try{
      const saved=await confirmOrderAmendment(orderId,{changes:[withFeeInputs(draft)],quote_token:quote.quote_token,request_key:key.current,reason:reason.trim(),confirmed:true,reschedule,resort_operations_reviewed:operationsReviewed,notify_customer:notifyCustomer})
      setResult(saved)
      setUncertain(false)
      const updated = saved.order
      if (updated) {
        qc.setQueriesData<Order>({ queryKey: ['admin', 'orders', 'detail', orderId] }, updated)
        qc.setQueriesData<OrdersPage>({
          queryKey: ['admin', 'orders'],
          predicate: query => typeof query.queryKey[2] === 'object',
        }, page => page && { ...page, items: page.items.map(row => row.id === orderId ? { ...row, ...updated } : row) })
      }
      for (const resource of ['bookings', 'group-candidates', 'my-calendar', 'my-courses']) {
        qc.invalidateQueries({ queryKey: ['admin', resource], refetchType: 'none' })
      }
    }catch(e:any){setError(errorMessage(e));if(e?.response?.status&&e.response.status<500){setUncertain(false);setQuote(null);setReviewed(false);key.current=crypto.randomUUID()}else setUncertain(true)}finally{busy.current=false;setPending(false)}
  }
  const previewCancellation = async (amount?: number) => {
    if (!item || busy.current) return
    busy.current = true
    setPending(true); setError(''); setReviewed(false)
    try {
      const next = await previewPartialCancellation(orderId, {
        reservation_id: item.reservation_id, ...(amount === undefined ? {} : { refund_amount: amount }),
      })
      setCancellationQuote(next)
      setRefund(String(next.refund_amount))
    } catch (e) { setError(errorMessage(e)) }
    finally { busy.current = false; setPending(false) }
  }
  const saveCancellation = async () => {
    if (!item || !cancellationQuote || !canConfirmCancellation || !reviewed || !reason.trim() || busy.current) return
    busy.current = true
    setPending(true); setError('')
    try {
      setResult(await confirmPartialCancellation(orderId, {
        reservation_id: item.reservation_id, refund_amount: cancellationQuote.refund_amount,
        quote_token: cancellationQuote.quote_token, reason: reason.trim(), request_key: key.current, notify_customer: notifyCustomer,
      }))
      setUncertain(false)
      for (const query of ['orders', 'bookings', 'group-candidates', 'dashboard']) {
        qc.invalidateQueries({ queryKey: ['admin', query] })
      }
    } catch (e: any) {
      setError(errorMessage(e))
      if (e?.response?.status && e.response.status < 500) {
        setUncertain(false); setCancellationQuote(null); setReviewed(false)
        key.current = crypto.randomUUID()
      } else setUncertain(true)
    } finally { busy.current = false; setPending(false) }
  }
  const paymentsEntry = paymentsHref
    ? <Link to={paymentsHref} className="inline-flex min-h-11 items-center font-semibold underline">前往對帳與差額</Link>
    : <p className="text-sm">請由具對帳權限的人員處理</p>

  return <div className="fixed inset-0 z-[80] flex items-center justify-center bg-black/60 p-2 sm:p-4">
    <div ref={dialog} role="dialog" aria-modal="true" aria-labelledby="amendment-title" tabIndex={-1} className="flex max-h-[calc(100dvh-16px)] w-full max-w-3xl flex-col overflow-hidden rounded-xl bg-white text-gray-800 shadow-xl outline-none dark:bg-gray-800 dark:text-gray-100" onKeyDown={event=>{
      if(event.key==='Escape'&&!pending&&!uncertain){onClose();return}
      if(event.key!=='Tab')return
      const elements=Array.from(event.currentTarget.querySelectorAll<HTMLElement>('a[href],button:not(:disabled),input:not(:disabled),select:not(:disabled),textarea:not(:disabled),[tabindex="0"]')).filter(element=>element.getClientRects().length>0)
      const first=elements[0],last=elements[elements.length-1]
      if(event.shiftKey&&(document.activeElement===first||document.activeElement===dialog.current)){event.preventDefault();last?.focus()}else if(!event.shiftKey&&document.activeElement===last){event.preventDefault();first?.focus()}
    }}>
      <header className="border-b border-gray-200 px-5 py-4 dark:border-gray-700"><h2 id="amendment-title" className="text-lg font-semibold">{cancellingGroup ? '取消此組，保留其他課程' : '修改課程與試算差額'}</h2><p className="mt-1 text-xs text-gray-500 dark:text-gray-400">{cancellingGroup ? '原付款保留。確認後依試算建立待退差額。' : '先選課程 → 調整內容 → 預覽差額 → 確認保存。原付款與修改紀錄都會保留。'}</p></header>
      <div ref={content} className="space-y-5 overflow-y-auto p-4 sm:p-5">
        {quote && !result && !cancellingGroup && <AmendmentPriceBreakdown quote={quote}/>}
        {isLoading?<p role="status">正在讀取原訂單與可用設定…</p>:loadError?<div role="alert">{errorMessage(loadError)}<button onClick={()=>refetch()} className={`${button} ml-2`}>重新載入</button></div>:result?<section role="status" className="space-y-3 rounded-lg bg-green-50 p-4 text-green-900 dark:bg-green-950 dark:text-green-100"><h3 className="font-semibold">已保存第 {result.version} 版</h3>{result.resort_changes?.map(move=><p key={move.new_id}>上課雪場：{move.previous_name} → {move.new_name}</p>)}<p>新訂單金額：{money(result.settlement?.new_total??result.new_total,result.settlement?.currency)}</p><p>{resultBalanceLabel}{resultBalance!==0&&` ${money(Math.abs(resultBalance),result.settlement?.currency)}`}</p><PreservedBalances balances={result.preserved_balances}/>{result.settlement&&<p className="text-sm">台幣計價基準 {money(result.new_total)}；沿用訂單匯率1 TWD＝{result.settlement.rate} {result.settlement.currency}。</p>}{Boolean(result.original_equipment_coverages?.length)&&<p>已保存原加購與裝備協助的核對紀錄。</p>}{result.original_coach_fee_backfills?.map(entry => <p key={entry.reservation_id}>已補登原指定費 {money(entry.amount)}</p>)}<p className="text-sm">{result.notice}</p><AmendmentNoticeStatus receipt={result.notification}/><p className="text-sm">會員可在訂單詳情回報差額，行政請至「差額回報與核對」處理。這裡不會自動扣款或退款。</p>
          {paymentsEntry}
        </section>:<>
          <label className="block text-sm font-medium">要修改哪一組課程？<select className={field} value={selected||''} disabled={pending||uncertain||cancellingGroup||!data?.items.some(row=>!row.blocked_reason)} onChange={event=>choose(Number(event.target.value))}><option value="">請選擇課程</option>{data?.items.map((row, index)=><option key={row.reservation_id} value={row.reservation_id} disabled={!!row.blocked_reason}>課程 #{index + 1} · {row.resort}／{row.course_type} · {row.number_of_people}人{row.blocked_reason?`（${row.blocked_reason}）`:''}</option>)}</select></label>
          {item && !cancellingGroup && <button type="button" className={button} disabled={pending || uncertain} onClick={() => {
            setCancellingGroup(true); setNotifyCustomer(false); setReason(''); setReviewed(false)
            key.current = crypto.randomUUID()
            return previewCancellation()
          }}>取消此組，保留其他課程</button>}
          {cancellingGroup && cancellationQuote && <section className="space-y-3 rounded-lg border border-amber-400 p-4 text-sm">
            <h3 className="font-semibold">核對取消範圍與退費</h3>
            <dl className="grid grid-cols-2 gap-2">
              <dt>取消 {cancellationQuote.lesson_count} 堂 · 原應收</dt><dd className="text-right">{money(cancellationQuote.target_amount)}</dd>
              <dt>預設退費</dt><dd className="text-right">{money(cancellationQuote.default_refund_amount)}</dd>
              <dt>原實收</dt><dd className="text-right">{money(cancellationQuote.original_received, cancellationQuote.currency)}</dd>
              <dt>保留 {cancellationQuote.remaining_groups.length} 組 · 應收</dt><dd className="text-right">{money(cancellationQuote.new_total)}</dd>
              <dt>可退上限</dt><dd className="text-right">{money(cancellationQuote.max_refund_amount)}</dd>
              <dt>將產生的待退差額</dt><dd className="text-right">{money(cancellationQuote.native_refund_amount, cancellationQuote.currency)}</dd>
            </dl>
            <ul className="space-y-1">{cancellationQuote.remaining_groups.map(group => <li key={group.id}>
              保留課程 #{(data?.items.findIndex(row => row.reservation_id === group.id) ?? -1) + 1} · {money(group.amount)}
            </li>)}</ul>
            {cancellationQuote.insurance_review_required && <p role="status" className="font-semibold">此組有未沖正的預付保費扣款。確認後請另核對保險預付帳本。</p>}
            {!cancellationQuote.refund_allowed && <p role="alert">請調整退費金額並重新試算，再確認取消。</p>}
            <label className="block">調整退費金額（台幣整數）<input className={field} inputMode="numeric" value={refund} disabled={pending || uncertain}
              onChange={event => { setRefund(event.target.value); setReviewed(false) }} /></label>
            <label className="block">取消及退費原因（必填）<textarea className={field} maxLength={1000} value={reason} disabled={pending || uncertain}
              onChange={event => { setReason(event.target.value); setReviewed(false) }} /></label>
            <label className="flex min-h-11 items-center gap-3 text-sm"><input type="checkbox" checked={notifyCustomer} disabled={pending||uncertain} onChange={event=>setNotifyCustomer(event.target.checked)}/>通知客人（勾選才會寄 Email 給客人；站內通知照舊保留）</label>
            <label className="flex min-h-11 items-center gap-3"><input type="checkbox" checked={reviewed} disabled={!canConfirmCancellation || pending || uncertain}
              onChange={event => setReviewed(event.target.checked)} />已核對取消組、保留課程與待退差額</label>
          </section>}
          {!cancellingGroup && <>
          {Boolean(data?.items.length)&&data?.items.every(row=>row.blocked_reason)&&<p role="status" className="rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm leading-6 text-amber-900 dark:border-amber-800 dark:bg-amber-900/20 dark:text-amber-100">目前沒有可直接修改的課程：{Array.from(new Set(data.items.map(row=>row.blocked_reason))).join('；')}。原訂單與歷史紀錄會保留。</p>}
          {draft&&item&&settings&&<fieldset disabled={pending||uncertain} className="min-w-0 space-y-5 disabled:opacity-60">
            {!!item.resort_options?.length&&<label className="block text-sm">上課雪場<select className={field} value={target?.id??''} onChange={event=>chooseResort(Number(event.target.value))}>
              <option value="">沿用 {item.resort}</option>
              {item.resort_options.map(resort=><option key={resort.id} value={resort.id}>{resort.name}</option>)}
            </select></label>}
            {resortPaymentBlocked ? <section role="status" className="space-y-2 rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm leading-6 text-amber-900 dark:border-amber-800 dark:bg-amber-900/20 dark:text-amber-100">
              <p className="font-semibold">原有待結差額</p>
              <p>這張訂單先前的待補、待退或待核對款項，須先到「對帳與差額」處理。目前不能選新雪場。</p>
              <p>{resortBlockedReason}</p>
              <p className="font-semibold">本次改課的試算差額</p>
              <p>目前無法試算換場差額。結清後請重新開啟此視窗。換場預設沿用原價，舊差額仍在對帳頁處理。</p>
              {!pending && !uncertain && paymentsEntry}
            </section> : resortBlockedReason && <p className="text-sm">更換雪場：{resortBlockedReason}</p>}
            {target&&negotiationAvailable ? <fieldset className="space-y-2 text-sm">
              <legend className="font-medium">換雪場差額方式</legend>
              {([
                ['preserve','沿用原價'],['reprice','依目標雪場另計差額'],['negotiate','手動協商差額'],
              ] as const).filter(([mode])=>mode!=='negotiate'||!negotiationConflict).map(([mode,label])=>
                <label key={mode} className="flex min-h-11 items-center gap-3">
                  <input type="radio" name={`resort-price-${orderId}`} value={mode}
                    checked={mode===(negotiation?'negotiate':draft.reprice_resort?'reprice':'preserve')}
                    onChange={()=>choosePriceMode(mode)}/>{label}
                </label>)}
              {negotiationConflict&&<p role={negotiation?'alert':undefined}>手動協商差額僅適用單純換雪場，請先恢復其他課程條件。</p>}
              {negotiation&&!negotiationConflict&&<>
                <label className="block">協商金額（正數補款、負數退款、0 為不收退）
                  <input className={field} required value={negotiation.amount}
                    onChange={event=>editNegotiation({...negotiation,amount:event.target.value})}/>
                </label>
                {negotiation.amount&&!validNegotiationAmount&&<p role="alert">請輸入可記錄範圍內的台幣整數。</p>}
                <label className="block">協商原因（必填，僅雙權限人員可見）
                  <textarea className={field} required maxLength={1000} value={negotiation.reason}
                    onChange={event=>editNegotiation({...negotiation,reason:event.target.value})}/>
                </label>
              </>}
            </fieldset> : target&&<label className="flex min-h-11 items-center gap-3 text-sm">
              <input type="checkbox" checked={draft.reprice_resort??false} onChange={event=>choosePriceMode(event.target.checked?'reprice':'preserve')}/>
              <span>依目標雪場另計差額 <span className="block text-xs text-gray-500 dark:text-gray-400">預設沿用原議定應收，已付款的差額依原單幣別辦理。</span></span>
            </label>}
            {preserveConflict&&!negotiation&&<p role="alert" className="rounded-lg bg-red-50 p-3 text-sm text-red-700 dark:bg-red-950 dark:text-red-200">{resortPreserveConflict}</p>}
            {item.addon_fee!=null&&<p className="text-sm">原隨單加購 {money(item.addon_fee)} · 課程調整後沿用此金額</p>}
            <p className="rounded-lg bg-amber-50 p-3 text-sm leading-6 text-amber-900 dark:bg-amber-950 dark:text-amber-100">改期、更換模板或雪場時，舊簽署留底，已簽學員須重簽。已投保或標為不符投保資格的資料會轉行政重新核對。</p>
            {quote&&<p role="status" className="text-sm">本次須重新簽署：{quote.items.reduce((sum,row)=>sum+row.waiver_resign_count,0)} 位；投保重新核對：{quote.items.reduce((sum,row)=>sum+row.insurance_recheck_count,0)} 位。</p>}
            <div className="grid gap-4 sm:grid-cols-2"><label className="text-sm">新的人數<input className={field} type="number" min="1" step="1" value={draft.number_of_people} onChange={event=>edit({number_of_people:Number(event.target.value)})}/></label><label className="text-sm">上課語言<select className={field} value={draft.language} onChange={event=>edit({language:event.target.value as OrderAmendmentItem['language']})}><option value="zh">中文</option><option value="en">英文</option><option value="yue">粵語</option></select></label></div>
            <section className="rounded-lg border border-gray-200 p-3 dark:border-gray-600"><h3 className="text-sm font-semibold">核對學員程度人數</h3><div className="mt-2 grid grid-cols-2 gap-3 sm:grid-cols-4">{levels.map((level,index)=><label key={level} className="text-xs">等級 {index}<input className={field} type="number" min="0" step="1" value={draft.ability_level_counts?.[level]||0} onChange={event=>edit({ability_level_counts:{...draft.ability_level_counts,[level]:Number(event.target.value)}})}/></label>)}</div></section>
            <section className="rounded-lg border border-gray-200 p-3 dark:border-gray-600"><h3 className="text-sm font-semibold">保留哪些原學員？</h3><p className="mt-1 text-xs leading-6 text-gray-500 dark:text-gray-400">取消勾選的人會退出本課程，舊資料與簽署仍留底。增加人數會建立空白學員欄位，請稍後補資料，不會猜測姓名或代簽。</p>{item.members.map(member=><label key={member.id} className="mt-2 flex min-h-11 items-center gap-3 text-sm"><input type="checkbox" checked={draft.retained_member_ids?.includes(member.id)||false} onChange={event=>edit({retained_member_ids:event.target.checked?[...(draft.retained_member_ids||[]),member.id]:(draft.retained_member_ids||[]).filter(id=>id!==member.id)})}/>{member.name}</label>)}</section>
            {draft.courses.map((course, index) => {
              const original = course.booking_id === null ? undefined : item.courses.find(row => row.booking_id === course.booking_id)
              const originalTemplate = item.templates.find(row => row.id === original?.template_id)
              const originalType = originalTemplate?.course_type_id ?? item.course_type_id
              const originalName = original?.template_name || originalTemplate?.name
              const originalHours = original?.template_duration_hours ?? originalTemplate?.duration_hours
              const originalCategory = original?.course_category_name ?? originalTemplate?.course_category_name
              const originalLabel = originalName && originalHours != null
                ? templateLabel(originalName, originalHours, originalCategory) : ''
              const quotedLessonFee = quote?.items[0]?.courses?.find(row => row.booking_id === course.booking_id)?.fee_snapshot?.coach
              const originalOptionUnavailable = original?.template_id && course.template_id === original.template_id
                && !settings.templates.some(template => template.id === original.template_id)
              const groups = templateGroups(settings.templates, originalType, original?.template_id)
              const labelCounts = new Map<string, number>()
              for (const [, group] of groups) {
                for (const template of group.templates) {
                  const label = templateLabel(template.name, template.duration_hours, template.course_category_name)
                  labelCounts.set(label, (labelCounts.get(label) ?? 0) + 1)
                }
              }
              return <section key={course.booking_id ?? `new-${index}`} className="space-y-3 rounded-lg bg-gray-50 p-3 dark:bg-gray-900">
                <h3 className="text-sm font-semibold">第 {index + 1} 堂{course.booking_id === null ? '（新增）' : ''}</h3>
                {originalLabel && <p className="text-xs text-gray-600 dark:text-gray-300">
                  原課程模板：{originalLabel}
                </p>}
                <label className="block text-sm">課程模板<select className={field} value={course.template_id || ''} onFocus={() => openMenu('templates', course.booking_id ?? undefined)} onMouseDown={() => openMenu('templates', course.booking_id ?? undefined)} onChange={event => {
                  const next = selectTemplate(course, Number(event.target.value), settings.templates, original)
                  edit({ courses: draft.courses.map((row, i) => i === index ? next : row) })
                }}>
                  <option value="">請核對課程模板</option>
                  {originalOptionUnavailable && originalLabel && <option value={original.template_id} disabled>{originalLabel}（原模板）</option>}
                  {groups.map(([type, group]) =>
                    <optgroup key={type} label={group.label}>{group.templates.map(template => {
                      const label = templateLabel(template.name, template.duration_hours, template.course_category_name)
                      const duplicate = (labelCounts.get(label) ?? 0) > 1
                      return <option key={template.id} value={template.id}>
                        {label}{duplicate ? ` #${template.id}` : ''}{template.is_active ? '' : '（已停用）'}{template.is_active ? templateTag(course, template.id) : ''}
                      </option>
                    })}</optgroup>
                  )}
                </select></label>
                <div className="grid gap-3 sm:grid-cols-3">{(['date', 'start_time', 'end_time'] as const).map((key, i) =>
                  <label key={key} className="min-w-0 text-sm">{['日期', '開始時間', '結束時間'][i]}
                    <input className={`${field} min-w-0 max-w-full`} type={key === 'date' ? 'date' : 'time'} value={course[key]} onChange={event =>
                      edit({ courses: draft.courses.map((row, j) => j === index ? { ...row, [key]: event.target.value } : row) })
                    }/>
                  </label>
                )}</div>
                {!target && original && data?.lesson_coach_fee_enabled && (
                   <fieldset className="space-y-2 rounded-lg border border-gray-200 p-3 text-sm dark:border-gray-600">
                     <legend className="font-semibold">第 {index + 1} 堂指定費</legend>
                     <p>目前指定費 {original.recorded_coach_fee == null ? '未記錄，請核對原單' : money(original.recorded_coach_fee)}</p>
                     {quotedLessonFee != null && <p>本次試算指定費 {money(quotedLessonFee)}</p>}
                    {original.coach_fee_decision && <p>已存設定：{original.coach_fee_decision.mode === 'waive' ? '免收' : '按規則收'}</p>}
                     {!splitPurchaseBlock && original.can_remove && original.recorded_coach_fee != null && (
                       <>
                         <label className="block">收費方式
                           <select className={field} value={course.coach_fee_override?.mode ?? 'inherit'}
                             onChange={event => {
                               const mode = event.target.value as 'inherit' | 'charge' | 'waive'
                               setReschedule(false)
                               edit({
                                 reprice_coach_fee: false,
                                 courses: draft.courses.map((row, i) => i === index ? {
                                   ...row, coach_fee_override: mode === 'inherit' ? undefined : {
                                     mode, reason: row.coach_fee_override?.reason ?? '',
                                   },
                                 } : row),
                               })
                             }}>
                             <option value="inherit">沿用</option>
                             <option value="charge">按規則收</option>
                             <option value="waive">免收</option>
                           </select>
                         </label>
                         {course.coach_fee_override && <label className="block">逐堂調整原因
                           <input className={field} maxLength={1000} required
                             value={course.coach_fee_override.reason ?? ''} onChange={event => {
                               const decision = course.coach_fee_override
                               if (!decision) return
                               const reason = event.target.value
                               edit({courses: draft.courses.map((row, i) => i === index ? {
                                 ...row, coach_fee_override: {...decision, reason},
                               } : row)})
                             }}/>
                         </label>}
                       </>
                     )}
                   </fieldset>
                 )}
                {course.booking_id === null && item.lesson_sources !== undefined && <fieldset className="space-y-3 rounded-lg border border-violet-300 p-3 text-sm dark:border-violet-700">
                  <legend className="font-semibold">核對本堂學員來源</legend>
                  <p>每位學員選擇一筆已核實的原始堂次。新堂須另行完成保險資料及聲明書，原堂文件留存。</p>
                  {item.lesson_source_error ? <p role="alert">{item.lesson_source_error}</p> : <>
                    <p role="status">尚待核對 {item.lesson_sources.filter(member => !member.options.some(source =>
                      course.source_origin_ids?.includes(source.id))).length} 位學員</p>
                    {item.lesson_sources.map(member => {
                      const selectedSource = member.options.find(source => course.source_origin_ids?.includes(source.id))
                      return <fieldset key={member.logical_member_id} className="space-y-2 rounded-lg border border-gray-200 p-2 dark:border-gray-600">
                        <legend className="font-medium">{member.name}（學員 #{member.logical_member_id}）· {selectedSource ? '已核對' : '尚未核對'}</legend>
                        {member.options.map(source => <label key={source.id} className="flex min-h-11 items-center gap-3 rounded-md bg-white p-2 dark:bg-gray-800">
                          <input type="radio" name={`lesson-source-${index}-${member.logical_member_id}`} value={source.id}
                            checked={selectedSource?.id === source.id} onChange={() => {
                              const ids = (course.source_origin_ids ?? []).filter(id => !member.options.some(row => row.id === id))
                              edit({courses: draft.courses.map((row, i) => i === index ? {...row, source_origin_ids: [...ids, source.id]} : row)})
                            }}/>
                          <span className="min-w-0">
                            {source.date} · 原組 #{source.original_reservation_id}
                            <span className="block text-xs">學員 #{source.original_member_id} {source.name} {source.masked_number}</span>
                          </span>
                        </label>)}
                      </fieldset>
                    })}
                  </>}
                </fieldset>}
                <button type="button" className={button} disabled={draft.courses.length < 2 || (!!original && !original.can_remove)} onClick={() => removeCourse(index)}>移除這堂課</button>
              </section>
            })}
            <div className="flex flex-wrap items-center gap-3">
              <button type="button" className={button} disabled={draft.courses.length>=100} onClick={addCourse}>新增一堂課</button>
              {!!draft.removed_booking_ids?.length&&<p role="status" className="text-sm">確認後將移除 {draft.removed_booking_ids.length} 堂原有課程。</p>}
            </div>
            {splitPurchaseBlock && <p role="status" className="rounded-lg border border-amber-400 p-3 text-sm">{splitPurchaseBlock}</p>}
            <div className="grid gap-4 sm:grid-cols-2">
              <label className="text-sm">裝備服務
                <select className={field} value={draft.equipment||''} disabled={item.equipment_purchase_locked}
                  onFocus={()=>!splitPurchaseBlock&&openMenu('equipment')}
                  onMouseDown={()=>!splitPurchaseBlock&&openMenu('equipment')}
                  onChange={event=>edit({
                    equipment:(event.target.value||null) as OrderAmendmentItem['equipment'],
                    original_equipment_coverage:event.target.value==='purchaseAssistanceTime'?coverage:undefined,
                  })}>
                  <option value="">未選擇</option>
                  <option value="ownWithoutAssistance">自備裝備、不需協助</option>
                  <option value="rentWithoutyourself">自行租借、不需協助</option>
                  <option value="assistDuringCourse">課程時間內協助</option>
                  <option value="purchaseAssistanceTime" disabled={!!splitPurchaseBlock}>
                    加購裝備協助{item.equipment==='purchaseAssistanceTime'||coverage?'':priceTag(optionPrices?.equipment,unchanged('equipment'))}
                  </option>
                </select>
              </label>
              {draft.equipment==='purchaseAssistanceTime'&&<label className="text-sm">裝備協助時段
                <select className={field} value={draft.equipment_assistance_time_slot_id||''} disabled={!!splitPurchaseBlock}
                  onChange={event=>edit({equipment_assistance_time_slot_id:Number(event.target.value)||null})}>
                  <option value="">請選擇適用時段</option>
                  {settings.equipment_slots.map(slot=><option key={slot.id} value={slot.id}>{slot.name}</option>)}
                </select>
              </label>}
              <label className="text-sm">人工折抵金額
                <input className={field} type="text" inputMode="numeric" value={draft.discount_amount ? String(draft.discount_amount) : ''}
                  disabled={!!target||Boolean(coverage)} onChange={event=>{
                    const raw = event.target.value
                    if (/^\d*$/.test(raw) && Number.isSafeInteger(Number(raw))) edit({discount_amount:Number(raw)})
                  }}/>
              </label>
            </div>
            {coverageOption && <OriginalEquipmentCoverageFields
              coverage={coverage} blockedReason={coverageOption.blocked_reason} courses={draft.courses} fieldClass={field}
              onToggle={checked=>edit(checked?{
                equipment:'purchaseAssistanceTime',
                original_equipment_coverage:{
                  booking_id:draft.courses.filter(row=>row.booking_id!==null).length===1
                    ? draft.courses.find(row=>row.booking_id!==null)?.booking_id??0 : 0,
                  slot_id:draft.equipment_assistance_time_slot_id??0,
                  reference:'', reason:'',
                },
              }:{original_equipment_coverage:undefined})}
              onChange={change=>{if(coverage)edit({original_equipment_coverage:{...coverage,...change}})}}
            />}
            {coverageInvalid && <p role="alert" className="text-sm text-amber-800 dark:text-amber-200">
              請核對原折扣、原堂次、協助時段、憑據與原因，再預覽差額。
            </p>}
            {optionPricesFailed&&<p role="status" className="text-xs">加價金額暫時讀不到，選項改以預覽試算為準。<button type="button" className="ml-2 min-h-11 underline" onClick={()=>refetchPrices()}>重新讀取加價金額</button></p>}
            <label className="block text-sm">客人是否指定教練？
              <select className={field} value={designationSelectValue(draft)} disabled={!!splitPurchaseBlock}
                onFocus={()=>openMenu('coaches')} onMouseDown={()=>openMenu('coaches')}
                onChange={event=>edit(designationChange(event.target.value))}>
                {designatedWithoutCoach(draft)&&<option value="">客人指定（尚未排定教練）{!splitPurchaseBlock && '— 請選擇教練或改為不指定'}</option>}
                <option value="none">不指定（原人工排定教練符合條件時保留）</option>
                {settings.coaches.filter(coach=>coach.customer_selectable||coach.id===item.preferred_coach_id).map(coach=> {
                  const departed = coach.employment_end && coach.employment_end < todayInTaipei
                  const outsideDates = draft.courses.some(({ date }) => date && (
                    (coach.employment_start && date < coach.employment_start) || (coach.employment_end && date > coach.employment_end)
                  ))
                  return <option key={coach.id} value={coach.id}>
                    {coach.name}{departed ? '（已離職）' : outsideDates ? '（有堂次不在職）' : ''}
                    {coach.customer_selectable ? '' : '（原指定，現已隱藏）'}
                    {item.is_preferred_coach&&coach.id===item.preferred_coach_id?'':priceTag(target?null:optionPrices?.coaches?.[String(coach.id)],coachTagReliable)}
                  </option>
                })}
              </select>
            </label>
            {!splitPurchaseBlock&&designatedWithoutCoach(draft)&&<p role="alert" className="text-sm text-amber-700 dark:text-amber-300">這組目前是「客人指定、但還沒有教練」。請選擇指定教練，或改選「不指定」後再預覽差額。</p>}
            {originalFeeUnknown && <section className="space-y-3 rounded-lg border border-amber-400 p-3 text-sm">
              <h3 className="font-semibold">原指定費未記錄</h3>
              {canBackfillFee ? <>
                <p>依原訂單或收款憑據填寫本組原指定費合計。確定未收填 0。補登保留原應收與付款紀錄。</p>
                <label className="block">原指定費合計（台幣）
                  <input className={field} inputMode="numeric" value={originalFee.amount}
                    onChange={event => editOriginalFee({ ...originalFee, amount: event.target.value })}/>
                </label>
                <label className="block">原單依據與補登理由
                  <textarea className={field} maxLength={1000} value={originalFee.reason}
                    onChange={event => editOriginalFee({ ...originalFee, reason: event.target.value })}/>
                </label>
                {originalFeeInvalid && <p role="alert">請填寫有效的台幣整數金額及原單依據。</p>}
              </> : <p>請由具「修改與排課」及「對帳與差額」權限的行政核對原單。</p>}
            </section>}
            {canChargeZeroCoachFee && (
              <label className="flex min-h-11 items-center gap-3 text-sm">
                <input type="checkbox" checked={draft.charge_original_zero_coach_fee ?? false}
                  onChange={event => edit({ charge_original_zero_coach_fee: event.target.checked })}/>
                <span>這組原本沒有收指定教練費，這次要加收嗎？</span>
              </label>
            )}
            {!target && !hasLessonFeeOverride && coachChanged && (!originalFeeUnknown || (canBackfillFee && validOriginalFee) || draft.reprice_coach_fee) &&
              <label className="flex min-h-11 items-center gap-3 text-sm">
                <input type="checkbox" checked={draft.reprice_coach_fee??false} onChange={event=>{edit({reprice_coach_fee:event.target.checked});if(event.target.checked)startReprice()}}/>
                <span>另計指定教練費差額 {repriceTag}<span className="block text-xs text-gray-500 dark:text-gray-400">用原指定費與新指定費相減。只改時間與教練時沿用其餘原價。</span></span>
              </label>}
            {!target&&!hasLessonFeeOverride&&<label className="flex min-h-11 items-center gap-3 text-sm"><input type="checkbox" checked={reschedule} onChange={event=>{setReschedule(event.target.checked);setReviewed(false)}}/>{reconciledAddition?'沒有保留教練時，嘗試將全部堂次排給原組同一位教練':'沒有保留教練時，嘗試依新條件自動排課'}</label>}
            <label className="block text-sm">修改原因（必填）<textarea className={field} maxLength={1000} value={reason} onChange={event=>{setReason(event.target.value);setReviewed(false)}}/></label>
            <label className="flex min-h-11 items-center gap-3 text-sm"><input type="checkbox" checked={notifyCustomer} disabled={pending||uncertain} onChange={event=>setNotifyCustomer(event.target.checked)}/>通知客人（勾選才會寄 Email 給客人；站內通知照舊保留）</label>
          </fieldset>}
          {!!quote?.discount_date_warnings?.length && <div role="status" className="rounded-lg bg-amber-50 p-3 text-sm text-amber-900 dark:bg-amber-950 dark:text-amber-100">
            <p className="font-semibold">調整後有課程超出折扣碼適用日期</p>
            <ul className="list-disc pl-5">
              {quote.discount_date_warnings.map(warning => <li key={warning.reservation_id}>
                {warning.code_discount_amount != null
                  ? <>{warning.codes.join('、')} 原折抵 {money(warning.code_discount_amount)}</>
                  : <><div>受影響的折扣碼 {warning.codes.join('、')}</div>
                      <div>此課程組原折抵合計（含其他優惠） {money(warning.discount_amount)}</div></>}
              </li>)}
            </ul>
          </div>}
          {!!quote?.closure_warnings?.length && <div role="status" className="rounded-lg bg-amber-50 p-3 text-sm text-amber-900 dark:bg-amber-950 dark:text-amber-100">
            <p className="font-semibold">新時段已暫停前台接單，仍可保存行政修改。</p>
            <ul className="ml-5 list-disc">
              {quote.closure_warnings.map(warning => <li key={warning}>{warning}</li>)}
            </ul>
          </div>}
          {quote&&<section className="space-y-3 rounded-lg border border-violet-300 bg-violet-50 p-4 dark:border-violet-700 dark:bg-violet-950">
            <h3 className="font-semibold">請核對這次修改</h3>
            <dl className="grid grid-cols-2 gap-2 text-sm">
              <dt>原訂單金額</dt><dd className="text-right">{money(quote.settlement?.previous_total??quote.previous_total,quote.settlement?.currency)}</dd>
              <dt>新訂單金額</dt><dd className="text-right">{money(quote.settlement?.new_total??quote.new_total,quote.settlement?.currency)}</dd>
              {quote.negotiated_difference ? <>
                <dt>系統預設差額</dt><dd className="text-right">{money(quote.negotiated_difference.system_amount)}</dd>
                <dt>{quote.negotiated_difference.amount>0?'本次協商補款':quote.negotiated_difference.amount<0?'本次協商退款':'本次協商不收退'}</dt>
                <dd className="text-right font-semibold">{money(Math.abs(quote.negotiated_difference.amount))}</dd>
              </> : <>
                <dt>本次價差</dt><dd className="text-right font-semibold">{quote.difference_amount>0?'+':''}{money(quote.settlement?.difference_amount??quote.difference_amount,quote.settlement?.currency)}</dd>
              </>}
            </dl>
            {quote.settlement&&<p className="text-xs leading-6">台幣計價基準：原 {money(quote.previous_total)} → 新 {money(quote.new_total)}；沿用訂單匯率1 TWD＝{quote.settlement.rate} {quote.settlement.currency}。差額以原幣收退。</p>}
            {keepsOriginalPrice&&!quote.negotiated_difference&&<p className="text-sm font-semibold">沿用原應收，本次價差 NT$0</p>}
            {coachAvailability && <div role={coachAvailability.blocked ? 'alert' : 'status'} className="space-y-2 rounded-lg border border-amber-400 p-3 text-sm">
              <p className="whitespace-pre-wrap">{coachConflictMessage(coachAvailability.message, coachAvailability.coach_conflicts)}</p>
              {coachAvailability.candidates.length > 0 && !(splitPurchaseBlock && item?.is_preferred_coach) && <label className="block">可排候補教練
                <select className={field} value="" disabled={pending || uncertain} onChange={event => chooseReplacement(Number(event.target.value))}>
                  <option value="">請選擇候補教練</option>
                  {coachAvailability.candidates.map(coach => <option key={coach.id} value={coach.id}>{coach.name}</option>)}
                </select>
              </label>}
              {coachAvailability.selected_coach_id && <>
                {item?.is_preferred_coach && <p>改用候補後將取消原指定，指定費依本次試算結果核對。</p>}
                <button type="button" className={button} disabled={pending || uncertain} onClick={() => chooseReplacement()}>取消選擇候補</button>
              </>}
            </div>}
            {resortMoves.map(move=><ResortPreview key={move.new_id} move={move}/>)}
            {quote.payment_review_required&&<p className="text-sm">原付款連結可能已送出。請先到訂單對帳，核對原付款快照、帳戶及本次應收，再通知付款人。</p>}
            {requiresOperationsReview&&<label className="flex min-h-11 items-center gap-3 text-sm"><input type="checkbox" checked={operationsReviewed} disabled={pending||uncertain} onChange={event=>setOperationsReviewed(event.target.checked)}/>已核對並處理上述適用事項</label>}
            {feeReviewBlocker && <p role="alert" className="rounded-lg border border-amber-400 p-3 text-sm">
              僅供預覽，無法保存。{feeReviewBlocker}
            </p>}
            {quotedOriginalFee && <p className="text-sm">
              原價拆分：課程費 {money(quotedOriginalFee.course_fee)} · 補登原指定費 {money(quotedOriginalFee.amount)}
            </p>}
            {coachFeeChange&&<dl className="grid grid-cols-2 gap-2 text-sm">
              <dt>原指定教練費</dt><dd className="text-right">{money(coachFeeChange.previous_fee)}</dd>
              <dt>新指定教練費</dt><dd className="text-right">{money(coachFeeChange.new_fee)}</dd>
              <dt>指定教練費差額</dt><dd className="text-right">{coachFeeChange.difference_amount>0?'+':''}{money(coachFeeChange.difference_amount)}</dd>
            </dl>}
            {quotedAddonFee!=null&&<p className="text-sm">隨單加購 {money(quotedAddonFee)} · 本次金額不變</p>}
            {quote.items[0]?.original_equipment_coverage&&<p className="text-sm text-amber-800 dark:text-amber-200">原加購 {money(quote.items[0].original_equipment_coverage.addon_fee)} 已含所選裝備協助，本次不再收費。</p>}
            {!quote.items[0]?.original_equipment_coverage&&quote.items[0]?.addon_already_included&&quotedAddonFee!=null&&<p className="text-sm text-amber-800 dark:text-amber-200">此單匯入時已含加購協助 {money(quotedAddonFee)}，本次不重複收費</p>}
            <PreservedBalances balances={quote.preserved_balances}/>
            {!!resortMoves.length&&<p className="text-xs leading-6">已付款訂單的差額另行補退。未付款訂單使用本次確認的總額。</p>}
            {!resortMoves.length&&!quote.preserved_balances&&<p className="text-xs leading-6">這是本次改價，尚未實際收退。若原單已有未結清差額，保存後會合併計算；未付款訂單直接更新應付總額。</p>}<label className="flex min-h-11 items-center gap-3 text-sm"><input type="checkbox" disabled={pending||uncertain||coachAvailability?.blocked} checked={reviewed} onChange={event=>setReviewed(event.target.checked)}/>已核對課程、學員、原價、新價及差額</label></section>}
          </>}
        </>}
        {error&&<p role="alert" className="whitespace-pre-wrap break-words rounded-lg bg-red-50 p-3 text-sm text-red-700 dark:bg-red-950 dark:text-red-200">{error}</p>}
      </div>
      <footer className="flex flex-wrap justify-end gap-2 border-t border-gray-200 p-4 dark:border-gray-700"><button className={button} disabled={pending||uncertain} onClick={onClose}>{result?'完成':'關閉'}</button>
        {!result && (cancellingGroup ? <>
          <button className={button} disabled={pending || uncertain} onClick={() => {
            setCancellingGroup(false); setNotifyCustomer(false); setCancellationQuote(null); setError(''); setReviewed(false); setReason('')
          }}>返回修改課程</button>
          <button className={button} disabled={pending || uncertain || (cancellationQuote !== null && !refundFits)}
            onClick={() => previewCancellation(cancellationQuote ? refundAmount ?? undefined : undefined)}>{pending ? '處理中…' : '重新試算退費'}</button>
          <button className={`${button} border-red-600 bg-red-600 text-white`} disabled={pending || !canConfirmCancellation || !reviewed || !reason.trim()}
            onClick={saveCancellation}>{uncertain ? '以相同識別碼查詢／重試' : '確認只取消此組'}</button>
        </> : <><button className={button} disabled={pending||!draft||uncertain||sourceSelectionIncomplete||preserveConflict||negotiationInvalid||originalFeeInvalid||coverageInvalid||missingLessonFeeReason||designatedWithoutCoach(draft)} onClick={()=>preview()}>{pending?'處理中…':'預覽差額'}</button><button className={`${button} border-violet-600 bg-violet-600 text-white`} disabled={pending||!quote?.quote_token||sourceSelectionIncomplete||negotiationInvalid||originalFeeInvalid||coverageInvalid||missingLessonFeeReason||coachAvailability?.blocked||!reviewed||!reason.trim()||(requiresOperationsReview&&!operationsReviewed)} onClick={confirm}>{uncertain?'以相同識別碼查詢／重試':'確認保存修改'}</button></>)}
      </footer>
    </div>
  </div>
}

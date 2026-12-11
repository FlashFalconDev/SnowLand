import { useMemo, useState } from 'react'
import type { InsuranceOrderSummary, InsuranceRecord } from '../api/operations'

export function insuranceMonthDays(month: string) {
  const [year, number] = month.split('-').map(Number)
  const first = new Date(year, number - 1, 1)
  return [...Array(first.getDay()).fill(null), ...Array.from({ length:new Date(year,number,0).getDate() },(_,index)=>`${month}-${String(index+1).padStart(2,'0')}`)] as (string|null)[]
}

export function insuranceDayRecords(rows: InsuranceRecord[], date: string) {
  return rows.filter(row => row.course_dates.some(day => day.slice(0,10) === date))
}

// 一張訂單可能拆成多個課程組，這裡一律以整張訂單歸組。
export function groupInsuranceRows(rows: InsuranceRecord[]) {
  const groups = new Map<number | string, InsuranceRecord[]>()
  rows.forEach(row => {
    const key = row.order_id ?? (row.sn || row.order_number || `member-${row.id}`)
    const group = groups.get(key)
    if (group) group.push(row)
    else groups.set(key, [row])
  })
  return Array.from(groups, ([key, members]) => ({ key, rows: members }))
}

// 有學員列通過篩選的訂單一律保留；沒有時，只在未限定完成狀態與投保進度下，
// 保留仍有未建名額或完全沒有學員列的訂單。
export function insuranceVisibleOrders(orders: InsuranceOrderSummary[], filteredRows: InsuranceRecord[],
  { status, processingStatus, search }: { status: string; processingStatus: string; search: string }) {
  const listed = new Set(filteredRows.map(row => row.order_id))
  const keyword = search.trim().toLowerCase()
  return orders.filter(order => listed.has(order.order_id) || (status !== 'completed' && processingStatus === 'all'
    && (order.order_unbuilt_count > 0 || order.order_learner_count === 0)
    && (!keyword || `${order.sn} ${order.order_number} ${order.campus_name}`.toLowerCase().includes(keyword))))
}

export const insuranceIsExtraDay = (order: InsuranceOrderSummary, date: string) => !!order.order_extra_days?.some(item => item.date === date)

// 整單在這天有課或加保、但當日沒有學員列可顯示的訂單。
export function insuranceDayOrders(rows: InsuranceRecord[], orders: InsuranceOrderSummary[], date: string) {
  const shown = new Set(insuranceDayRecords(rows, date).map(row => row.order_id))
  return orders.filter(order => !shown.has(order.order_id)
    && (order.order_course_dates.includes(date) || insuranceIsExtraDay(order, date)))
}

export function insuranceGapRanges(dates: string[]) {
  const shift = (day: string, amount: number) => new Date(Date.parse(`${day}T00:00:00Z`) + amount * 86400000).toISOString().slice(0, 10)
  const sorted = Array.from(new Set(dates.map(day => day.slice(0, 10)))).sort()
  return sorted.slice(1).flatMap((next, index) => {
    const from = shift(sorted[index], 1), to = shift(next, -1)
    return from > to ? [] : [from === to ? from : `${from} 至 ${to}`]
  })
}

const orderColors = [
  'border-l-sky-500 dark:border-l-sky-500', 'border-l-fuchsia-500 dark:border-l-fuchsia-500', 'border-l-orange-500 dark:border-l-orange-500',
  'border-l-teal-500 dark:border-l-teal-500', 'border-l-indigo-500 dark:border-l-indigo-500', 'border-l-lime-600 dark:border-l-lime-600',
]
export const insuranceOrderColor = (key: number | string) => orderColors[(typeof key === 'number' ? key : Array.from(key).reduce((sum, letter) => sum + letter.charCodeAt(0), 0)) % orderColors.length]

export function InsuranceOrderHeader({ rows, order }: { rows?: InsuranceRecord[]; order?: InsuranceOrderSummary }) {
  const first = order ?? rows![0]
  const orderDates = first.order_course_dates
  const dates = orderDates ?? Array.from(new Set((rows ?? []).flatMap(row => row.course_dates))).sort()
  const gaps = orderDates ? insuranceGapRanges(orderDates) : []
  // 取消的課程組沒有加保日，從同單任一有效列取得。
  const extras = order?.order_extra_days ?? rows?.find(row => row.order_extra_days?.length)?.order_extra_days ?? []
  return <header className="break-words text-xs leading-6 text-gray-700 dark:text-gray-200">
    <h4 className="text-sm font-semibold text-gray-900 dark:text-white">訂單 {first.sn || first.order_number}</h4>
    <p>{orderDates ? '整單上課日' : '名單內上課日'}：{dates.join('、') || '尚無有效上課日'}</p>
    {!!gaps.length && <p className="font-medium text-amber-800 dark:text-amber-200">中間沒課：{gaps.join('、')}</p>}
    {!!extras.length && <p className="font-medium text-cyan-800 dark:text-cyan-200">加保日：{extras.map(item => item.note ? `${item.date}（${item.note}）` : item.date).join('、')}</p>}
    {first.order_pending_count !== undefined && <p>已建學員資料的待填人數：{first.order_pending_count}</p>}
    {!!first.order_cutoff_missing_count && <p className="text-amber-800 dark:text-amber-200">已截止欠件人數：{first.order_cutoff_missing_count}</p>}
    {!!first.order_unbuilt_count && <p className="text-amber-800 dark:text-amber-200">尚未建立學員資料的名額：{first.order_unbuilt_count}</p>}
  </header>
}

const ineligibleBadge = 'rounded bg-rose-100 text-rose-900 dark:bg-rose-900/40 dark:text-rose-200'
const isIneligible = (row: InsuranceRecord) => (row.insurance_qualification?.status ?? row.insurance_processing_status) === 'ineligible'

export default function InsuranceCalendar({ rows, orders = [], selectedDate, onSelect, showIneligible = rows.some(isIneligible) }: {
  rows: InsuranceRecord[]; orders?: InsuranceOrderSummary[]; selectedDate: string; onSelect: (date:string)=>void; showIneligible?: boolean
}) {
  const today = new Date()
  const thisMonth = `${today.getFullYear()}-${String(today.getMonth()+1).padStart(2,'0')}`
  const [month,setMonth] = useState(thisMonth)
  const days = useMemo(()=>insuranceMonthDays(month),[month])
  const move = (direction:number) => {
    const [year,number] = month.split('-').map(Number), date = new Date(year,number-1+direction,1)
    setMonth(`${date.getFullYear()}-${String(date.getMonth()+1).padStart(2,'0')}`)
    onSelect('')
  }
  const button = 'min-h-11 rounded-lg border border-gray-300 px-3 py-2 text-sm text-gray-700 dark:border-gray-600 dark:text-gray-100'
  return <section aria-label="保險作業月曆" className="mt-5 rounded-lg border border-gray-200 p-3 dark:border-gray-600">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h3 aria-live="polite" className="font-semibold text-gray-900 dark:text-white">{month.replace('-',' 年 ')} 月</h3>
      <div className="flex flex-wrap gap-2"><button aria-label="保險月曆上一個月" className={button} onClick={()=>move(-1)}>上月</button><button className={button} onClick={()=>{setMonth(thisMonth);onSelect('')}}>本月</button><button aria-label="保險月曆下一個月" className={button} onClick={()=>move(1)}>下月</button></div>
    </div>
    <p className="my-3 text-xs leading-6 text-gray-600 dark:text-gray-300">依上課日期查看目前篩選的學員；點日期看下方名單。同一學員當日只計一次。數字只計保險資料與投保進度，聲明書版本請看下方名單。資料填齊不代表已投保。下方名單依訂單分組，同單同色邊框；整單上課日、中間沒課與待填人數不受篩選影響。待填人數只計有有效堂次的課程組中，已建學員資料、保險資料待填且尚可收件者，已超過加保截止的欠件另列；尚未建立學員資料的名額依已訂人數另計；同一位已連結學員檔案的人分在不同課程組只計一人待填，未連結學員檔案的名額各自計算。加保日是承辦另外勾選的投保日，新增時須沒有課程，不計入當天學員人數；改課後仍保留，並標示與上課日重疊、超出期間或已無有效課日。選日期後，訂單依整單上課日與加保日列出，當天沒有學員資料列的訂單也會顯示摘要；學員人數只計當天的學員資料。</p>
    <div className="mb-3 flex flex-wrap gap-2 text-xs"><span className="rounded bg-amber-100 px-2 py-1 text-amber-900 dark:bg-amber-900/40 dark:text-amber-200">資料待補</span><span className="rounded bg-blue-100 px-2 py-1 text-blue-900 dark:bg-blue-900/40 dark:text-blue-200">資料已填</span><span className="rounded bg-violet-100 px-2 py-1 text-violet-900 dark:bg-violet-900/40 dark:text-violet-200">尚未投保／處理中</span><span className="rounded bg-green-100 px-2 py-1 text-green-900 dark:bg-green-900/40 dark:text-green-200">已投保</span>{showIneligible && <span className={`${ineligibleBadge} px-2 py-1`}>不符</span>}</div>
    <div className="grid grid-cols-7 text-center text-xs text-gray-500 dark:text-gray-400">{['日','一','二','三','四','五','六'].map(day=><span className="py-2" key={day}>{day}</span>)}</div>
    <div className="grid grid-cols-7 gap-1">{days.map((day,index)=>{
      if (!day) return <div key={`blank-${index}`} />
      const members=insuranceDayRecords(rows,day)
      const needsInsurance=members.filter(row=>row.insurance_qualification?.status !== 'ineligible' && row.insurance_qualification?.reason !== 'needs_manual_review')
      const missing=needsInsurance.filter(row=>!row.insurance_completed_at || row.insurance_id_needs_review).length
      const insured=members.filter(row=>row.insurance_processing_status==='insured').length
      const ineligible=members.filter(isIneligible).length
      const outstanding=members.length-insured-ineligible
      const extraOrders=orders.filter(order=>insuranceIsExtraDay(order,day)).length
      return <button key={day} aria-pressed={selectedDate===day} aria-label={`${day}，${members.length} 位學員，資料待補 ${missing} 位，資料已填 ${needsInsurance.length-missing} 位，尚未投保或處理中 ${outstanding} 位，已投保 ${insured} 位${showIneligible ? `，不符投保資格 ${ineligible} 位` : ''}${extraOrders ? `，加保日訂單 ${extraOrders} 張` : ''}`} onClick={()=>onSelect(selectedDate===day?'':day)}
        className={`min-h-[84px] min-w-0 rounded-lg border p-1 text-left text-xs sm:p-2 ${selectedDate===day?'border-violet-500 bg-violet-50 ring-1 ring-violet-500 dark:bg-violet-900/30':'border-gray-200 dark:border-gray-700'} text-gray-800 dark:text-gray-100`}>
        <span className="block font-semibold">{Number(day.slice(-2))}</span>
        {!!extraOrders && <span aria-hidden="true" className="mt-1 block rounded bg-cyan-100 text-center text-cyan-900 dark:bg-cyan-900/40 dark:text-cyan-200">加保日 {extraOrders}</span>}
        {!!members.length && <span className="mt-1 grid grid-cols-2 gap-1" aria-hidden="true"><span className="rounded bg-amber-100 text-center text-amber-900 dark:bg-amber-900/40 dark:text-amber-200">{missing}</span><span className="rounded bg-blue-100 text-center text-blue-900 dark:bg-blue-900/40 dark:text-blue-200">{needsInsurance.length-missing}</span><span className="rounded bg-violet-100 text-center text-violet-900 dark:bg-violet-900/40 dark:text-violet-200">{outstanding}</span><span className="rounded bg-green-100 text-center text-green-900 dark:bg-green-900/40 dark:text-green-200">{insured}</span>{showIneligible && <span className={`${ineligibleBadge} col-span-2 text-center`}>{ineligible}</span>}</span>}
      </button>
    })}</div>
    <div className="mt-3 flex min-h-11 flex-wrap items-center justify-between gap-2 text-sm text-gray-700 dark:text-gray-200"><span role="status">{selectedDate ? `${selectedDate}：${insuranceDayRecords(rows,selectedDate).length} 位學員，${groupInsuranceRows(insuranceDayRecords(rows,selectedDate)).length + insuranceDayOrders(rows,orders,selectedDate).length} 張訂單` : '下方顯示全部日期'}</span>{selectedDate && <button className={button} onClick={()=>onSelect('')}>清除日期篩選</button>}</div>
  </section>
}

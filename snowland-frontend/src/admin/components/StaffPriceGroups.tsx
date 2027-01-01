import type { StaffBookingGroupPrice, StaffBookingPriceGroup } from '../api/operations'
import { DisciplineBadge, disciplineFromText } from './DisciplineBadge'

const money = (value: number | null | undefined) => value === null || value === undefined ? '—' : `NT$ ${value.toLocaleString()}`

// 裝備費與語言費合併成一欄；兩者都沒有資料時顯示 —。
const otherFees = (price: StaffBookingGroupPrice) =>
  price.equipment_fee === null && price.language_fee === null ? null : (price.equipment_fee || 0) + (price.language_fee || 0)

function PriceCells({ price, label }: { price: StaffBookingGroupPrice | null; label: string }) {
  if (!price) return <tr><th scope="row" className="px-2 py-1 text-left font-normal">{label}</th><td colSpan={5} className="px-2 py-1 text-gray-500">{label === '原' ? '新增的組' : '已移除'}</td></tr>
  return <tr>
    <th scope="row" className="px-2 py-1 text-left font-normal">{label}</th>
    <td className="px-2 py-1 tabular-nums">{price.lessons} 堂</td>
    <td className="px-2 py-1 tabular-nums">{money(price.course_fee)}</td>
    <td className="px-2 py-1 tabular-nums">{money(price.coach_fee)}</td>
    <td className="px-2 py-1 tabular-nums">{money(otherFees(price))}</td>
    <td className="px-2 py-1 tabular-nums font-semibold">{money(price.subtotal)}</td>
  </tr>
}

export function StaffPriceGroups({ groups }: { groups: StaffBookingPriceGroup[] }) {
  return <div className="my-2 space-y-2">
    {groups.map((group, index) => <div key={group.id || index} className="overflow-x-auto rounded border border-gray-200 bg-white p-2 dark:border-gray-700 dark:bg-gray-800">
      <p className="flex items-center gap-1 font-semibold">
        <span>第 {index + 1} 組</span>
        <DisciplineBadge discipline={disciplineFromText(group.course_category)} />
        <span>{group.resort_name}</span>
      </p>
      <table className="mt-1 min-w-full text-xs">
        <thead><tr className="border-b border-gray-200 dark:border-gray-700">
          {['', '堂數', '課程費', '教練費', '裝備／語言', '小計'].map(head => <th key={head} scope="col" className="whitespace-nowrap px-2 py-1 text-left font-semibold">{head}</th>)}
        </tr></thead>
        <tbody>
          <PriceCells label="原" price={group.old} />
          <PriceCells label="新" price={group.new} />
        </tbody>
      </table>
      {!!group.new?.lesson_coach_fees?.length && <ul className="mt-2 space-y-1 text-xs">
        {group.new.lesson_coach_fees.map((fee, i) => <li key={i}>
          {fee.date} {fee.start} · 指定費 {money(fee.amount)}
        </li>)}
      </ul>}
    </div>)}
    <p className="text-xs text-gray-500 dark:text-gray-400">「原」是連結儲存時的金額；「新」是目前價格表試算（折扣前），客人結帳依目前價格表計價。舊連結沒有存分項時顯示 —。</p>
  </div>
}

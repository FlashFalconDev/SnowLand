import { useState } from 'react'
import { isAxiosError } from 'axios'
import { confirmMemberMerge, previewMemberMerge, type Customer, type MemberMergePreview } from '../api/customers'

const moveLabels: Record<string, string> = {
  orders: '訂單', payments: '付款紀錄', learners: '學員檔案', participant_accounts: '學員本人綁定',
  participant_guardians: '監護人綁定', accepted_invitations: '已接受的邀請',
  school_profile: '學校會員檔案', line_binding: '移入 LINE 綁定', retired_line_binding: '解除來源 LINE 綁定',
  loyalty_account: '點數／紅利帳戶', retired_loyalty_account: '結轉後清空的來源點數帳戶',
  loyalty_orders: '訂單點數紀錄', loyalty_referrals: '會員推薦紀錄',
  loyalty_entries: '點數／紅利流水', loyalty_reviews: '舊生審核紀錄',
}
const fieldClass = 'min-h-11 w-full rounded-lg border border-gray-300 bg-white px-3 text-sm dark:border-gray-600 dark:bg-gray-900'
const buttonClass = 'min-h-11 rounded-lg border px-3 text-sm font-semibold disabled:opacity-50'

function mergeError(error: unknown) {
  if (isAxiosError(error)) {
    return error.response?.data?.msg || error.response?.data?.detail || '無法處理合併，請重新預覽。'
  }
  return '無法處理合併，請重新預覽。'
}

export default function MemberMergePanel({ customer, targets, onBusy, onCancel, onMerged, onRefreshCustomers }: {
  customer: Customer
  targets: Pick<Customer, 'id' | 'name' | 'email'>[]
  onBusy: (busy: boolean) => void
  onCancel: () => void
  onMerged: (targetId: number) => void
  onRefreshCustomers: () => void
}) {
  const [search, setSearch] = useState('')
  const [targetId, setTargetId] = useState<number | null>(null)
  const [plan, setPlan] = useState<MemberMergePreview | null>(null)
  const [agreed, setAgreed] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const source = plan?.accounts[0] ?? customer
  const matches = targets.filter(({ name, email, id }) => id === targetId
    || `${name} ${email}`.toLowerCase().includes(search.trim().toLowerCase()))

  async function preview() {
    if (!targetId || busy) return
    setPlan(null)
    setAgreed(false)
    setError('')
    setBusy(true)
    onBusy(true)
    try {
      setPlan(await previewMemberMerge(customer.id, targetId))
    } catch (e) {
      setError(mergeError(e))
    } finally {
      setBusy(false)
      onBusy(false)
    }
  }

  async function confirm() {
    if (!targetId || !agreed || !plan?.preview_token || busy) return
    setError('')
    setBusy(true)
    onBusy(true)
    try {
      await confirmMemberMerge(customer.id, targetId, plan.preview_token)
      onMerged(targetId)
    } catch (e) {
      setPlan(null)
      setAgreed(false)
      setError(mergeError(e))
      if (isAxiosError(e) && !e.response) onRefreshCustomers()
    } finally {
      setBusy(false)
      onBusy(false)
    }
  }

  return (
    <section aria-labelledby="member-merge-title" className="space-y-3 rounded-xl border border-violet-300 bg-violet-50/60 p-4 dark:border-violet-900 dark:bg-gray-800">
      <h3 id="member-merge-title" className="font-semibold">合併帳號</h3>
      <p className="break-all text-sm">來源帳號（合併後停用）　{source.name} · {source.email} · #{source.id}</p>
      <label className="block text-sm">
        搜尋保留帳號
        <input className={fieldClass} value={search} disabled={busy} onChange={(event) => setSearch(event.target.value)} />
      </label>
      <div>
        <label htmlFor="member-merge-target" className="block text-sm">保留帳號</label>
        <select id="member-merge-target" className={fieldClass} value={targetId ?? ''} disabled={busy} onChange={(event) => {
          setTargetId(Number(event.target.value) || null)
          setPlan(null)
          setAgreed(false)
          setError('')
        }}>
          <option value="">{matches.length ? '選擇要保留的帳號' : '找不到符合條件的帳號'}</option>
          {matches.map((target) => <option key={target.id} value={target.id}>{target.name} · {target.email} · #{target.id}</option>)}
        </select>
      </div>
      <div className="flex flex-wrap gap-2">
        <button type="button" className={buttonClass} disabled={busy || !targetId} onClick={() => void preview()}>預覽移轉資料</button>
        <button type="button" className={buttonClass} disabled={busy} onClick={onCancel}>取消合併</button>
      </div>
      {busy && <p role="status" className="text-sm">正在處理帳號資料…</p>}
      {error && <p role="alert" className="text-sm text-red-700 dark:text-red-300">{error}</p>}
      {plan && (
        <div className="space-y-3 border-t border-violet-200 pt-3 text-sm dark:border-violet-900">
          <p className="break-all">保留帳號　{plan.accounts[1].name} · {plan.accounts[1].email} · #{plan.accounts[1].id}</p>
          {plan.conflicts.length > 0 && (
            <div role="alert" className="rounded-lg bg-red-50 p-3 text-red-800 dark:bg-red-950 dark:text-red-200">
              <h4 className="font-semibold">目前無法合併</h4>
              <ul className="list-disc pl-5">{plan.conflicts.map((reason) => <li key={reason}>{reason}</li>)}</ul>
            </div>
          )}
          <h4 className="font-semibold">待移轉的訂單</h4>
          {plan.orders.some(order => !order.is_deleted) ? (
            <ul className="max-h-40 list-disc overflow-auto pl-5">
              {plan.orders.filter(order => !order.is_deleted).map((order) => <li key={order.pk}>{order.order_number || `#${order.pk}`}
                {order.is_test && '（測試）'}</li>)}
            </ul>
          ) : <p>來源帳號沒有訂單。</p>}
          <h4 className="font-semibold">資料異動</h4>
          {Object.keys(plan.counts).length ? (
            <ul className="list-disc pl-5">
              {Object.entries(plan.counts).map(([kind, count]) => <li key={kind}>{moveLabels[kind]} {count} 筆</li>)}
            </ul>
          ) : <p>這次合併只會停用來源帳號。</p>}
          {source.email.toLowerCase() !== plan.accounts[1].email.toLowerCase() && (
            <div className="space-y-2 rounded-lg bg-amber-50 p-3 text-amber-950 dark:bg-amber-950 dark:text-amber-100">
              <div className="break-all">
                <p>來源信箱：{source.email}</p>
                <p>保留信箱：{plan.accounts[1].email}</p>
              </div>
              <p>來源信箱合併後無法用密碼或 Google 登入、無法重新註冊、申請重設密碼不會寄信（客人畫面仍顯示已收到）、含此信箱的訂單匯入會被拒。請先通知會員改用保留信箱。</p>
            </div>
          )}
          {plan.retired_referral_code && <p>來源推薦碼將停用，已產生的推薦紀錄會保留。</p>}
          <p>既有訂單的聯絡資料、付款金額及簽署紀錄會留在原訂單。</p>
          {plan.preview_token && (
            <>
              <label className="flex min-h-11 items-center gap-2">
                <input type="checkbox" checked={agreed} disabled={busy} onChange={(event) => setAgreed(event.target.checked)} />
                已核對是同一位會員，確認停用來源帳號，並已通知或將通知會員改用保留信箱
              </label>
              <button type="button" className={`${buttonClass} bg-violet-700 text-white`}
                disabled={busy || !agreed} onClick={() => void confirm()}>確認合併</button>
            </>
          )}
        </div>
      )}
    </section>
  )
}

/**
 * 會員管理（接 API）
 */
import { useEffect, useState } from 'react'
import { keepPreviousData, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { campusScopeKey, currentClientCode } from '@/utils/tenant'
import { Search, Eye, Mail, Phone, X, Loader2, AlertCircle, Shield } from 'lucide-react'
import { fetchCustomerMergeTargets, fetchCustomers, type Customer } from '../api/customers'
import { fetchAdminMe } from '../api/auth'
import { hasAdminPermission } from '../permissions'
import ManualNotificationComposer from '../components/ManualNotificationComposer'
import MemberLoyaltyPanel from '../components/MemberLoyaltyPanel'
import LoyaltyPolicyPanel from '../components/LoyaltyPolicyPanel'
import MemberMergePanel from '../components/MemberMergePanel'

const PRIMARY = '#8b5cf6'

export default function CustomersPage({ loyalty = false }: { loyalty?: boolean }) {
  const queryClient = useQueryClient()
  const { data: adminMe } = useQuery({ queryKey: ['admin', 'me'], queryFn: fetchAdminMe })
  const [search, setSearch] = useState('')
  const [appliedSearch, setAppliedSearch] = useState('')
  const [page, setPage] = useState(1)
  // Debounce only: apply the typed search and reset paging in one render so a
  // search started on page 2+ sends a single request. Never repeats on its own.
  useEffect(() => {
    const next = search.trim()
    if (next === appliedSearch) return
    const timer = window.setTimeout(() => { setAppliedSearch(next); setPage(1) }, 300)
    return () => window.clearTimeout(timer)
  }, [search, appliedSearch])
  const { data, isLoading, error } = useQuery({
    queryKey: ['admin', 'customers', { loyalty, search: appliedSearch, page }],
    queryFn: () => fetchCustomers({ loyalty, search: appliedSearch, page }),
    placeholderData: keepPreviousData,
    retry: false, refetchOnWindowFocus: false, refetchOnReconnect: false, refetchInterval: false,
  })
  const filtered = data?.list ?? []
  const total = data?.total ?? 0
  const pageCount = Math.max(data?.totalPages ?? 1, 1)
  const currentPage = Math.min(data?.page ?? page, pageCount)

  const [viewingId, setViewingId] = useState<number | null>(null)
  const [mergeComplete, setMergeComplete] = useState(false)

  const listed = viewingId ? filtered.find((c) => c.id === viewingId) : undefined
  // A merged target may sit on another page; load that one member directly.
  const { data: single } = useQuery({
    queryKey: ['admin', 'customers', { loyalty, id: viewingId }],
    queryFn: () => fetchCustomers({ loyalty, id: viewingId ?? undefined }),
    enabled: !!viewingId && !listed,
    retry: false, refetchOnWindowFocus: false, refetchOnReconnect: false, refetchInterval: false,
  })
  const viewing = listed ?? (viewingId ? single?.list.find((c) => c.id === viewingId) : null)
  const canManageStaff = !!adminMe?.user && hasAdminPermission(adminMe.user, 'staff')
    && (adminMe.user.is_superuser || adminMe.user.role === 'hq_admin')
  const canMerge = !loyalty && hasAdminPermission(adminMe?.user, 'member_merge')
    && (localStorage.getItem(campusScopeKey(currentClientCode())) || 'all') === 'all'
  const { data: mergeCandidates = [] } = useQuery({
    queryKey: ['admin', 'customers', 'merge-targets'],
    queryFn: fetchCustomerMergeTargets,
    // Only when the drawer can actually offer 合併帳號 for this member.
    enabled: canMerge && !!viewing && viewing.is_active === true && !viewing.is_manager && !viewing.is_coach,
    retry: false, refetchOnWindowFocus: false, refetchOnReconnect: false, refetchInterval: false,
  })

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-gray-900 dark:text-white">{loyalty ? '會員制度與舊生審核' : '會員管理'}</h1>
        <p className="text-gray-500 dark:text-gray-400 mt-1">查看目前校區範圍內的會員資料、預約紀錄與滑雪程度</p>
      </div>
      {loyalty && <LoyaltyPolicyPanel />}

      <div className="bg-white dark:bg-gray-800 rounded-xl border border-gray-200 dark:border-gray-700 p-4">
        <div className="relative">
          <Search size={16} className="absolute left-3 top-1/2 -translate-y-1/2 text-gray-400" />
          <input type="text" value={search} onChange={(e) => setSearch(e.target.value)} placeholder="搜尋姓名 / Email..."
            className="w-full pl-9 pr-4 py-2 bg-gray-50 dark:bg-gray-700 border border-gray-200 dark:border-gray-600 rounded-lg text-sm dark:text-white focus:outline-none focus:ring-2 focus:ring-[#8b5cf6]/30" />
        </div>
      </div>

      <div className="bg-white dark:bg-gray-800 rounded-xl border border-gray-200 dark:border-gray-700 overflow-hidden">
        {isLoading ? (
          <div className="flex items-center justify-center py-20"><Loader2 size={32} className="animate-spin" style={{ color: PRIMARY }} /></div>
        ) : error ? (
          <div className="p-8 text-center"><AlertCircle size={32} className="mx-auto mb-3 text-red-500" /><p className="text-sm text-red-600">載入失敗</p></div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead className="bg-gray-50 dark:bg-gray-700">
                <tr>
                  <th className="px-5 py-3 text-left font-medium text-gray-600 dark:text-gray-300">會員</th>
                  <th className="px-5 py-3 text-left font-medium text-gray-600 dark:text-gray-300 hidden md:table-cell">聯絡資訊</th>
                  <th className="px-5 py-3 text-left font-medium text-gray-600 dark:text-gray-300 hidden lg:table-cell">年齡層</th>
                  <th className="px-5 py-3 text-left font-medium text-gray-600 dark:text-gray-300">總預約</th>
                  <th className="px-5 py-3 text-left font-medium text-gray-600 dark:text-gray-300 hidden md:table-cell">總消費</th>
                  <th className="px-5 py-3 text-left font-medium text-gray-600 dark:text-gray-300 hidden xl:table-cell">最近上課</th>
                  <th className="px-5 py-3 text-right font-medium text-gray-600 dark:text-gray-300">操作</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-gray-100 dark:divide-gray-700">
                {filtered.map((c) => (
                  <tr key={c.id} className="hover:bg-gray-50 dark:hover:bg-gray-700 transition-colors">
                    <td className="px-5 py-3">
                      <div className="flex items-center gap-3">
                        <div className="w-10 h-10 rounded-full flex items-center justify-center text-white font-medium flex-shrink-0" style={{ backgroundColor: PRIMARY }}>
                          {(c.name || c.email).charAt(0).toUpperCase()}
                        </div>
                        <div className="font-medium text-gray-900 dark:text-white whitespace-nowrap">{c.name}</div>
                        {c.is_active === false && <span className="text-xs text-gray-500 dark:text-gray-400">已停用</span>}
                      </div>
                    </td>
                    <td className="px-5 py-3 text-gray-600 dark:text-gray-300 hidden md:table-cell">
                      <div className="text-xs">{c.email}</div>
                      {c.phone && <div className="text-xs font-mono">{c.phone}</div>}
                    </td>
                    <td className="px-5 py-3 text-gray-600 dark:text-gray-300 hidden lg:table-cell whitespace-nowrap">{c.age_range || '—'}</td>
                    <td className="px-5 py-3 text-gray-900 dark:text-white whitespace-nowrap"><span className="font-medium">{c.total_reservations}</span> 次</td>
                    <td className="px-5 py-3 font-medium text-gray-900 dark:text-white hidden md:table-cell whitespace-nowrap">NT$ {c.total_spent.toLocaleString()}</td>
                    <td className="px-5 py-3 text-gray-600 dark:text-gray-300 hidden xl:table-cell whitespace-nowrap">{c.last_visit || '—'}</td>
                    <td className="px-5 py-3 text-right">
                      <button aria-label={`查看會員 ${c.name}`} onClick={() => { setMergeComplete(false); setViewingId(c.id) }} className="min-h-11 min-w-11 p-2 text-gray-500 hover:bg-gray-100 dark:hover:bg-gray-700 rounded-lg"><Eye size={16} /></button>
                    </td>
                  </tr>
                ))}
                {filtered.length === 0 && (
                  <tr><td colSpan={7} className="px-5 py-16 text-center text-sm text-gray-500 dark:text-gray-400">{appliedSearch ? '沒有符合條件的會員' : '尚未有會員資料'}</td></tr>
                )}
              </tbody>
            </table>
          </div>
        )}
        <div className="flex items-center justify-between px-5 py-4 border-t border-gray-200 dark:border-gray-700">
          <div className="text-sm text-gray-600 dark:text-gray-400">共 <span className="font-medium">{total}</span> 位會員</div>
          {pageCount > 1 && <div className="flex items-center gap-2 text-sm text-gray-600 dark:text-gray-400">
            <button type="button" disabled={currentPage === 1} onClick={() => setPage(Math.max(currentPage - 1, 1))} className="min-h-11 rounded-lg border border-gray-200 px-3 py-2 disabled:opacity-40 dark:border-gray-600">上一頁</button>
            <span className="px-2">{currentPage} / {pageCount}</span>
            <button type="button" disabled={currentPage === pageCount} onClick={() => setPage(Math.min(currentPage + 1, pageCount))} className="min-h-11 rounded-lg border border-gray-200 px-3 py-2 disabled:opacity-40 dark:border-gray-600">下一頁</button>
          </div>}
        </div>
      </div>

      {viewing && <CustomerDetailDrawer key={viewing.id} customer={viewing}
        canManageStaff={canManageStaff && !loyalty} loyalty={loyalty} mergeComplete={mergeComplete}
        onClose={() => { setViewingId(null); setMergeComplete(false) }}
        mergeTargets={canMerge && viewing.is_active ? mergeCandidates.filter((c) => c.id !== viewing.id
          && c.is_active === true && !c.is_manager && !c.is_coach) : []}
        onRefreshCustomers={() => void queryClient.invalidateQueries({ queryKey: ['admin', 'customers'] })}
        onMerged={(targetId) => {
          setViewingId(targetId)
          setMergeComplete(true)
          setSearch('')
          setAppliedSearch('')
          setPage(1)
          void queryClient.invalidateQueries({ queryKey: ['admin'] })
        }} />}
    </div>
  )
}

function CustomerDetailDrawer({ customer, canManageStaff, loyalty, mergeComplete, onClose, mergeTargets, onMerged, onRefreshCustomers }: {
  customer: Customer
  canManageStaff: boolean
  loyalty: boolean
  mergeComplete: boolean
  onClose: () => void
  mergeTargets: Pick<Customer, 'id' | 'name' | 'email'>[]
  onMerged: (targetId: number) => void
  onRefreshCustomers: () => void
}) {
  const [composing, setComposing] = useState(false)
  const [merging, setMerging] = useState(false)
  const [mergeBusy, setMergeBusy] = useState(false)
  const { data: adminMe } = useQuery({ queryKey: ['admin', 'me'], queryFn: fetchAdminMe })
  const canNotify = hasAdminPermission(adminMe?.user, 'notifications') && hasAdminPermission(adminMe?.user, 'member_directory') && !loyalty
    && !['campus_manager', 'campus_principal'].includes(adminMe?.user?.role || '')
  return (
    <>
      {composing && <ManualNotificationComposer initialTarget={{ kind: 'member', id: customer.id, label: customer.name }} onClose={() => setComposing(false)} />}
      <div className="fixed inset-0 z-40 bg-black/50 animate-fadeIn" onClick={mergeBusy ? undefined : onClose} />
      <div role="dialog" aria-modal="true" aria-label={`${customer.name}的會員資料`} className="fixed inset-y-0 right-0 z-50 w-full max-w-xl bg-white dark:bg-gray-800 shadow-2xl flex flex-col animate-slideIn">
        <div className="px-6 py-4 flex items-center justify-between text-white" style={{ background: `linear-gradient(135deg, ${PRIMARY} 0%, #7c3aed 100%)` }}>
          <h2 className="text-lg font-semibold">{customer.name}</h2>
          <button onClick={onClose} disabled={mergeBusy} aria-label="關閉會員資料" className="text-white/80 hover:text-white"><X size={20} /></button>
        </div>

        <div className="flex-1 overflow-y-auto p-6 space-y-6">
          {mergeComplete && <p role="status" className="rounded-lg bg-green-50 p-3 text-sm text-green-800">帳號已合併，來源帳號已停用。</p>}
          {canNotify && <button onClick={() => setComposing(true)} className="rounded-lg bg-violet-500 px-4 py-2 text-sm font-semibold text-white">發送站內通知給此會員</button>}
          {!customer.is_manager && !customer.is_coach && mergeTargets.length > 0 && (
            merging
              ? <MemberMergePanel customer={customer} targets={mergeTargets} onBusy={setMergeBusy}
                onCancel={() => setMerging(false)} onMerged={onMerged} onRefreshCustomers={onRefreshCustomers} />
              : <button type="button" onClick={() => setMerging(true)} className="ml-2 min-h-11 rounded-lg border border-violet-500 px-4 text-sm font-semibold text-violet-700 dark:text-violet-300">合併帳號</button>
          )}
          {loyalty && <MemberLoyaltyPanel userId={customer.id} />}
          <div className="grid grid-cols-2 gap-3">
            <div className="bg-gray-50 dark:bg-gray-700 rounded-lg p-4">
              <div className="text-xs text-gray-500 dark:text-gray-400">總預約次數</div>
              <div className="text-2xl font-bold text-gray-900 dark:text-white mt-1">{customer.total_reservations}</div>
            </div>
            <div className="bg-gray-50 dark:bg-gray-700 rounded-lg p-4">
              <div className="text-xs text-gray-500 dark:text-gray-400">總消費金額</div>
              <div className="text-2xl font-bold mt-1" style={{ color: PRIMARY }}>NT$ {customer.total_spent.toLocaleString()}</div>
            </div>
          </div>

          <section>
            <h3 className="text-sm font-semibold text-gray-900 dark:text-white mb-3">聯絡資料</h3>
            <div className="space-y-2 text-sm">
              <div className="flex items-center gap-3 p-3 bg-gray-50 dark:bg-gray-700 rounded-lg"><Mail size={16} className="text-gray-400" /><span className="text-gray-900 dark:text-white">{customer.email}</span></div>
              {customer.phone && <div className="flex items-center gap-3 p-3 bg-gray-50 dark:bg-gray-700 rounded-lg"><Phone size={16} className="text-gray-400" /><span className="text-gray-900 dark:text-white font-mono">{customer.phone}</span></div>}
              {customer.age_range && <div className="flex items-center gap-3 p-3 bg-gray-50 dark:bg-gray-700 rounded-lg"><span className="text-xs text-gray-500 w-20">年齡層</span><span className="text-gray-900 dark:text-white">{customer.age_range}</span></div>}
            </div>
          </section>

          <section>
            <h3 className="text-sm font-semibold text-gray-900 dark:text-white mb-3">滑雪程度</h3>
            {customer.snowboard_skills.length > 0 && (
              <div className="mb-4">
                <h4 className="text-xs text-gray-500 dark:text-gray-400 mb-2">單板技能</h4>
                <div className="flex flex-wrap gap-1">
                  {customer.snowboard_skills.map((s) => <span key={s} className="px-2.5 py-1 bg-purple-100 text-purple-700 dark:bg-purple-900/30 dark:text-purple-400 rounded-full text-xs font-medium">{s}</span>)}
                </div>
              </div>
            )}
            {customer.ski_skills.length > 0 && (
              <div className="mb-4">
                <h4 className="text-xs text-gray-500 dark:text-gray-400 mb-2">雙板技能</h4>
                <div className="flex flex-wrap gap-1">
                  {customer.ski_skills.map((s) => <span key={s} className="px-2.5 py-1 bg-blue-100 text-blue-700 dark:bg-blue-900/30 dark:text-blue-400 rounded-full text-xs font-medium">{s}</span>)}
                </div>
              </div>
            )}
            {customer.snowboard_skills.length === 0 && customer.ski_skills.length === 0 && (
              <p className="text-sm text-gray-500 dark:text-gray-400">尚未填寫滑雪程度</p>
            )}
          </section>

          {customer.last_visit && (
            <div className="text-xs text-gray-500 text-center pt-4 border-t border-gray-200 dark:border-gray-700">最近上課：{customer.last_visit}</div>
          )}

          {canManageStaff && <section>
            <h3 className="text-sm font-semibold text-gray-900 dark:text-white mb-3 flex items-center gap-2">
              <Shield size={14} style={{ color: PRIMARY }} />後台權限
            </h3>
            <p className="text-sm text-gray-500 dark:text-gray-400">角色、負責校區及功能權限請在員工權限一起設定，避免漏掉必要範圍。</p>
            <Link to={`../staff?q=${encodeURIComponent(customer.email)}`} className="mt-3 inline-flex min-h-11 items-center rounded-lg px-4 py-2 text-sm font-medium text-white hover:opacity-90" style={{ backgroundColor: PRIMARY }}>
              前往員工權限設定此人
            </Link>
          </section>}
        </div>
      </div>
    </>
  )
}

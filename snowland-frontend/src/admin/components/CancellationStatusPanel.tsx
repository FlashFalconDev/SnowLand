import { useEffect, useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { processOrderCancellation, type Order } from '../api/orders'
import { useNotification } from '../context'

import { formatPaymentValue, parsePaymentValue } from '../../utils/settlementPreview'

type Decision = 'approved' | 'rejected' | 'refunded'
const names: Record<string, string> = { requested: '待審核', approved: '已核准，待完成退款', rejected: '已駁回', refunded: '已記錄退款完成' }
const decisions = { approved: '核准取消', rejected: '駁回申請', refunded: '記錄退款完成' }

export default function CancellationStatusPanel({ cancellation, readOnly, approvalBlocked, activeGroupCount }: { cancellation: NonNullable<Order['cancellation']>; readOnly: boolean; approvalBlocked: boolean; activeGroupCount: number }) {
  const qc = useQueryClient(); const notify = useNotification()
  const [decision, setDecision] = useState<Decision | null>(null)
  const [acknowledged, setAcknowledged] = useState(false)
  const [error, setError] = useState('')
  const [received,setReceived]=useState(''),[refund,setRefund]=useState(''),[reviewNote,setReviewNote]=useState('')
  const [nativeReceived,setNativeReceived]=useState(''),[nativeRefund,setNativeRefund]=useState('')
  const needsReview=!!cancellation.requires_cash_review&&cancellation.actual_received_amount==null
  const native=cancellation.currency_snapshot?.currency ? cancellation.currency_snapshot : null
  const manualNative=native?.cash_review?.accounting_mode==='original_receipt_ratio'
  const refundLabel=native?native.refund_amount==null?'待核對實收款':formatPaymentValue(native.refund_amount,native.currency):`NT$ ${(cancellation.refund_amount??0).toLocaleString()}`
  const receivedMinor=native ? parsePaymentValue(nativeReceived,native.currency) : null
  const refundMinor=native ? parsePaymentValue(nativeRefund,native.currency) : null
  const baseValid=/^\d+$/.test(received)&&Number(received)<=2147483647
  const ratioRefund=receivedMinor!==null&&refundMinor!==null&&refundMinor<=receivedMinor&&baseValid&&(receivedMinor>0||Number(received)===0)?(receivedMinor===0?0:Number((BigInt(2)*BigInt(received)*BigInt(refundMinor)+BigInt(receivedMinor))/(BigInt(2)*BigInt(receivedMinor)))):null
  const reviewValid=baseValid&&!!reviewNote.trim()&&acknowledged&&(native?ratioRefund!==null:refund!==''&&/^\d+$/.test(refund)&&Number(refund)<=Number(received))
  useEffect(() => { setDecision(null); setAcknowledged(false); setError('') }, [cancellation.id, cancellation.status])
  const process = useMutation({
    mutationFn: (next: Decision) => {
      const review=next==='approved'&&needsReview?{actual_received_amount:Number(received),refund_amount:native?ratioRefund!:Number(refund),cash_review_note:reviewNote.trim(),confirmed_received:acknowledged,...(native?{actual_received_currency_amount:receivedMinor!,refund_currency_amount:refundMinor!}:{})}:undefined
      const currency=native&&next!=='rejected'?{currency:native.currency,expected_refund_amount:needsReview?refundMinor:native.refund_amount,...(next==='refunded'?{confirmed_refund:acknowledged}:{})}:undefined
      return processOrderCancellation(cancellation.id,next,review||currency?{...review,...currency}:undefined)
    },
    onSuccess: async (_, next) => {
      setDecision(null); setAcknowledged(false); setError('')
      await qc.invalidateQueries({ queryKey: ['admin', 'orders'] })
      await qc.invalidateQueries({ queryKey: ['admin', 'cancellations'] })
      notify.success(next === 'refunded' ? '已記錄退款完成；系統沒有實際轉帳' : next === 'approved' ? '取消已核准，請另行完成實際退款' : '取消申請已駁回')
    },
    onError: (e: any) => {
      const data = e?.response?.data
      const message = data?.msg || data?.detail || Object.values(data||{}).flat().filter(value=>typeof value==='string').join('；') || '更新未成功，請重新載入確認狀態後再操作'
      setError(message); notify.error(message)
      void qc.invalidateQueries({ queryKey: ['admin', 'orders'] })
    },
  })
  const choose = (next: Decision) => { setDecision(next); setAcknowledged(false); setError('');setReceived('');setRefund('');setReviewNote('');setNativeReceived('');setNativeRefund('') }
  return <section className="mt-3 rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-800 dark:border-red-900/60 dark:bg-red-900/20 dark:text-red-200" aria-label="整張訂單取消與退款">
    <p className="font-semibold">取消狀態：{names[cancellation.status] || cancellation.status}</p>
    <p className="mt-1">{needsReview?'退款金額待行政核對原款及補退差額的實際收付紀錄。':`${cancellation.status === 'refunded' ? '已記錄退款' : '預計退款'} ${refundLabel} · ${cancellation.calculation_mode === 'manual' ? '人工核對金額' : cancellation.calculation_mode === 'rule' ? '指定方案' : '依日期計算'}`}</p>
    {native&&<p className="mt-1 text-xs leading-6">{needsReview?'請核對原幣實收與台幣帳務；台幣退款按原實收比例自動計算，帳外差異交行政核對。':manualNative?`台幣退款帳務 NT$ ${(cancellation.refund_amount??0).toLocaleString()}，按原實收比例沖回，不用目前匯率，也不是另退一筆台幣。`:`台幣退款基準 NT$ ${(cancellation.refund_amount??0).toLocaleString()}；沿用原單匯率1 TWD＝${native.rate} ${native.currency}。請核對原幣實退金額，不是另退一筆台幣。`}</p>}
    {cancellation.refund_bank_name&&<div className="mt-2 space-y-1 break-all"><p>退款銀行：{cancellation.refund_bank_name}</p><p>退款帳號：{cancellation.refund_account_number||'未提供，請先確認'}</p><p>退款戶名：{cancellation.refund_account_holder||'未提供，請先確認'}</p></div>}
    {cancellation.refund_overseas_details&&<p className="mt-2 whitespace-pre-wrap break-words">海外退款資料：{cancellation.refund_overseas_details}</p>}
    {cancellation.actual_received_amount!=null&&<p className="mt-1 break-words">{manualNative?`已核對實收 ${formatPaymentValue(native.actual_received_amount??0,native.currency)}；實收款台幣帳務 NT$ ${cancellation.actual_received_amount.toLocaleString()}`:`已核對實收款 NT$ ${cancellation.actual_received_amount.toLocaleString()}`} · {cancellation.cash_review_note}</p>}
    <p className="mt-1 text-xs">這裡只管理取消與退款紀錄，不會自動將款項退回銀行或信用卡。</p>
    {!readOnly && <>
      <div className="mt-2 flex flex-wrap gap-2">{cancellation.status === 'requested' && <><button type="button" disabled={process.isPending} onClick={() => choose('rejected')} className="min-h-11 rounded-lg border border-red-300 px-3 py-2 text-sm disabled:opacity-40 dark:border-red-700">駁回申請</button><button type="button" disabled={process.isPending || approvalBlocked} onClick={() => choose('approved')} className="min-h-11 rounded-lg bg-red-600 px-3 py-2 text-sm font-semibold text-white disabled:opacity-40">核准取消</button></>}{cancellation.status === 'approved' && <button type="button" disabled={process.isPending} onClick={() => choose(needsReview?'approved':'refunded')} className="min-h-11 rounded-lg bg-emerald-700 px-3 py-2 text-sm font-semibold text-white disabled:opacity-40" >{needsReview?'核對實收款':'記錄退款完成'}</button>}</div>
      {decision && <div className="mt-3 rounded-lg border border-red-200 bg-white p-3 dark:border-red-800 dark:bg-gray-900">
        <p>{decision === 'approved' ? (cancellation.status === 'requested' ? `核准取消整張訂單後，將取消 ${activeGroupCount} 組有效課程並釋出排課名額。退款仍須另行處理。` : '請核對整張訂單的實收與退款金額。') : decision === 'rejected' ? '確定駁回這次取消申請？訂單付款及課程狀態不會變更。' : native?.refund_amount===0?'本次原幣退款為0，不需轉帳；請核對無須退款後記錄結案。':`請先在銀行或金流完成 ${refundLabel} 的退款，再記錄完成。`}</p>
        {decision==='approved'&&needsReview&&<div className="mt-3 space-y-3">
          <p>請合併核對原款、已收補款及已退差額；尚未入帳的補款不可算進實收款。</p>
          {native&&<>
            <label className="block">{`實際已收${native.currency==='JPY'?'日幣':native.currency}（扣除已退款）`}<input inputMode="decimal" className="mt-1 min-h-11 w-full rounded border border-gray-300 bg-white px-3 text-gray-900 dark:border-gray-600 dark:bg-gray-800 dark:text-white" disabled={process.isPending} value={nativeReceived} onChange={e=>setNativeReceived(e.target.value)}/></label>
            <label className="block">{`本次${native.currency==='JPY'?'日幣':native.currency}退款金額`}<input inputMode="decimal" className="mt-1 min-h-11 w-full rounded border border-gray-300 bg-white px-3 text-gray-900 dark:border-gray-600 dark:bg-gray-800 dark:text-white" disabled={process.isPending} value={nativeRefund} onChange={e=>setNativeRefund(e.target.value)}/></label>
            <p className="text-xs leading-6">台幣退款＝原實收台幣帳務 × 原幣退款 ÷ 原幣實收，四捨五入至整元；全退沖回完整原實收台幣。帳外差異請先交行政核對。</p>
          </>}
          <label className="block">{native?'實收款台幣帳務金額（人工填寫）':'實際已收款（扣除已退款）'}<input inputMode="numeric" className="mt-1 min-h-11 w-full rounded border border-gray-300 bg-white px-3 text-gray-900 dark:border-gray-600 dark:bg-gray-800 dark:text-white" disabled={process.isPending} value={received} onChange={e=>setReceived(e.target.value)}/></label>
          <label className="block">{native?'本次退款台幣帳務金額（按原實收比例）':'本次取消退款金額'}<input inputMode="numeric" readOnly={!!native} className="mt-1 min-h-11 w-full rounded border border-gray-300 bg-white px-3 text-gray-900 dark:border-gray-600 dark:bg-gray-800 dark:text-white" disabled={process.isPending} value={native?(ratioRefund??''):refund} onChange={e=>setRefund(e.target.value)}/></label>
          <label className="block">核對依據／退款原因<textarea maxLength={1000} value={reviewNote} disabled={process.isPending} onChange={e=>setReviewNote(e.target.value)} className="mt-1 min-h-24 w-full rounded border border-gray-300 bg-white p-3 text-gray-900 dark:border-gray-600 dark:bg-gray-800 dark:text-white"/></label>
          <label className="flex min-h-11 items-start gap-2"><input type="checkbox" checked={acknowledged} disabled={process.isPending} onChange={e=>setAcknowledged(e.target.checked)}/><span>我已查核銀行／金流實收紀錄，退款不超過實收款</span></label>
        </div>}
        {decision === 'refunded' && <label className="mt-2 flex min-h-11 items-start gap-2 py-2"><input type="checkbox" className="mt-1" checked={acknowledged} disabled={process.isPending} onChange={e => setAcknowledged(e.target.checked)} /><span>{native?.refund_amount===0?'我已確認本次無需退款，可以結案':'我已核對金額並在系統外完成實際退款'}</span></label>}
        <div className="mt-3 flex flex-wrap gap-2"><button type="button" disabled={process.isPending || (decision === 'refunded' && !acknowledged) || (decision === 'approved' && cancellation.status === 'requested' && approvalBlocked) || (decision==='approved'&&needsReview&&!reviewValid)} onClick={() => process.mutate(decision)} className="min-h-11 rounded-lg bg-red-600 px-3 py-2 font-semibold text-white disabled:opacity-40">{process.isPending ? '處理中…' : `確定${decisions[decision]}`}</button><button type="button" disabled={process.isPending} onClick={() => { setDecision(null); setAcknowledged(false); setError('') }} className="min-h-11 rounded-lg border border-gray-300 px-3 py-2 dark:border-gray-600">返回，不變更退款狀態</button></div>
      </div>}
      {error && <p role="alert" className="mt-3 break-words font-medium">{error}</p>}
    </>}
  </section>
}

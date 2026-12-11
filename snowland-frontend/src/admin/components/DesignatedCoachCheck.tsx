import type { OrderReservation } from '../api/orders'

type Check = NonNullable<OrderReservation['designated_coach_check']>

// Computed by the order detail request when staff open the order; never polled.
export default function DesignatedCoachCheck({ check }: { check: Check }) {
  if (check.status === 'error') {
    return <p role="status" className="mt-2 font-medium">指定教練的排課原因載入失敗，請重新開啟訂單再試。</p>
  }
  const reasons = check.reason_details ?? []
  if (!reasons.length) {
    return <p role="status" className="mt-2 font-medium">客人指定的 {check.coach_name} 目前已符合排課條件，可用「修改排課」指派。</p>
  }
  return (
    <div role="status" className="mt-2">
      <p className="font-medium">客人指定的 {check.coach_name} 排不上，原因：</p>
      <ul className="mt-1 list-disc space-y-1 pl-5">
        {reasons.map((reason) => <li key={reason.code} className="break-words">{reason.message}</li>)}
      </ul>
    </div>
  )
}

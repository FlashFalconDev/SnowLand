/** Direct entry from an order page that cannot reconcile to the existing refund request form. */
export function refundRequestHref(clientCode: string, order: { id: number; is_test?: boolean }, amendmentId: number) {
  return `/${clientCode}/console/orders/payments?order_id=${order.id}&refund_amendment=${amendmentId}${order.is_test ? '&include_test=1' : ''}`
}

/** Only the order named in the link receives the request. */
export function readRefundRequest(params: URLSearchParams, orderId: number): number | null {
  const amendmentId = Number(params.get('refund_amendment'))
  if (Number(params.get('order_id')) !== orderId) return null
  return Number.isSafeInteger(amendmentId) && amendmentId > 0 ? amendmentId : null
}

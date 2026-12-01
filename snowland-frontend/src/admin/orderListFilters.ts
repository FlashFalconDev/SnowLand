export function readOrderListFilters(params: URLSearchParams) {
  return {
    date_basis: params.get('date_basis') ?? 'created',
    start: params.get('start') ?? '',
    end: params.get('end') ?? '',
    unassigned_coach: params.get('unassigned_coach') ?? '',
  }
}

export type OrderListFilters = ReturnType<typeof readOrderListFilters>

export function updateOrderListFilters(params: URLSearchParams, updates: Partial<OrderListFilters>) {
  const next = new URLSearchParams(params)
  for (const [key, value] of Object.entries(updates)) {
    if (value) next.set(key, value)
    else next.delete(key)
  }
  return next
}

export function unassignedOrdersUrl(ordersUrl: string, start: string, end: string) {
  const params = updateOrderListFilters(new URLSearchParams(), {
    date_basis: 'lesson', start, end, unassigned_coach: '1',
  })
  return `${ordersUrl}?${params}`
}

export function orderListStudentName(order: { display_name?: string; user_name?: string }) {
  return order.display_name || order.user_name || ''
}

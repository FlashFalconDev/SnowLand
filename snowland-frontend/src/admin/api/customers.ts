/**
 * 客戶名單 API
 */
import adminApi from './axios'

export interface Customer {
  id: number
  name: string
  email: string
  phone: string
  total_reservations: number
  total_spent: number
  last_visit: string
  age_range: string
  snowboard_skills: string[]
  ski_skills: string[]
  notes?: string
  is_active?: boolean
  is_manager?: boolean
  is_coach?: boolean
  loyalty?: { alumni_verified: boolean; points: number; previous_points: number } | null
}

export interface MemberMergePreview {
  accounts: { id: number; name: string; email: string }[]
  orders: { pk: number; order_number: string; is_deleted: boolean; is_test: boolean }[]
  counts: Record<string, number>
  conflicts: string[]
  retired_referral_code: boolean
  preview_token: string | null
}

export async function previewMemberMerge(source_id: number, target_id: number): Promise<MemberMergePreview> {
  const result = await adminApi.post('/customers/merge/preview/', { source_id, target_id }) as unknown as { data: MemberMergePreview }
  return result.data
}

export async function confirmMemberMerge(source_id: number, target_id: number, preview_token: string): Promise<void> {
  await adminApi.post('/customers/merge/confirm/', { source_id, target_id, preview_token })
}

export interface LoyaltyReview {
  points: number
  previous_points: number
  alumni_verified: boolean
  level: string
  reward_balance?: number
  updated_at: string
  history: { id: number; before: { points: number }; after: { points: number }; reason: string; reviewed_by: string; created_at: string }[]
}

export interface LoyaltyPolicy {
  revision: number
  enabled: boolean
  earn_on: 'paid' | 'completed'
  points_per_twd: string
  rewards_per_twd: string
  twd_per_reward: string
  referrer_rewards: number
  new_member_rewards: number
  refund_rule: 'proportional' | 'keep'
  levels: { label: string; minimum_points: number }[]
}

export async function fetchLoyaltyPolicy(): Promise<LoyaltyPolicy> {
  const result = await adminApi.get('/customers/loyalty-policy/') as unknown as { data: LoyaltyPolicy }
  return result.data
}

export async function saveLoyaltyPolicy(policy: LoyaltyPolicy): Promise<LoyaltyPolicy> {
  const result = await adminApi.put('/customers/loyalty-policy/', policy) as unknown as { data: LoyaltyPolicy }
  return result.data
}

export async function fetchCustomerLoyalty(id: number): Promise<LoyaltyReview> {
  const result = await adminApi.get(`/customers/${id}/loyalty/`) as unknown as { data: LoyaltyReview }
  return result.data
}

export async function saveCustomerLoyalty(id: number, values: { alumni_verified: boolean; previous_points: number; reason: string; expected_updated_at: string }): Promise<LoyaltyReview> {
  const result = await adminApi.post(`/customers/${id}/loyalty/`, values) as unknown as { data: LoyaltyReview }
  return result.data
}

interface ListResp { code: number; msg: string; data: { list: Customer[]; total: number } }

export async function fetchCustomers(loyalty = false): Promise<Customer[]> {
  const res = (await adminApi.get('/customers/', { params: loyalty ? { workflow: 'loyalty' } : undefined })) as unknown as ListResp
  return res.data?.list || []
}

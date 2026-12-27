import client from './client'

export interface InventoryItem {
  product_id: number
  location_id: number
  sku_code: string
  product_name: string
  category: string
  unit: string
  store_code: string
  store_name: string
  on_hand: number
  on_order: number
  net_inventory: number
  reorder_point: number | null
  alert_type: 'SHORTAGE' | 'EXCESS' | 'SAFE' | string
  risk_level: string
  updated_at: string | null
}

export interface InventoryOverviewResponse {
  items: InventoryItem[]
  summary: {
    total_skus: number
    total_on_hand: number
    total_on_order: number
    shortage_count: number
    excess_count: number
  }
  locations: Array<{ code: string; name: string }>
  categories: string[]
}

export const getInventoryOverview = async (params?: {
  location?: string
  category?: string
  q?: string
}) => {
  const query: Record<string, any> = {}
  if (params?.location && params.location !== 'ALL') query.location = params.location
  if (params?.category && params.category !== 'ALL') query.category = params.category
  if (params?.q?.trim()) query.q = params.q.trim()
  const res = await client.get<InventoryOverviewResponse>('/dashboard/inventory', { params: query })
  return res.data
}

export const adjustInventoryOnHand = (
  product_id: number,
  location_id: number,
  body: { on_hand: number; reason: string }
) => client.patch(`/dashboard/inventory/${product_id}/${location_id}`, body)

export interface InventoryAdjustmentLog {
  id: number
  created_at: string
  actor_email: string
  actor_name: string
  sku_code: string
  store_code: string
  old_on_hand: number | null
  new_on_hand: number | null
  reason: string
}

export const getInventoryHistory = async (limit = 50) => {
  const res = await client.get<{ items: InventoryAdjustmentLog[]; total: number }>(
    '/dashboard/inventory/history',
    { params: { limit } }
  )
  return res.data
}

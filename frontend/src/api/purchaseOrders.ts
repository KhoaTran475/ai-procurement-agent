import client from './client'
import type { PurchaseOrder } from '../types'

export interface PurchaseOrderListResponse {
  items: PurchaseOrder[]
  counts: Record<string, number>
  total: number
  business_date: string
}

export const getPurchaseOrders = async (params?: {
  status?: string
  supplier_id?: number
  source?: string
  q?: string
  limit?: number
}) => {
  const query: Record<string, any> = { limit: params?.limit ?? 100 }
  if (params?.status && params.status !== 'ALL') query.status = params.status
  if (params?.supplier_id) query.supplier_id = params.supplier_id
  if (params?.source && params.source !== 'ALL') query.source = params.source
  if (params?.q?.trim()) query.q = params.q.trim()
  const res = await client.get<PurchaseOrderListResponse>('/purchase-orders', { params: query })
  return res.data
}

export const getPurchaseOrder = async (id: number) => {
  const res = await client.get<PurchaseOrder>(`/purchase-orders/${id}`)
  return res.data
}

export const sendPurchaseOrder = (id: number, notes?: string) =>
  client.post(`/purchase-orders/${id}/send`, { notes: notes || null })

export const receivePurchaseOrder = (
  id: number,
  body: {
    received_date?: string
    notes?: string
    lines: Array<{ po_line_id: number; good_qty: number; damaged_qty: number; notes?: string }>
  }
) => client.post(`/purchase-orders/${id}/receive`, body)

export const closePurchaseOrder = (id: number, notes?: string) =>
  client.post(`/purchase-orders/${id}/close`, { notes: notes || null })

export const cancelPurchaseOrder = (id: number, reason: string) =>
  client.post(`/purchase-orders/${id}/cancel`, { reason })

export const consolidatePurchaseOrders = (po_ids: number[], notes?: string) =>
  client.post('/purchase-orders/consolidate', { po_ids, notes: notes || null })

export const downloadPurchaseOrderCsv = async (id: number, poNumber: string) => {
  const res = await client.get(`/purchase-orders/${id}/export`, {
    params: { format: 'csv' },
    responseType: 'blob',
  })
  const url = window.URL.createObjectURL(new Blob([res.data], { type: 'text/csv;charset=utf-8;' }))
  const a = document.createElement('a')
  a.href = url
  a.download = `${poNumber}.csv`
  document.body.appendChild(a)
  a.click()
  a.remove()
  window.URL.revokeObjectURL(url)
}

export const openPurchaseOrderPrintView = async (id: number) => {
  const res = await client.get<string>(`/purchase-orders/${id}/export`, {
    params: { format: 'html' },
    responseType: 'text',
  })
  const win = window.open('', '_blank')
  if (win) {
    win.document.open()
    win.document.write(res.data)
    win.document.close()
  }
}

import React, { useMemo, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import toast from 'react-hot-toast'
import { Download, Layers, Printer, Search } from 'lucide-react'
import {
  consolidatePurchaseOrders,
  downloadPurchaseOrderCsv,
  getPurchaseOrders,
  openPurchaseOrderPrintView,
} from '../api/purchaseOrders'
import Badge from '../components/Badge'
import Money from '../components/Money.tsx'
import PageHeader from '../components/PageHeader'
import Spinner from '../components/Spinner'
import { fmtBizDate } from '../components/format'
import { useAuthStore } from '../store/authStore'
import type { PurchaseOrder } from '../types'

const STATUS_TABS = [
  { key: 'ALL', label: 'Tất cả' },
  { key: 'CREATED', label: 'Mới tạo' },
  { key: 'SENT', label: 'Đã gửi NCC' },
  { key: 'PARTIAL', label: 'Nhận một phần' },
  { key: 'RECEIVED', label: 'Đã nhập kho' },
  { key: 'CLOSED', label: 'Đã đóng' },
  { key: 'CANCELLED', label: 'Đã hủy' },
] as const

export const PurchaseOrders: React.FC = () => {
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const { user } = useAuthStore()
  const [statusTab, setStatusTab] = useState<string>('ALL')
  const [sourceFilter, setSourceFilter] = useState<string>('APP')
  const [search, setSearch] = useState<string>('')
  const [selectedIds, setSelectedIds] = useState<number[]>([])

  const canOperate = user?.role === 'PURCHASER' || user?.role === 'MANAGER' || user?.role === 'ADMIN'

  const { data, isLoading, isError } = useQuery({
    queryKey: ['purchase-orders', statusTab, sourceFilter, search],
    queryFn: () =>
      getPurchaseOrders({
        status: statusTab,
        source: sourceFilter,
        q: search,
        limit: 100,
      }),
  })

  const items: PurchaseOrder[] = data?.items ?? []
  const counts = data?.counts ?? {}

  const selectedPos = useMemo(
    () => items.filter((p) => selectedIds.includes(p.id) && p.status === 'CREATED'),
    [items, selectedIds]
  )
  const canConsolidate =
    canOperate &&
    selectedPos.length >= 2 &&
    new Set(selectedPos.map((p) => p.supplier_id)).size === 1

  const consolidateMutation = useMutation({
    mutationFn: () => consolidatePurchaseOrders(selectedPos.map((p) => p.id)),
    onSuccess: (res) => {
      const d = res.data
      toast.success(
        `Đã gộp thành ${d.po_number} (${d.line_count} SKU)` +
          (d.savings_amount > 0 ? ` · Tiết kiệm ${d.savings_amount.toFixed(2)} ${d.currency}` : '')
      )
      setSelectedIds([])
      queryClient.invalidateQueries({ queryKey: ['purchase-orders'] })
      if (d?.id) navigate(`/purchase-orders/${d.id}`)
    },
    onError: (err: any) => {
      toast.error(err?.response?.data?.detail || 'Không thể gộp các đơn mua hàng đã chọn.')
    },
  })

  const toggleSelect = (id: number) => {
    setSelectedIds((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]))
  }

  return (
    <div className="space-y-6">
      <PageHeader
        eyebrow="Procure-to-Pay · Đơn mua hàng & Nhập kho"
        title="Đơn mua hàng (Purchase Orders)"
        description="Theo dõi vòng đời PO từ Mới tạo → Gửi NCC → Nhận một phần / Đã nhập kho (GRN) → Đóng đơn, và gộp các PO cùng NCC."
        actions={
          canOperate && selectedPos.length > 0 ? (
            <button
              type="button"
              disabled={!canConsolidate || consolidateMutation.isPending}
              onClick={() => consolidateMutation.mutate()}
              title={
                canConsolidate
                  ? 'Gộp các PO CREATED cùng nhà cung cấp để tối ưu MOQ và chiết khấu'
                  : 'Chọn ít nhất 2 PO ở trạng thái Mới tạo (CREATED) thuộc cùng 1 nhà cung cấp'
              }
              className="btn-primary inline-flex items-center gap-1.5 text-xs disabled:opacity-50"
            >
              <Layers className="w-3.5 h-3.5" />
              {consolidateMutation.isPending
                ? 'Đang gộp...'
                : `Gộp ${selectedPos.length} PO cùng NCC`}
            </button>
          ) : undefined
        }
      />

      {/* Bộ lọc trạng thái & nguồn */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-1.5">
          {STATUS_TABS.map((t) => {
            const cnt = t.key === 'ALL' ? data?.total ?? 0 : counts[t.key] ?? 0
            const active = statusTab === t.key
            return (
              <button
                key={t.key}
                type="button"
                onClick={() => {
                  setStatusTab(t.key)
                  setSelectedIds([])
                }}
                className={`px-3 py-1.5 text-xs font-mono rounded-sm border transition-colors ${
                  active
                    ? 'bg-ink text-card border-ink font-semibold'
                    : 'bg-card text-ink-2 border-rule hover:bg-sunk'
                }`}
              >
                {t.label} <span className="opacity-70">({cnt})</span>
              </button>
            )
          })}
        </div>

        <div className="flex items-center gap-2">
          <select
            value={sourceFilter}
            onChange={(e) => setSourceFilter(e.target.value)}
            className="input-field text-xs py-1.5 w-auto"
          >
            <option value="APP">Đơn tạo từ hệ thống (APP)</option>
            <option value="ALL">Tất cả (gồm lịch sử mô phỏng)</option>
          </select>
          <div className="relative">
            <Search className="w-3.5 h-3.5 text-ink-3 absolute left-2.5 top-1/2 -translate-y-1/2" />
            <input
              type="text"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Tìm mã PO, PR, NCC..."
              className="input-field text-xs py-1.5 pl-8 w-52"
            />
          </div>
        </div>
      </div>

      {isLoading ? (
        <div className="py-12 flex justify-center">
          <Spinner />
        </div>
      ) : isError ? (
        <div className="card p-6 text-sm text-high">
          Không thể tải danh sách đơn mua hàng. Vui lòng thử lại.
        </div>
      ) : items.length === 0 ? (
        <div className="card p-10 text-center space-y-2">
          <div className="font-display text-base font-semibold text-ink">
            Chưa có đơn mua hàng nào trong mục này
          </div>
          <p className="text-xs text-ink-3 max-w-md mx-auto">
            Khi Quản lý phê duyệt (APPROVE) một phiếu đề xuất mua hàng (PR), hệ thống sẽ tự động sinh đơn mua hàng (PO) tại đây và cộng số lượng vào tồn đang về (on_order).
          </p>
        </div>
      ) : (
        <div className="card overflow-x-auto">
          <table className="w-full text-left border-collapse text-xs">
            <thead>
              <tr className="border-b border-rule bg-sunk/60 font-mono text-[11px] text-ink-3 uppercase">
                {canOperate && <th className="py-2.5 px-3 w-8" />}
                <th className="py-2.5 px-3">Mã PO</th>
                <th className="py-2.5 px-3">Phiếu PR</th>
                <th className="py-2.5 px-3">Nhà cung cấp</th>
                <th className="py-2.5 px-3">Trạng thái</th>
                <th className="py-2.5 px-3 text-right">Số dòng / Tiến độ nhận</th>
                <th className="py-2.5 px-3 text-right">Tổng giá trị</th>
                <th className="py-2.5 px-3">Ngày đặt / Dự kiến</th>
                <th className="py-2.5 px-3 text-right">Xuất file</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-rule">
              {items.map((po) => {
                const ordered = po.total_ordered_qty ?? 0
                const good = po.total_received_good_qty ?? 0
                const dmg = po.total_received_damaged_qty ?? 0
                const isSelectable = po.status === 'CREATED'
                return (
                  <tr
                    key={po.id}
                    onClick={() => navigate(`/purchase-orders/${po.id}`)}
                    className="hover:bg-sunk/50 cursor-pointer transition-colors"
                  >
                    {canOperate && (
                      <td className="py-2.5 px-3" onClick={(e) => e.stopPropagation()}>
                        <input
                          type="checkbox"
                          disabled={!isSelectable}
                          checked={selectedIds.includes(po.id)}
                          onChange={() => toggleSelect(po.id)}
                          title={isSelectable ? 'Chọn để gộp PO cùng NCC' : 'Chỉ gộp được PO trạng thái CREATED'}
                        />
                      </td>
                    )}
                    <td className="py-2.5 px-3 font-mono font-semibold text-ink whitespace-nowrap">
                      {po.po_number}
                      {po.is_overdue && (
                        <span className="ml-1.5 text-[10px] px-1.5 py-0.5 bg-high-soft text-high rounded-sm">
                          Trễ hạn
                        </span>
                      )}
                    </td>
                    <td className="py-2.5 px-3 font-mono text-ink-2 whitespace-nowrap">
                      {po.request_id && po.request_code ? (
                        <Link
                          to={`/requests/${po.request_id}`}
                          onClick={(e) => e.stopPropagation()}
                          className="text-brand hover:underline"
                        >
                          {po.request_code}
                        </Link>
                      ) : (
                        <span className="text-ink-3">Đơn gộp</span>
                      )}
                    </td>
                    <td className="py-2.5 px-3">
                      <div className="font-medium text-ink">{po.supplier_name}</div>
                      <div className="font-mono text-[11px] text-ink-3">{po.supplier_code}</div>
                    </td>
                    <td className="py-2.5 px-3">
                      <Badge variant={po.status.toLowerCase()}>{po.status}</Badge>
                    </td>
                    <td className="py-2.5 px-3 text-right font-mono tabular-nums whitespace-nowrap">
                      <div>{po.line_count ?? 0} SKU · {ordered} đv</div>
                      <div className="text-[11px] text-ink-3">
                        Tốt: {good}
                        {dmg > 0 ? <span className="text-high"> · Lỗi: {dmg}</span> : null}
                      </div>
                    </td>
                    <td className="py-2.5 px-3 text-right font-mono font-semibold tabular-nums whitespace-nowrap">
                      <Money value={po.total_value} currency={po.currency} size="sm" />
                    </td>
                    <td className="py-2.5 px-3 font-mono text-[11px] text-ink-2 whitespace-nowrap">
                      <div>Đặt: {fmtBizDate(po.order_date)}</div>
                      <div className={po.is_overdue ? 'text-high font-semibold' : 'text-ink-3'}>
                        Dự kiến: {po.expected_date ? fmtBizDate(po.expected_date) : '—'}
                      </div>
                    </td>
                    <td className="py-2.5 px-3 text-right whitespace-nowrap" onClick={(e) => e.stopPropagation()}>
                      <button
                        type="button"
                        onClick={() => downloadPurchaseOrderCsv(po.id, po.po_number)}
                        title="Tải file CSV gửi NCC"
                        className="p-1.5 text-ink-2 hover:text-brand inline-flex items-center"
                      >
                        <Download className="w-3.5 h-3.5" />
                      </button>
                      <button
                        type="button"
                        onClick={() => openPurchaseOrderPrintView(po.id)}
                        title="Mở bản in / PDF gửi NCC"
                        className="p-1.5 text-ink-2 hover:text-brand inline-flex items-center"
                      >
                        <Printer className="w-3.5 h-3.5" />
                      </button>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}

export default PurchaseOrders

import React, { useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import toast from 'react-hot-toast'
import { ArrowLeft, CheckCircle2, Download, PackageCheck, Printer, Send, XCircle } from 'lucide-react'
import {
  cancelPurchaseOrder,
  closePurchaseOrder,
  downloadPurchaseOrderCsv,
  getPurchaseOrder,
  openPurchaseOrderPrintView,
  receivePurchaseOrder,
  sendPurchaseOrder,
} from '../api/purchaseOrders'
import { getBusinessDate } from '../api/system'
import Badge from '../components/Badge'
import Modal from '../components/Modal'
import Money from '../components/Money.tsx'
import Spinner from '../components/Spinner'
import { fmtAuditTime, fmtBizDate } from '../components/format'
import { useAuthStore } from '../store/authStore'
import type { PurchaseOrderLine } from '../types'

const LIFECYCLE_STEPS = ['CREATED', 'SENT', 'PARTIAL', 'RECEIVED', 'CLOSED'] as const

export const PurchaseOrderDetail: React.FC = () => {
  const { id } = useParams<{ id: string }>()
  const poId = Number(id)
  const queryClient = useQueryClient()
  const { user } = useAuthStore()

  const [grnModalOpen, setGrnModalOpen] = useState(false)
  const [recvDate, setRecvDate] = useState('')
  const [grnNotes, setGrnNotes] = useState('')
  const [lineInputs, setLineInputs] = useState<Record<number, { good_qty: number; damaged_qty: number }>>({})
  const [cancelModalOpen, setCancelModalOpen] = useState(false)
  const [cancelReason, setCancelReason] = useState('')
  const [closeNotes, setCloseNotes] = useState('')
  const [closeModalOpen, setCloseModalOpen] = useState(false)

  const canOperate = user?.role === 'PURCHASER' || user?.role === 'MANAGER' || user?.role === 'ADMIN'
  const canCancel = user?.role === 'MANAGER' || user?.role === 'ADMIN'

  const { data: bizDateCtx } = useQuery({
    queryKey: ['business-date'],
    queryFn: getBusinessDate,
  })

  const { data: po, isLoading, isError } = useQuery({
    queryKey: ['purchase-order', poId],
    queryFn: () => getPurchaseOrder(poId),
    enabled: Number.isFinite(poId) && poId > 0,
  })

  const refreshAll = () => {
    queryClient.invalidateQueries({ queryKey: ['purchase-order', poId] })
    queryClient.invalidateQueries({ queryKey: ['purchase-orders'] })
    queryClient.invalidateQueries({ queryKey: ['suppliers'] })
    queryClient.invalidateQueries({ queryKey: ['inventory-overview'] })
    queryClient.invalidateQueries({ queryKey: ['dashboard-series'] })
    queryClient.invalidateQueries({ queryKey: ['store-summary'] })
  }

  const sendMutation = useMutation({
    mutationFn: () => sendPurchaseOrder(poId),
    onSuccess: () => {
      toast.success('Đã đánh dấu gửi PO cho nhà cung cấp (SENT).')
      refreshAll()
    },
    onError: (err: any) => toast.error(err?.response?.data?.detail || 'Không thể gửi PO.'),
  })

  const receiveMutation = useMutation({
    mutationFn: () => {
      const payloadLines = Object.entries(lineInputs)
        .map(([lid, vals]) => ({
          po_line_id: Number(lid),
          good_qty: Math.max(0, Number(vals.good_qty) || 0),
          damaged_qty: Math.max(0, Number(vals.damaged_qty) || 0),
        }))
        .filter((l) => l.good_qty + l.damaged_qty > 0)
      return receivePurchaseOrder(poId, {
        received_date: recvDate || undefined,
        notes: grnNotes || undefined,
        lines: payloadLines,
      })
    },
    onSuccess: (res) => {
      const d = res.data
      const ev = d?.supplier_evaluation
      const evalMsg = ev
        ? ` · Đánh giá NCC mới: Đúng hạn ${(ev.on_time_rate * 100).toFixed(1)}%, Lỗi ${(ev.defect_rate * 100).toFixed(1)}%, Điểm ${ev.total_score}/100`
        : ''
      toast.success(`Đã xác nhận nhập kho ${d.grn_number} (${d.status})${evalMsg}`, { duration: 5000 })
      setGrnModalOpen(false)
      setGrnNotes('')
      refreshAll()
    },
    onError: (err: any) => toast.error(err?.response?.data?.detail || 'Không thể xác nhận nhập kho.'),
  })

  const closeMutation = useMutation({
    mutationFn: () => closePurchaseOrder(poId, closeNotes),
    onSuccess: () => {
      toast.success('Đã đóng đơn mua hàng (CLOSED).')
      setCloseModalOpen(false)
      setCloseNotes('')
      refreshAll()
    },
    onError: (err: any) => toast.error(err?.response?.data?.detail || 'Không thể đóng đơn.'),
  })

  const cancelMutation = useMutation({
    mutationFn: () => cancelPurchaseOrder(poId, cancelReason),
    onSuccess: () => {
      toast.success('Đã hủy đơn mua hàng và hoàn trả tồn đang về (on_order).')
      setCancelModalOpen(false)
      setCancelReason('')
      refreshAll()
    },
    onError: (err: any) => toast.error(err?.response?.data?.detail || 'Không thể hủy đơn.'),
  })

  const openGrnModal = (lines: PurchaseOrderLine[]) => {
    const initial: Record<number, { good_qty: number; damaged_qty: number }> = {}
    lines.forEach((l) => {
      initial[l.id] = { good_qty: Math.max(0, l.remaining_qty), damaged_qty: 0 }
    })
    setLineInputs(initial)
    setRecvDate(bizDateCtx?.business_date || new Date().toISOString().slice(0, 10))
    setGrnModalOpen(true)
  }

  if (isLoading) {
    return (
      <div className="py-12 flex justify-center">
        <Spinner />
      </div>
    )
  }

  if (isError || !po) {
    return (
      <div className="card p-6 space-y-3">
        <div className="text-sm text-high">Không tìm thấy đơn mua hàng.</div>
        <Link to="/purchase-orders" className="text-xs text-brand hover:underline">
          ← Quay lại danh sách đơn mua hàng
        </Link>
      </div>
    )
  }

  const lines = po.lines ?? []
  const receipts = po.receipts ?? []
  const currentStepIdx = LIFECYCLE_STEPS.indexOf(po.status as any)

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="space-y-1">
          <Link
            to="/purchase-orders"
            className="inline-flex items-center gap-1 text-xs font-mono text-ink-3 hover:text-brand"
          >
            <ArrowLeft className="w-3.5 h-3.5" /> Danh sách Đơn mua hàng
          </Link>
          <div className="flex items-center gap-2.5">
            <h1 className="font-display text-2xl font-bold text-ink">{po.po_number}</h1>
            <Badge variant={po.status.toLowerCase()}>{po.status}</Badge>
          </div>
          <div className="text-xs text-ink-2 font-mono flex flex-wrap gap-x-4 gap-y-1">
            <span>
              NCC: <strong className="text-ink">{po.supplier_name}</strong> ({po.supplier_code})
            </span>
            {po.request_id && po.request_code && (
              <span>
                PR gốc:{' '}
                <Link to={`/requests/${po.request_id}`} className="text-brand hover:underline">
                  {po.request_code}
                </Link>
              </span>
            )}
            <span>Ngày đặt: {fmtBizDate(po.order_date)}</span>
            <span>Dự kiến: {po.expected_date ? fmtBizDate(po.expected_date) : '—'}</span>
            {po.received_date && <span>Ngày nhận đủ: {fmtBizDate(po.received_date)}</span>}
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => downloadPurchaseOrderCsv(po.id, po.po_number)}
            className="btn-secondary inline-flex items-center gap-1.5 text-xs"
          >
            <Download className="w-3.5 h-3.5" /> Xuất CSV
          </button>
          <button
            type="button"
            onClick={() => openPurchaseOrderPrintView(po.id)}
            className="btn-secondary inline-flex items-center gap-1.5 text-xs"
          >
            <Printer className="w-3.5 h-3.5" /> In phiếu PO
          </button>

          {canOperate && po.status === 'CREATED' && (
            <button
              type="button"
              disabled={sendMutation.isPending}
              onClick={() => sendMutation.mutate()}
              className="btn-primary inline-flex items-center gap-1.5 text-xs"
            >
              <Send className="w-3.5 h-3.5" /> Gửi NCC
            </button>
          )}
          {canOperate && ['CREATED', 'SENT', 'PARTIAL'].includes(po.status) && lines.length > 0 && (
            <button
              type="button"
              onClick={() => openGrnModal(lines)}
              className="btn-primary inline-flex items-center gap-1.5 text-xs"
            >
              <PackageCheck className="w-3.5 h-3.5" /> Xác nhận nhập kho (GRN)
            </button>
          )}
          {canOperate && ['RECEIVED', 'PARTIAL'].includes(po.status) && (
            <button
              type="button"
              onClick={() => setCloseModalOpen(true)}
              className="btn-secondary inline-flex items-center gap-1.5 text-xs"
            >
              <CheckCircle2 className="w-3.5 h-3.5" /> Đóng PO
            </button>
          )}
          {canCancel && ['CREATED', 'SENT'].includes(po.status) && (
            <button
              type="button"
              onClick={() => setCancelModalOpen(true)}
              className="px-3 py-1.5 text-xs font-semibold border border-high/40 text-high rounded-sm hover:bg-high-soft inline-flex items-center gap-1.5"
            >
              <XCircle className="w-3.5 h-3.5" /> Hủy PO
            </button>
          )}
        </div>
      </div>

      {/* Thanh tiến trình vòng đời PO */}
      {po.status !== 'CANCELLED' && (
        <div className="card p-4 flex items-center justify-between gap-2 overflow-x-auto">
          {LIFECYCLE_STEPS.map((step, idx) => {
            const done = currentStepIdx >= idx
            return (
              <div key={step} className="flex items-center gap-2 text-xs font-mono">
                <span
                  className={`w-6 h-6 rounded-full flex items-center justify-center text-[11px] font-bold ${
                    done ? 'bg-ink text-card' : 'bg-sunk text-ink-3 border border-rule'
                  }`}
                >
                  {idx + 1}
                </span>
                <span className={done ? 'text-ink font-semibold' : 'text-ink-3'}>{step}</span>
                {idx < LIFECYCLE_STEPS.length - 1 && <span className="text-ink-3 mx-1">→</span>}
              </div>
            )
          })}
        </div>
      )}

      {/* Bảng dòng hàng hóa PO */}
      <div className="card overflow-x-auto">
        <div className="px-4 py-3 border-b border-rule flex items-center justify-between">
          <h2 className="font-display text-sm font-semibold text-ink">
            Chi tiết dòng hàng ({lines.length} SKU)
          </h2>
          <div className="font-mono text-sm font-bold text-ink">
            Tổng đơn: <Money value={po.total_value} currency={po.currency} />
          </div>
        </div>
        <table className="w-full text-left border-collapse text-xs">
          <thead>
            <tr className="border-b border-rule bg-sunk/60 font-mono text-[11px] text-ink-3 uppercase">
              <th className="py-2.5 px-3">SKU</th>
              <th className="py-2.5 px-3">Kho nhận</th>
              <th className="py-2.5 px-3 text-right">SL đặt</th>
              <th className="py-2.5 px-3 text-right">Đã nhận (Tốt)</th>
              <th className="py-2.5 px-3 text-right">Hàng lỗi</th>
              <th className="py-2.5 px-3 text-right">Còn lại</th>
              <th className="py-2.5 px-3 text-right">Đơn giá</th>
              <th className="py-2.5 px-3 text-right">Thành tiền</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-rule">
            {lines.map((l) => (
              <tr key={l.id}>
                <td className="py-2.5 px-3">
                  <div className="font-mono font-semibold text-ink">{l.sku_code}</div>
                  <div className="text-[11px] text-ink-3">{l.product_name}</div>
                </td>
                <td className="py-2.5 px-3 font-mono">{l.store_code}</td>
                <td className="py-2.5 px-3 text-right font-mono tabular-nums">{l.ordered_qty}</td>
                <td className="py-2.5 px-3 text-right font-mono tabular-nums text-low font-semibold">
                  {l.received_good_qty}
                </td>
                <td className="py-2.5 px-3 text-right font-mono tabular-nums text-high">
                  {l.received_damaged_qty}
                </td>
                <td className="py-2.5 px-3 text-right font-mono tabular-nums font-semibold">
                  {l.remaining_qty}
                </td>
                <td className="py-2.5 px-3 text-right font-mono tabular-nums">
                  <Money value={l.unit_price} currency={po.currency} size="sm" />
                </td>
                <td className="py-2.5 px-3 text-right font-mono tabular-nums font-semibold">
                  <Money value={l.line_total} currency={po.currency} size="sm" />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {/* Lịch sử phiếu nhập kho (GRN) */}
      <div className="card p-4 space-y-3">
        <h2 className="font-display text-sm font-semibold text-ink">
          Lịch sử phiếu nhập kho (GRN · {receipts.length})
        </h2>
        {receipts.length === 0 ? (
          <p className="text-xs text-ink-3">Chưa có đợt nhập kho nào cho đơn mua hàng này.</p>
        ) : (
          <div className="space-y-3">
            {receipts.map((grn) => (
              <div key={grn.id} className="border border-rule rounded-sm p-3 bg-sunk/30 space-y-2">
                <div className="flex flex-wrap items-center justify-between gap-2 text-xs font-mono">
                  <span className="font-semibold text-ink">{grn.grn_number}</span>
                  <span className="text-ink-2">
                    Ngày nhận: <strong>{fmtBizDate(grn.received_date)}</strong> · Người nhận:{' '}
                    {grn.received_by_name || grn.received_by_email || 'Hệ thống'} ·{' '}
                    {fmtAuditTime(grn.created_at)}
                  </span>
                </div>
                {grn.notes && <div className="text-xs text-ink-2">Ghi chú: {grn.notes}</div>}
                <div className="flex flex-wrap gap-2">
                  {grn.lines.map((gl) => (
                    <span
                      key={gl.id}
                      className="text-[11px] font-mono px-2 py-1 bg-card border border-rule rounded-sm"
                    >
                      {gl.sku_code}@{gl.store_code}: <strong className="text-low">+{gl.good_qty} tốt</strong>
                      {gl.damaged_qty > 0 && (
                        <span className="text-high"> / {gl.damaged_qty} lỗi</span>
                      )}
                    </span>
                  ))}
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* Modal Nhập kho GRN */}
      <Modal
        isOpen={grnModalOpen}
        onClose={() => setGrnModalOpen(false)}
        title={`Xác nhận nhập kho (GRN) · ${po.po_number}`}
      >
        <div className="space-y-4">
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div>
              <label className="block text-xs font-mono text-ink-2 mb-1">Ngày nhận thực tế</label>
              <input
                type="date"
                value={recvDate}
                onChange={(e) => setRecvDate(e.target.value)}
                className="input-field text-xs"
              />
            </div>
            <div>
              <label className="block text-xs font-mono text-ink-2 mb-1">Ghi chú nhập kho</label>
              <input
                type="text"
                value={grnNotes}
                onChange={(e) => setGrnNotes(e.target.value)}
                placeholder="VD: Đủ chứng từ, kiểm đếm tại kho"
                className="input-field text-xs"
              />
            </div>
          </div>

          <div className="border border-rule rounded-sm overflow-x-auto">
            <table className="w-full text-xs">
              <thead>
                <tr className="bg-sunk/60 border-b border-rule font-mono text-[11px] text-ink-3">
                  <th className="py-2 px-2.5 text-left">SKU / Kho</th>
                  <th className="py-2 px-2.5 text-right">Còn lại</th>
                  <th className="py-2 px-2.5 text-right">SL tốt (+on_hand)</th>
                  <th className="py-2 px-2.5 text-right">SL lỗi (defect)</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-rule">
                {lines
                  .filter((l) => l.remaining_qty > 0)
                  .map((l) => {
                    const inp = lineInputs[l.id] || { good_qty: 0, damaged_qty: 0 }
                    return (
                      <tr key={l.id}>
                        <td className="py-2 px-2.5 font-mono">
                          {l.sku_code} <span className="text-ink-3">@{l.store_code}</span>
                        </td>
                        <td className="py-2 px-2.5 text-right font-mono">{l.remaining_qty}</td>
                        <td className="py-2 px-2.5 text-right">
                          <input
                            type="number"
                            min={0}
                            max={l.remaining_qty}
                            value={inp.good_qty}
                            onChange={(e) =>
                              setLineInputs((prev) => ({
                                ...prev,
                                [l.id]: { ...inp, good_qty: Number(e.target.value) },
                              }))
                            }
                            className="input-field text-xs py-1 w-20 text-right font-mono"
                          />
                        </td>
                        <td className="py-2 px-2.5 text-right">
                          <input
                            type="number"
                            min={0}
                            max={l.remaining_qty}
                            value={inp.damaged_qty}
                            onChange={(e) =>
                              setLineInputs((prev) => ({
                                ...prev,
                                [l.id]: { ...inp, damaged_qty: Number(e.target.value) },
                              }))
                            }
                            className="input-field text-xs py-1 w-20 text-right font-mono"
                          />
                        </td>
                      </tr>
                    )
                  })}
              </tbody>
            </table>
          </div>

          <p className="text-[11px] text-ink-3">
            Hệ thống sẽ tự động cộng SL tốt vào <code>on_hand</code>, trừ (SL tốt + SL lỗi) khỏi{' '}
            <code>on_order</code>, và cập nhật lại <code>on_time_rate</code>, <code>defect_rate</code>,{' '}
            <code>avg_lead_time</code> vào đánh giá nhà cung cấp.
          </p>

          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setGrnModalOpen(false)}
              className="btn-secondary text-xs"
            >
              Hủy
            </button>
            <button
              type="button"
              disabled={receiveMutation.isPending}
              onClick={() => receiveMutation.mutate()}
              className="btn-primary text-xs"
            >
              {receiveMutation.isPending ? 'Đang ghi nhận...' : 'Xác nhận nhập kho'}
            </button>
          </div>
        </div>
      </Modal>

      {/* Modal Đóng PO */}
      <Modal
        isOpen={closeModalOpen}
        onClose={() => setCloseModalOpen(false)}
        title={`Đóng đơn mua hàng · ${po.po_number}`}
      >
        <div className="space-y-3">
          <p className="text-xs text-ink-2">
            {po.status === 'PARTIAL'
              ? 'Đơn đang ở trạng thái nhận một phần (PARTIAL). Đóng đơn sẽ giải phóng phần số lượng còn thiếu khỏi on_order. Vui lòng nhập lý do:'
              : 'Xác nhận hoàn tất và đóng hồ sơ đơn mua hàng này (RECEIVED → CLOSED).'}
          </p>
          <textarea
            rows={2}
            value={closeNotes}
            onChange={(e) => setCloseNotes(e.target.value)}
            placeholder="Ghi chú / lý do đóng đơn..."
            className="input-field text-xs"
          />
          <div className="flex justify-end gap-2">
            <button type="button" onClick={() => setCloseModalOpen(false)} className="btn-secondary text-xs">
              Hủy
            </button>
            <button
              type="button"
              disabled={closeMutation.isPending}
              onClick={() => closeMutation.mutate()}
              className="btn-primary text-xs"
            >
              Xác nhận đóng PO
            </button>
          </div>
        </div>
      </Modal>

      {/* Modal Hủy PO */}
      <Modal
        isOpen={cancelModalOpen}
        onClose={() => setCancelModalOpen(false)}
        title={`Hủy đơn mua hàng · ${po.po_number}`}
      >
        <div className="space-y-3">
          <p className="text-xs text-ink-2">
            Hủy PO sẽ chuyển trạng thái sang CANCELLED và trừ lại số lượng đặt khỏi <code>on_order</code>.
          </p>
          <textarea
            rows={2}
            value={cancelReason}
            onChange={(e) => setCancelReason(e.target.value)}
            placeholder="Nhập lý do hủy PO..."
            className="input-field text-xs"
          />
          <div className="flex justify-end gap-2">
            <button type="button" onClick={() => setCancelModalOpen(false)} className="btn-secondary text-xs">
              Quay lại
            </button>
            <button
              type="button"
              disabled={cancelMutation.isPending || !cancelReason.trim()}
              onClick={() => cancelMutation.mutate()}
              className="px-3 py-1.5 text-xs font-semibold bg-high text-card rounded-sm disabled:opacity-50"
            >
              Xác nhận hủy PO
            </button>
          </div>
        </div>
      </Modal>
    </div>
  )
}

export default PurchaseOrderDetail

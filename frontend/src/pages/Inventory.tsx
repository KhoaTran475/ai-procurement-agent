import React, { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import toast from 'react-hot-toast'
import { Edit3, History, RefreshCw, Search } from 'lucide-react'
import {
  adjustInventoryOnHand,
  getInventoryHistory,
  getInventoryOverview,
  type InventoryItem,
} from '../api/inventory'
import Badge from '../components/Badge'
import Modal from '../components/Modal'
import PageHeader from '../components/PageHeader'
import Spinner from '../components/Spinner'
import { fmtAuditTime, fmtNumber } from '../components/format'
import { useAuthStore } from '../store/authStore'

const CATEGORY_LABELS: Record<string, string> = {
  ALL: 'Tất cả nhóm hàng',
  FOODS: 'FOODS',
  HOBBIES: 'HOBBIES',
  HOUSEHOLD: 'HOUSEHOLD',
}

export const Inventory: React.FC = () => {
  const queryClient = useQueryClient()
  const { user } = useAuthStore()
  const [location, setLocation] = useState<string>('ALL')
  const [category, setCategory] = useState<string>('ALL')
  const [search, setSearch] = useState<string>('')
  const [editing, setEditing] = useState<InventoryItem | null>(null)
  const [newOnHand, setNewOnHand] = useState<string>('')
  const [adjustReason, setAdjustReason] = useState<string>('')
  const [historyOpen, setHistoryOpen] = useState<boolean>(false)

  const canAdjust = user?.role === 'ADMIN' || user?.role === 'MANAGER'

  const { data, isLoading, isFetching, refetch } = useQuery({
    queryKey: ['inventory-overview', location, category, search],
    queryFn: () => getInventoryOverview({ location, category, q: search }),
  })

  const { data: historyData, isLoading: loadingHistory } = useQuery({
    queryKey: ['inventory-history'],
    queryFn: () => getInventoryHistory(50),
    enabled: historyOpen,
  })

  const adjustMut = useMutation({
    mutationFn: () =>
      adjustInventoryOnHand(editing!.product_id, editing!.location_id, {
        on_hand: Math.max(0, Number(newOnHand) || 0),
        reason: adjustReason.trim() || 'Kiểm kê / điều chỉnh tồn kho',
      }),
    onSuccess: (res) => {
      const d = res.data
      toast.success(
        `Đã cập nhật tồn ${editing?.sku_code}@${editing?.store_code}: ${d.old_on_hand} → ${d.on_hand} đv`
      )
      setEditing(null)
      setAdjustReason('')
      queryClient.invalidateQueries({ queryKey: ['inventory-overview'] })
      queryClient.invalidateQueries({ queryKey: ['inventory-history'] })
      queryClient.invalidateQueries({ queryKey: ['dashboard-series'] })
      queryClient.invalidateQueries({ queryKey: ['store-summary'] })
    },
    onError: (err: any) => {
      toast.error(err?.response?.data?.detail || 'Không thể điều chỉnh số lượng tồn kho.')
    },
  })

  const items = data?.items ?? []
  const summary = data?.summary ?? {
    total_skus: 0,
    total_on_hand: 0,
    total_on_order: 0,
    shortage_count: 0,
    excess_count: 0,
  }
  const locations = data?.locations ?? []
  const categories = ['ALL', ...(data?.categories?.length ? data.categories : ['FOODS', 'HOBBIES', 'HOUSEHOLD'])]

  const openEditModal = (it: InventoryItem) => {
    setEditing(it)
    setNewOnHand(String(it.on_hand))
    setAdjustReason('')
  }

  return (
    <div className="space-y-6">
      <PageHeader
        eyebrow="Quản lý tồn kho trực quan · Tự động cập nhật theo PO / GRN"
        title="Kho hàng & Sản phẩm tồn kho"
        description="Theo dõi số lượng tồn tại kho (on_hand) và hàng đang về (on_order) theo từng cửa hàng và nhóm sản phẩm. Số liệu tự động thay đổi khi duyệt PR hoặc xác nhận nhập kho (GRN)."
        actions={
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => setHistoryOpen(true)}
              className="btn-secondary inline-flex items-center gap-1.5 text-xs"
            >
              <History className="w-3.5 h-3.5" />
              Lịch sử chỉnh tồn
            </button>
            <button
              type="button"
              onClick={() => refetch()}
              disabled={isFetching}
              className="btn-secondary inline-flex items-center gap-1.5 text-xs"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${isFetching ? 'animate-spin' : ''}`} />
              Làm mới
            </button>
          </div>
        }
      />

      {/* 4 thẻ KPI tổng quan */}
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
        <div className="card p-4">
          <div className="eyebrow">Tổng SKU đang hiển thị</div>
          <div className="mt-1 font-mono text-2xl font-bold text-ink tabular-nums">
            {fmtNumber(summary.total_skus, 0)}
          </div>
        </div>
        <div className="card p-4">
          <div className="eyebrow">Tổng tồn tại kho (on_hand)</div>
          <div className="mt-1 font-mono text-2xl font-bold text-low tabular-nums">
            {fmtNumber(summary.total_on_hand, 0)} <span className="text-xs font-normal text-ink-3">đv</span>
          </div>
        </div>
        <div className="card p-4">
          <div className="eyebrow">Tổng hàng đang về (on_order)</div>
          <div className="mt-1 font-mono text-2xl font-bold text-brand tabular-nums">
            {fmtNumber(summary.total_on_order, 0)} <span className="text-xs font-normal text-ink-3">đv</span>
          </div>
        </div>
        <div className="card p-4">
          <div className="eyebrow">Cảnh báo Thiếu / Dư</div>
          <div className="mt-1 font-mono text-2xl font-bold tabular-nums">
            <span className="text-high">{summary.shortage_count}</span>
            <span className="text-ink-3 text-base mx-1">/</span>
            <span className="text-med">{summary.excess_count}</span>
          </div>
        </div>
      </div>

      {/* Bộ lọc Cửa hàng, Nhóm hàng & Tìm SKU */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-1.5">
          {categories.map((cat) => {
            const active = category === cat
            return (
              <button
                key={cat}
                type="button"
                onClick={() => setCategory(cat)}
                className={`px-3 py-1.5 text-xs font-mono rounded-sm border transition-colors ${
                  active
                    ? 'bg-ink text-card border-ink font-semibold'
                    : 'bg-card text-ink-2 border-rule hover:bg-sunk'
                }`}
              >
                {CATEGORY_LABELS[cat] || cat}
              </button>
            )
          })}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <select
            value={location}
            onChange={(e) => setLocation(e.target.value)}
            className="input-field text-xs py-1.5 w-auto font-mono"
            aria-label="Lọc theo cửa hàng"
          >
            <option value="ALL">Tất cả cửa hàng</option>
            {locations.map((loc) => (
              <option key={loc.code} value={loc.code}>
                {loc.code} — {loc.name}
              </option>
            ))}
          </select>

          <div className="relative">
            <Search className="w-3.5 h-3.5 text-ink-3 absolute left-2.5 top-1/2 -translate-y-1/2" />
            <input
              type="text"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Tìm mã SKU..."
              className="input-field text-xs py-1.5 pl-8 w-48"
            />
          </div>
        </div>
      </div>

      {/* Bảng sản phẩm tồn kho */}
      {isLoading ? (
        <div className="py-12 flex justify-center">
          <Spinner />
        </div>
      ) : items.length === 0 ? (
        <div className="card p-10 text-center text-xs text-ink-3">
          Không tìm thấy sản phẩm tồn kho nào khớp với bộ lọc hiện tại.
        </div>
      ) : (
        <div className="card overflow-x-auto">
          <table className="w-full text-left border-collapse text-xs">
            <thead>
              <tr className="border-b border-rule bg-sunk/60 font-mono text-[11px] text-ink-3 uppercase">
                <th className="py-2.5 px-3">SKU / Sản phẩm</th>
                <th className="py-2.5 px-3">Nhóm</th>
                <th className="py-2.5 px-3">Cửa hàng</th>
                <th className="py-2.5 px-3 text-right">Tại kho (on_hand)</th>
                <th className="py-2.5 px-3 text-right">Đang về (on_order)</th>
                <th className="py-2.5 px-3 text-right">Tổng tồn</th>
                <th className="py-2.5 px-3">Mức tồn so với ROP</th>
                <th className="py-2.5 px-3">Trạng thái</th>
                <th className="py-2.5 px-3">Cập nhật gần nhất</th>
                {canAdjust && <th className="py-2.5 px-3 text-right">Kiểm kê</th>}
              </tr>
            </thead>
            <tbody className="divide-y divide-rule">
              {items.map((it) => {
                const rop = it.reorder_point
                const pct = rop && rop > 0 ? Math.min(100, Math.round((it.net_inventory / (rop * 2)) * 100)) : 50
                const barColor =
                  it.alert_type === 'SHORTAGE'
                    ? 'bg-high'
                    : it.alert_type === 'EXCESS'
                      ? 'bg-med'
                      : 'bg-low'
                return (
                  <tr key={`${it.product_id}-${it.location_id}`} className="hover:bg-sunk/40">
                    <td className="py-2.5 px-3">
                      <div className="font-mono font-semibold text-ink">{it.sku_code}</div>
                      {it.product_name && it.product_name !== it.sku_code && (
                        <div className="text-[11px] text-ink-3">{it.product_name}</div>
                      )}
                    </td>
                    <td className="py-2.5 px-3 font-mono text-ink-2">{it.category}</td>
                    <td className="py-2.5 px-3 font-mono font-semibold text-ink">{it.store_code}</td>
                    <td className="py-2.5 px-3 text-right font-mono font-bold text-ink tabular-nums">
                      {it.on_hand}
                    </td>
                    <td className="py-2.5 px-3 text-right font-mono tabular-nums">
                      {it.on_order > 0 ? (
                        <span className="text-brand font-semibold">+{it.on_order}</span>
                      ) : (
                        <span className="text-ink-3">0</span>
                      )}
                    </td>
                    <td className="py-2.5 px-3 text-right font-mono font-semibold tabular-nums">
                      {it.net_inventory}
                    </td>
                    <td className="py-2.5 px-3 w-40">
                      <div className="flex items-center justify-between font-mono text-[10px] text-ink-3 mb-1">
                        <span>{it.net_inventory} đv</span>
                        <span>ROP: {rop !== null ? rop : '—'}</span>
                      </div>
                      <div className="h-1.5 bg-sunk rounded-full overflow-hidden">
                        <div className={`h-full ${barColor}`} style={{ width: `${pct}%` }} />
                      </div>
                    </td>
                    <td className="py-2.5 px-3">
                      {it.alert_type === 'SAFE' ? (
                        <Badge variant="ok">An toàn</Badge>
                      ) : (
                        <Badge variant={it.alert_type.toLowerCase()}>
                          {it.alert_type === 'SHORTAGE' ? `Thiếu (${it.risk_level})` : `Dư (${it.risk_level})`}
                        </Badge>
                      )}
                    </td>
                    <td className="py-2.5 px-3 font-mono text-[11px] text-ink-3 whitespace-nowrap">
                      {it.updated_at ? fmtAuditTime(it.updated_at) : '—'}
                    </td>
                    {canAdjust && (
                      <td className="py-2.5 px-3 text-right">
                        <button
                          type="button"
                          onClick={() => openEditModal(it)}
                          className="inline-flex items-center gap-1 text-brand hover:underline font-mono text-[11px]"
                        >
                          <Edit3 className="w-3 h-3" /> Chỉnh tồn
                        </button>
                      </td>
                    )}
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}

      {/* Modal điều chỉnh tồn kho thủ công (ADMIN / MANAGER) */}
      <Modal
        isOpen={Boolean(editing)}
        onClose={() => setEditing(null)}
        title={editing ? `Điều chỉnh tồn kho · ${editing.sku_code} @ ${editing.store_code}` : ''}
      >
        {editing && (
          <div className="space-y-4 text-xs">
            <div className="p-2.5 bg-sunk/60 border border-rule rounded-sm font-mono flex justify-between">
              <span>Tồn hiện tại (on_hand): <strong>{editing.on_hand} đv</strong></span>
              <span>Đang về (on_order): <strong>{editing.on_order} đv</strong></span>
            </div>
            <div>
              <label className="block font-mono text-ink-2 mb-1">Số lượng tồn mới (on_hand)</label>
              <input
                type="number"
                min={0}
                value={newOnHand}
                onChange={(e) => setNewOnHand(e.target.value)}
                className="input-field text-xs font-mono"
              />
            </div>
            <div>
              <label className="block font-mono text-ink-2 mb-1">Lý do kiểm kê / điều chỉnh</label>
              <input
                type="text"
                value={adjustReason}
                onChange={(e) => setAdjustReason(e.target.value)}
                placeholder="VD: Kiểm kê thực tế cuối ngày / mô phỏng bán hết hàng"
                className="input-field text-xs"
              />
            </div>
            <div className="flex justify-end gap-2">
              <button type="button" onClick={() => setEditing(null)} className="btn-secondary text-xs">
                Hủy
              </button>
              <button
                type="button"
                disabled={adjustMut.isPending || newOnHand === '' || !adjustReason.trim()}
                onClick={() => adjustMut.mutate()}
                className="btn-primary text-xs disabled:opacity-50"
              >
                {adjustMut.isPending ? 'Đang lưu...' : 'Lưu số tồn mới'}
              </button>
            </div>
          </div>
        )}
      </Modal>

      {/* Modal Lịch sử chỉnh sửa tồn kho */}
      <Modal
        isOpen={historyOpen}
        onClose={() => setHistoryOpen(false)}
        title="Lịch sử chỉnh sửa tồn kho thủ công"
        maxWidthClass="max-w-2xl"
      >
        {loadingHistory ? (
          <div className="py-8 flex justify-center">
            <Spinner />
          </div>
        ) : !(historyData?.items?.length) ? (
          <p className="text-xs text-ink-3 py-4">Chưa có lần điều chỉnh tồn kho thủ công nào.</p>
        ) : (
          <div className="divide-y divide-rule border border-rule rounded-sm max-h-[60vh] overflow-y-auto">
            {historyData.items.map((h) => (
              <div key={h.id} className="p-3 text-xs space-y-1">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-mono font-semibold text-ink">
                    {h.sku_code} <span className="text-ink-3">@{h.store_code}</span>
                    <span className="ml-2 font-normal text-ink-2">
                      {h.old_on_hand ?? '—'} → <strong className="text-brand">{h.new_on_hand ?? '—'}</strong> đv
                    </span>
                  </span>
                  <span className="font-mono text-[11px] text-ink-3">{fmtAuditTime(h.created_at)}</span>
                </div>
                <div className="text-ink-2">
                  Người chỉnh: <span className="font-mono text-ink">{h.actor_name}</span>
                </div>
                <div className="text-ink-2">
                  Lý do: <span className="text-ink">{h.reason || '—'}</span>
                </div>
              </div>
            ))}
          </div>
        )}
      </Modal>
    </div>
  )
}

export default Inventory

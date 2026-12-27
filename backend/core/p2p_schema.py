"""Đảm bảo schema Giai đoạn 3 (Procure-to-Pay: PO lines, GRN) tồn tại và backfill PO cũ."""
from __future__ import annotations

import logging
from backend.core.database import get_db, text

logger = logging.getLogger("procurement_backend")
_P2P_SCHEMA_READY = False


def ensure_p2p_schema() -> None:
    """Tự động bổ sung bảng purchase_order_lines, goods_receipts, goods_receipt_lines (idempotent)."""
    global _P2P_SCHEMA_READY
    if _P2P_SCHEMA_READY:
        return
    try:
        with get_db() as session:
            session.execute(
                text(
                    """ALTER TABLE purchase_orders
                       ADD COLUMN IF NOT EXISTS currency CHAR(3) NOT NULL DEFAULT 'USD',
                       ADD COLUMN IF NOT EXISTS notes TEXT,
                       ADD COLUMN IF NOT EXISTS sent_at TIMESTAMPTZ,
                       ADD COLUMN IF NOT EXISTS closed_at TIMESTAMPTZ,
                       ADD COLUMN IF NOT EXISTS created_by BIGINT REFERENCES users(id),
                       ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                       ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT now()"""
                )
            )
            session.execute(
                text(
                    """CREATE TABLE IF NOT EXISTS purchase_order_lines (
                           id                    BIGSERIAL PRIMARY KEY,
                           po_id                 BIGINT NOT NULL REFERENCES purchase_orders(id) ON DELETE CASCADE,
                           request_id            BIGINT REFERENCES purchase_requests(id),
                           request_line_id       BIGINT REFERENCES purchase_request_lines(id),
                           product_id            BIGINT NOT NULL REFERENCES products(id),
                           location_id           BIGINT NOT NULL REFERENCES locations(id),
                           quote_id              BIGINT REFERENCES supplier_quotes(id),
                           ordered_qty           INTEGER NOT NULL CHECK (ordered_qty > 0),
                           received_good_qty     INTEGER NOT NULL DEFAULT 0 CHECK (received_good_qty >= 0),
                           received_damaged_qty  INTEGER NOT NULL DEFAULT 0 CHECK (received_damaged_qty >= 0),
                           unit_price            NUMERIC(14,2) NOT NULL CHECK (unit_price >= 0),
                           line_total            NUMERIC(16,2) GENERATED ALWAYS AS (ordered_qty * unit_price) STORED,
                           expected_date         DATE,
                           created_at            TIMESTAMPTZ NOT NULL DEFAULT now()
                       )"""
                )
            )
            session.execute(
                text(
                    """CREATE TABLE IF NOT EXISTS goods_receipts (
                           id              BIGSERIAL PRIMARY KEY,
                           grn_number      VARCHAR(30) NOT NULL UNIQUE,
                           po_id           BIGINT NOT NULL REFERENCES purchase_orders(id) ON DELETE CASCADE,
                           received_date   DATE NOT NULL,
                           received_by     BIGINT REFERENCES users(id),
                           notes           TEXT,
                           created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
                       )"""
                )
            )
            session.execute(
                text(
                    """CREATE TABLE IF NOT EXISTS goods_receipt_lines (
                           id              BIGSERIAL PRIMARY KEY,
                           grn_id          BIGINT NOT NULL REFERENCES goods_receipts(id) ON DELETE CASCADE,
                           po_line_id      BIGINT NOT NULL REFERENCES purchase_order_lines(id) ON DELETE CASCADE,
                           product_id      BIGINT NOT NULL REFERENCES products(id),
                           location_id     BIGINT NOT NULL REFERENCES locations(id),
                           good_qty        INTEGER NOT NULL DEFAULT 0 CHECK (good_qty >= 0),
                           damaged_qty     INTEGER NOT NULL DEFAULT 0 CHECK (damaged_qty >= 0),
                           notes           TEXT,
                           CHECK (good_qty + damaged_qty > 0)
                       )"""
                )
            )
            session.execute(text("CREATE INDEX IF NOT EXISTS idx_po_status_supplier ON purchase_orders (status, supplier_id, order_date DESC)"))
            session.execute(text("CREATE INDEX IF NOT EXISTS idx_po_request ON purchase_orders (request_id) WHERE request_id IS NOT NULL"))
            session.execute(text("CREATE INDEX IF NOT EXISTS idx_po_lines_po ON purchase_order_lines (po_id)"))
            session.execute(text("CREATE INDEX IF NOT EXISTS idx_po_lines_prod_loc ON purchase_order_lines (product_id, location_id)"))
            session.execute(text("CREATE INDEX IF NOT EXISTS idx_grn_po ON goods_receipts (po_id, received_date DESC)"))
            session.execute(text("CREATE INDEX IF NOT EXISTS idx_grn_lines_grn ON goods_receipt_lines (grn_id)"))

            # Backfill purchase_order_lines cho các PO lịch sử/mô phỏng chưa có dòng chi tiết
            session.execute(
                text(
                    """INSERT INTO purchase_order_lines (
                           po_id, request_id, request_line_id, product_id, location_id, quote_id,
                           ordered_qty, received_good_qty, received_damaged_qty, unit_price, expected_date
                       )
                       SELECT
                           po.id,
                           po.request_id,
                           prl.id,
                           prl.product_id,
                           prl.location_id,
                           prl.quote_id,
                           prl.qty,
                           CASE WHEN po.status IN ('RECEIVED', 'CLOSED') THEN prl.qty ELSE 0 END,
                           0,
                           prl.unit_price,
                           COALESCE(po.expected_date, prl.needed_by_date)
                       FROM purchase_orders po
                       JOIN LATERAL (
                           SELECT DISTINCT ON (l.product_id, l.location_id)
                                  l.id, l.product_id, l.location_id, l.quote_id, l.qty, l.unit_price,
                                  l.needed_by_date
                           FROM purchase_request_lines l
                           WHERE l.request_id = po.request_id
                             AND l.supplier_id = po.supplier_id
                           ORDER BY l.product_id, l.location_id, l.is_selected DESC, l.is_recommended DESC, l.id ASC
                       ) prl ON TRUE
                       WHERE po.request_id IS NOT NULL
                         AND NOT EXISTS (SELECT 1 FROM purchase_order_lines pol WHERE pol.po_id = po.id)"""
                )
            )
            session.execute(
                text(
                    """UPDATE purchase_orders po
                       SET currency = pr.currency
                       FROM purchase_requests pr
                       WHERE po.request_id = pr.id
                         AND pr.currency IS NOT NULL
                         AND po.currency <> pr.currency"""
                )
            )
            # Giai đoạn 4: Chính sách tồn kho mở rộng, điều chuyển nội bộ, ngân sách danh mục, thông báo
            session.execute(
                text(
                    """ALTER TABLE inventory_policies
                       ADD COLUMN IF NOT EXISTS abc_class CHAR(1) CHECK (abc_class IN ('A','B','C')),
                       ADD COLUMN IF NOT EXISTS xyz_class CHAR(1) CHECK (xyz_class IN ('X','Y','Z')),
                       ADD COLUMN IF NOT EXISTS shelf_life_days INTEGER CHECK (shelf_life_days IS NULL OR shelf_life_days > 0),
                       ADD COLUMN IF NOT EXISTS order_multiple INTEGER NOT NULL DEFAULT 1 CHECK (order_multiple >= 1)"""
                )
            )
            session.execute(
                text(
                    """CREATE TABLE IF NOT EXISTS store_transfers (
                           id               BIGSERIAL PRIMARY KEY,
                           transfer_code    VARCHAR(30) NOT NULL UNIQUE,
                           product_id       BIGINT NOT NULL REFERENCES products(id),
                           from_location_id BIGINT NOT NULL REFERENCES locations(id),
                           to_location_id   BIGINT NOT NULL REFERENCES locations(id),
                           qty              INTEGER NOT NULL CHECK (qty > 0),
                           status           VARCHAR(20) NOT NULL DEFAULT 'PROPOSED'
                                            CHECK (status IN ('PROPOSED','APPROVED','COMPLETED','CANCELLED')),
                           reason           TEXT,
                           created_by       BIGINT REFERENCES users(id),
                           approved_by      BIGINT REFERENCES users(id),
                           completed_at     TIMESTAMPTZ,
                           created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
                           CHECK (from_location_id <> to_location_id)
                       )"""
                )
            )
            session.execute(
                text(
                    """CREATE TABLE IF NOT EXISTS category_budgets (
                           id            BIGSERIAL PRIMARY KEY,
                           category      VARCHAR(50) NOT NULL,
                           budget_month  CHAR(7) NOT NULL,
                           budget_limit  NUMERIC(16,2) NOT NULL CHECK (budget_limit >= 0),
                           currency      CHAR(3) NOT NULL DEFAULT 'USD',
                           updated_by    BIGINT REFERENCES users(id),
                           updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
                           UNIQUE (category, budget_month)
                       )"""
                )
            )
            session.execute(
                text(
                    """CREATE TABLE IF NOT EXISTS notifications (
                           id            BIGSERIAL PRIMARY KEY,
                           notif_type    VARCHAR(30) NOT NULL
                                         CHECK (notif_type IN ('PR_OVERDUE','PO_OVERDUE','CONTRACT_EXPIRING','BUDGET_EXCEEDED')),
                           severity      VARCHAR(10) NOT NULL DEFAULT 'MEDIUM'
                                         CHECK (severity IN ('LOW','MEDIUM','HIGH')),
                           title         VARCHAR(200) NOT NULL,
                           message       TEXT NOT NULL,
                           entity        VARCHAR(50),
                           entity_id     BIGINT,
                           channel       VARCHAR(20) NOT NULL DEFAULT 'IN_APP',
                           delivered     BOOLEAN NOT NULL DEFAULT FALSE,
                           is_read       BOOLEAN NOT NULL DEFAULT FALSE,
                           created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
                       )"""
                )
            )
            session.execute(text("CREATE INDEX IF NOT EXISTS idx_transfers_status ON store_transfers (status, created_at DESC)"))
            session.execute(text("CREATE INDEX IF NOT EXISTS idx_notifications_unread ON notifications (is_read, created_at DESC)"))
        _P2P_SCHEMA_READY = True
    except Exception as exc:
        logger.debug("ensure_p2p_schema skipped/deferred: %s", exc)

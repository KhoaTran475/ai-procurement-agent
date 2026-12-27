-- ============================================================
-- Giai đoạn 3: Khép kín vòng đời Procure-to-Pay (PR -> PO -> GRN)
-- ============================================================

ALTER TABLE purchase_orders
    ADD COLUMN IF NOT EXISTS currency CHAR(3) NOT NULL DEFAULT 'USD',
    ADD COLUMN IF NOT EXISTS notes TEXT,
    ADD COLUMN IF NOT EXISTS sent_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS closed_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS created_by BIGINT REFERENCES users(id),
    ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT now();

CREATE TABLE IF NOT EXISTS purchase_order_lines (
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
);

CREATE TABLE IF NOT EXISTS goods_receipts (
    id              BIGSERIAL PRIMARY KEY,
    grn_number      VARCHAR(30) NOT NULL UNIQUE,
    po_id           BIGINT NOT NULL REFERENCES purchase_orders(id) ON DELETE CASCADE,
    received_date   DATE NOT NULL,
    received_by     BIGINT REFERENCES users(id),
    notes           TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS goods_receipt_lines (
    id              BIGSERIAL PRIMARY KEY,
    grn_id          BIGINT NOT NULL REFERENCES goods_receipts(id) ON DELETE CASCADE,
    po_line_id      BIGINT NOT NULL REFERENCES purchase_order_lines(id) ON DELETE CASCADE,
    product_id      BIGINT NOT NULL REFERENCES products(id),
    location_id     BIGINT NOT NULL REFERENCES locations(id),
    good_qty        INTEGER NOT NULL DEFAULT 0 CHECK (good_qty >= 0),
    damaged_qty     INTEGER NOT NULL DEFAULT 0 CHECK (damaged_qty >= 0),
    notes           TEXT,
    CHECK (good_qty + damaged_qty > 0)
);

CREATE INDEX IF NOT EXISTS idx_po_status_supplier ON purchase_orders (status, supplier_id, order_date DESC);
CREATE INDEX IF NOT EXISTS idx_po_request ON purchase_orders (request_id) WHERE request_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_po_lines_po ON purchase_order_lines (po_id);
CREATE INDEX IF NOT EXISTS idx_po_lines_prod_loc ON purchase_order_lines (product_id, location_id);
CREATE INDEX IF NOT EXISTS idx_grn_po ON goods_receipts (po_id, received_date DESC);
CREATE INDEX IF NOT EXISTS idx_grn_lines_grn ON goods_receipt_lines (grn_id);

-- Backfill purchase_order_lines cho các purchase_orders cũ/mô phỏng chưa có dòng chi tiết
INSERT INTO purchase_order_lines (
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
    COALESCE(po.expected_date, prl.expected_delivery_date, prl.needed_by_date)
FROM purchase_orders po
JOIN LATERAL (
    SELECT DISTINCT ON (l.product_id, l.location_id)
           l.id, l.product_id, l.location_id, l.quote_id, l.qty, l.unit_price,
           l.expected_delivery_date, l.needed_by_date
    FROM purchase_request_lines l
    WHERE l.request_id = po.request_id
      AND l.supplier_id = po.supplier_id
    ORDER BY l.product_id, l.location_id, l.is_selected DESC, l.is_recommended DESC, l.id ASC
) prl ON TRUE
WHERE po.request_id IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM purchase_order_lines pol WHERE pol.po_id = po.id);

-- Đồng bộ currency của PO từ PR nếu có
UPDATE purchase_orders po
SET currency = pr.currency
FROM purchase_requests pr
WHERE po.request_id = pr.id
  AND pr.currency IS NOT NULL
  AND po.currency <> pr.currency;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_svc') THEN
        GRANT SELECT ON purchase_orders, purchase_order_lines, goods_receipts, goods_receipt_lines TO agent_svc;
        REVOKE INSERT, UPDATE, DELETE ON purchase_orders, purchase_order_lines, goods_receipts, goods_receipt_lines FROM agent_svc;
    END IF;
END$$;

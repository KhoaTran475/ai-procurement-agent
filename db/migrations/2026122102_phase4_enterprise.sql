-- ============================================================
-- Giai đoạn 4: Inter-store Transfer, ABC-XYZ/Shelf Life/Order Multiple,
-- Ngân sách tháng theo danh mục, Thông báo chủ động
-- ============================================================

ALTER TABLE inventory_policies
    ADD COLUMN IF NOT EXISTS abc_class CHAR(1) CHECK (abc_class IN ('A','B','C')),
    ADD COLUMN IF NOT EXISTS xyz_class CHAR(1) CHECK (xyz_class IN ('X','Y','Z')),
    ADD COLUMN IF NOT EXISTS shelf_life_days INTEGER CHECK (shelf_life_days IS NULL OR shelf_life_days > 0),
    ADD COLUMN IF NOT EXISTS order_multiple INTEGER NOT NULL DEFAULT 1 CHECK (order_multiple >= 1);

CREATE TABLE IF NOT EXISTS store_transfers (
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
);

CREATE TABLE IF NOT EXISTS category_budgets (
    id            BIGSERIAL PRIMARY KEY,
    category      VARCHAR(50) NOT NULL,
    budget_month  CHAR(7) NOT NULL,
    budget_limit  NUMERIC(16,2) NOT NULL CHECK (budget_limit >= 0),
    currency      CHAR(3) NOT NULL DEFAULT 'USD',
    updated_by    BIGINT REFERENCES users(id),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (category, budget_month)
);

CREATE TABLE IF NOT EXISTS notifications (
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
);

CREATE INDEX IF NOT EXISTS idx_transfers_status ON store_transfers (status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_notifications_unread ON notifications (is_read, created_at DESC);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_svc') THEN
        GRANT SELECT ON store_transfers, category_budgets, notifications TO agent_svc;
        REVOKE INSERT, UPDATE, DELETE ON store_transfers, category_budgets FROM agent_svc;
    END IF;
END$$;

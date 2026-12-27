-- Tách riêng ngày nhà cung cấp giao dự kiến (expected_delivery_date) trên dòng phiếu đề xuất
ALTER TABLE purchase_request_lines
    ADD COLUMN IF NOT EXISTS expected_delivery_date DATE;

UPDATE purchase_request_lines
SET expected_delivery_date = needed_by_date
WHERE expected_delivery_date IS NULL;

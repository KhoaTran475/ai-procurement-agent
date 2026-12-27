# AI Procurement Agent

Hệ thống hỗ trợ quản lý tồn kho và mua hàng thông minh (**Human-in-the-loop**) cho cửa hàng bán lẻ, khép kín vòng đời **Dự báo → Cảnh báo tự động → AI Agent lập đề xuất (PR) → Phê duyệt → Đơn mua hàng (PO) → Nhập kho (GRN)**.

---

## 1. Tính năng chính

- **Dự báo nhu cầu & Cảnh báo tồn kho tự động**
  - Mô hình **LightGBM** (`P10`, `P50`, `P90` và `mean` Tweedie) trên bộ dữ liệu Walmart M5 (mốc ngày nghiệp vụ mô phỏng `2016-05-22`, kèm đồng hồ ngày nghiệp vụ trên Sidebar).
  - Tự động đồng bộ cảnh báo (`SHORTAGE` / `EXCESS`) ngay khi chỉnh tồn kho, nhập kho GRN, đóng/hủy PO và quét định kỳ chạy nền (`AUTO_ALERT_SCAN_INTERVAL_SECONDS=300`).
- **Kho hàng & Tồn kho (`/inventory`)**
  - Theo dõi `on_hand`, `on_order`, tổng tồn so với `ROP`, lọc theo cửa hàng (`CA_1`, `TX_1`) và nhóm hàng (`FOODS`, `HOBBIES`, `HOUSEHOLD`).
  - Cho phép `ADMIN` / `MANAGER` chỉnh tồn thủ công kèm lý do và xem **Lịch sử chỉnh tồn** từ `audit_logs`.
- **AI Procurement Agent (`/agent`)**
  - Điều phối bằng ngôn ngữ tự nhiên qua **Ollama (Qwen 2.5 local)**, tra cứu tồn kho, dự báo, báo giá, hợp đồng và **chỉ tạo phiếu nháp (`DRAFT`)**.
  - Phân quyền riêng `agent_svc` ở tầng PostgreSQL (`AGENT_DATABASE_URL`) — chặn ghi `purchase_orders`, `purchase_order_lines`, `goods_receipts`, `request_decisions`, `audit_logs`.
- **Quản lý Phiếu đề xuất (`/requests`)**
  - Hỗ trợ `PURCHASER` sửa số lượng dòng (`EDIT_LINE`), hủy phiếu (`CANCEL`, tự mở lại cảnh báo), và **Gộp nhiều SKU cùng NCC** để đạt MOQ & chiết khấu bậc số lượng.
  - Kiểm soát nội bộ (**Segregation of Duties**): người lập/gửi duyệt không được tự phê duyệt chính phiếu của mình; chặn duyệt nếu báo giá hết hạn hoặc dự báo không hợp lệ trừ khi nhập `override_reason`.
- **Đơn mua hàng & Nhập kho (`/purchase-orders`)**
  - Khi duyệt PR → tự động sinh `purchase_orders` + `purchase_order_lines` (`CREATED`) và cộng `on_order`.
  - Vòng đời PO: `CREATED → SENT → PARTIAL → RECEIVED → CLOSED / CANCELLED`, hỗ trợ gộp nhiều PO `CREATED` cùng NCC và xuất file **CSV / HTML (in PDF)** gửi NCC.
  - Xác nhận nhập kho (**GRN**): nhập số lượng tốt/lỗi, tự cộng `on_hand`, trừ `on_order`, và tự tính lại `on_time_rate`, `defect_rate`, `avg_lead_time`, `total_score` vào `supplier_evaluations`.
- **Hợp đồng (Hybrid RAG) & Đánh giá NCC (`/contracts`, `/suppliers`)**
  - Rút trích điều khoản hợp đồng kết hợp **Rule-based + LLM**, kiểm tra tuân thủ (`OK` / `WARN` / `BLOCKED`) trước khi xếp hạng.
  - Chấm điểm NCC bằng **Weighted Sum Model (WSM)**: giá (`min_price / price`), thời gian giao (`Min-Max` đảo), độ tin cậy (`on_time_rate × (1 - defect_rate)`).
- **Quản trị người dùng & Cài đặt (`/admin/users`, `/settings`)**
  - Khóa/mở tài khoản (`is_active`), đổi role, đặt lại mật khẩu (`ADMIN` only).

---

## 2. Cấu trúc dự án

```text
AI-agent/
├── backend/
│   ├── agent/                # Orchestrator, prompts, tool registry & agent tools
│   ├── core/                 # Config, DB, security, settings, RAG/compliance, P2P logic
│   ├── routers/              # FastAPI routers (auth, dashboard, alerts, requests, purchase_orders, contracts, suppliers, ...)
│   ├── tests/                # Unit & integration tests
│   └── main.py               # Entrypoint FastAPI + background cleanup/alert scan
├── frontend/
│   └── src/
│       ├── api/              # Axios API clients
│       ├── components/       # UI components (Sidebar + business-date clock, Badge, ForecastChart, ...)
│       └── pages/            # Dashboard, Inventory, Requests, PurchaseOrders, AgentChat, Contracts, Suppliers, AdminUsers, Settings
├── db/
│   ├── schema.sql            # DDL PostgreSQL 16 + pgvector
│   ├── permissions.sql       # Phân quyền role agent_svc
│   ├── load_to_postgres.py   # Nạp dữ liệu M5 + dữ liệu mô phỏng
│   └── migrations/           # Các bản migration theo timestamp
├── ml/                       # Feature engineering, LightGBM training & save_forecasts.py
├── ollama/                   # Modelfile tối ưu cho Qwen 2.5 local
├── scripts/                  # Script tiện ích & tối ưu GPU
├── docker-compose.yml        # db (pgvector/pg16), backend (FastAPI), frontend (Nginx)
└── .env.example              # Mẫu biến môi trường
```

---

## 3. Cài đặt & Khởi chạy (Docker)

### Yêu cầu
- [Docker Desktop](https://www.docker.com/products/docker-desktop/) (Docker Compose v2+)
- [Ollama](https://ollama.com/) chạy trên máy host (mặc định `http://host.docker.internal:11434`, model `qwen2.5-3b-fast` & embedding `bge-m3`)

### Bước 1: Thiết lập biến môi trường
```powershell
Copy-Item .env.example .env
# Linux/macOS: cp .env.example .env
```
Cập nhật `DB_PASSWORD`, `JWT_SECRET_KEY`, (tùy chọn) `AGENT_DATABASE_URL` trong `.env`.

### Bước 2: Build và khởi chạy toàn bộ stack
```bash
docker compose up -d --build
```
- **Frontend:** `http://localhost:3000`
- **Backend API / Swagger:** `http://localhost:8000/docs`
- **PostgreSQL 16 (pgvector):** `localhost:5432`

### Bước 3: Áp dụng phân quyền `agent_svc` & migration (nếu dùng DB có sẵn)
```bash
docker compose exec db psql -U app -d procurement -f /db/permissions.sql
docker compose exec db psql -U app -d procurement -f /db/migrations/2026122001_pr_lines_expected_delivery_date.sql
docker compose exec db psql -U app -d procurement -f /db/migrations/2026122101_phase3_procure_to_pay.sql
```

### Chạy lại dự báo LightGBM (28 ngày, có `mean` Tweedie)
```bash
docker exec procurement_backend python -m ml.save_forecasts --mode production --source db --train-until 2016-05-22 --horizon 28
```

---

## 4. Kiểm thử

Chạy các unit test nhanh (không cần kết nối DB thật):
```powershell
$env:PYTHONPATH="."; python -m unittest backend/tests/test_phase1a_fixes.py backend/tests/test_phase1b_fixes.py backend/tests/test_phase2.py backend/tests/test_phase3_p2p.py
```

Hoặc chạy bộ test tích hợp trên DB test riêng (`procurement_test_*`):
```bash
bash scripts/make_test_template.sh
pytest -v
```

---

## 5. CI/CD (GitHub Actions)

Workflow tại `.github/workflows/ci.yml` tự động:
1. **CI (`lint-and-test`):** khởi tạo PostgreSQL 16, nạp schema/permissions/seed và chạy pytest.
2. **CD (`build-and-push`):** build và push Docker image lên GHCR.
3. **CD (`deploy`):** triển khai bằng `docker-compose.prod.yml` khi cấu hình GitHub Secrets.

---

## Quy tắc SQL (bắt buộc)

- Dùng `%(param)s` cho mọi parameterized query với `psycopg` 3 (không dùng `:param` hay f-string ghép SQL).
- Ký tự `%` trong `LIKE` phải viết `%%` (vd: `WHERE col LIKE '%%abc%%'`).
- Tránh dùng cùng một placeholder `%(param)s` ở hai ngữ cảnh kiểu khác nhau (vd vừa gán `VARCHAR` vừa so sánh `text`) để tránh `AmbiguousParameter` của psycopg3.

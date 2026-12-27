# AI Procurement Agent

Hệ thống hỗ trợ **quản lý tồn kho và mua hàng thông minh (Human-in-the-loop)** dành cho cửa hàng bán lẻ. Ứng dụng kết hợp **dự báo nhu cầu (LightGBM)**, **AI Agent chạy mô hình ngôn ngữ lớn cục bộ (Ollama / Qwen 2.5)**, **kiểm tra tuân thủ hợp đồng (Hybrid RAG)** và **quy trình mua hàng khép kín `PR → PO → GRN`**.

> **Nguyên tắc cốt lõi:** AI Agent chỉ phân tích và tạo **phiếu đề xuất nháp (`DRAFT`)**. Mọi quyết định phê duyệt, phát hành đơn mua hàng và nhập kho đều do con người kiểm soát.

---

## 1. Kiến trúc & Công nghệ

| Thành phần | Công nghệ |
|---|---|
| **Frontend** | React 18, TypeScript, Vite, Tailwind CSS, TanStack Query, Zustand, Recharts |
| **Backend** | FastAPI (Python 3.12), Pydantic, psycopg 3 |
| **Cơ sở dữ liệu** | PostgreSQL 16 + `pgvector` (Vector search) + Full-Text Search |
| **Dự báo nhu cầu (ML)** | LightGBM (dự báo phân vị `P10 / P50 / P90` và kỳ vọng `mean` theo phân phối Tweedie) |
| **AI Agent & RAG** | Ollama local (`qwen2.5-3b-fast`), Embedding (`bge-m3`), Hybrid RAG (Vector + FTS) |
| **Triển khai & CI/CD** | Docker Compose, Nginx, GitHub Actions (GHCR) |

---

## 2. Chức năng chính

### Sổ cái tồn kho & Cảnh báo tự động (`/dashboard`)
- Theo dõi tồn tại kho (`on_hand`), hàng đang về (`on_order`), điểm đặt hàng lại (`ROP`), số ngày đủ bán (`days_of_cover`) và cảnh báo **Thiếu (`SHORTAGE`) / Dư (`EXCESS`)** theo mức `HIGH / MEDIUM / LOW`.
- Tự động đồng bộ lại cảnh báo ngay khi chỉnh tồn kho, nhập kho GRN, đóng/hủy PO và tự quét định kỳ chạy nền (`AUTO_ALERT_SCAN_INTERVAL_SECONDS`, mặc định 300 giây).
- Đồng hồ **Ngày nghiệp vụ** hiển thị trực tiếp trên thanh điều hướng (dữ liệu Walmart M5, mốc mô phỏng `2016-05-22`).

### Kho hàng & Tồn kho (`/inventory`)
- Quản lý danh sách sản phẩm tồn kho kèm lọc theo **cửa hàng** (`CA_1`, `TX_1`), **nhóm hàng** (`FOODS`, `HOBBIES`, `HOUSEHOLD`) và tìm kiếm theo mã SKU/tên.
- Hiển thị 4 chỉ số tổng quan (Tổng SKU, Tổng `on_hand`, Tổng `on_order`, Cảnh báo Thiếu/Dư) và thanh mức tồn trực quan so với `ROP`.
- Cho phép `ADMIN` / `MANAGER` chỉnh tồn thủ công kèm lý do và tra cứu **Lịch sử chỉnh tồn** (`audit_logs`).

### Bàn điều phối AI Agent (`/agent`)
- Giao việc bằng ngôn ngữ tự nhiên tiếng Việt (vd: *"Kiểm tra tồn kho FOODS_3_795 tại CA_1 và lập phiếu đề xuất"*).
- Agent tự gọi các công cụ kiểm tra tồn kho, dự báo 28 ngày, báo giá hiệu lực, điều khoản hợp đồng và tạo **phiếu đề xuất nháp (`DRAFT`)**.
- Hiển thị tiến trình gọi công cụ (`ToolTimeline`), câu trả lời có kiểm chứng số liệu và liên kết trực tiếp tới phiếu vừa tạo.

### Phiếu đề xuất mua hàng — PR (`/requests`)
- Vòng đời: `DRAFT → PENDING_APPROVAL → APPROVED / REJECTED / CANCELLED` (kèm trạng thái `REVISION_REQUESTED`).
- So sánh 3 phương án NCC (*Nhanh nhất*, *Cân bằng*, *Rẻ nhất*) dựa trên ảnh chụp báo giá và kiểm tra tuân thủ hợp đồng.
- Cho phép `PURCHASER` / `ADMIN` sửa số lượng dòng (`EDIT_LINE`), hủy phiếu (`CANCEL`, tự mở lại cảnh báo) và **gộp nhiều SKU thiếu hàng cùng nhà cung cấp** để đạt **MOQ** và hưởng chiết khấu bậc số lượng.
- **Kiểm soát nội bộ (Segregation of Duties):** người lập/gửi duyệt không được tự phê duyệt phiếu của chính mình; chặn duyệt khi báo giá hết hạn hoặc dự báo không hợp lệ trừ khi nhập `override_reason`.

### Đơn mua hàng & Nhập kho — PO / GRN (`/purchase-orders`)
- Tự động sinh **Đơn mua hàng (`PO`, trạng thái `CREATED`)** và cộng `on_order` ngay khi Quản lý phê duyệt PR.
- Vòng đời PO: `CREATED → SENT → PARTIAL → RECEIVED → CLOSED / CANCELLED`.
- Hỗ trợ gộp nhiều PO `CREATED` cùng NCC thành 1 đơn, xuất file **CSV (UTF-8 BOM)** hoặc **bản in HTML/PDF** gửi nhà cung cấp.
- Xác nhận nhập kho (**GRN**): nhập số lượng tốt/lỗi và ngày nhận thực tế → tự động cộng `on_hand`, trừ `on_order`, và tính lại `on_time_rate`, `defect_rate`, `avg_lead_time`, `total_score` của nhà cung cấp.

### Hồ sơ hợp đồng & Hybrid RAG (`/contracts`)
- Tải lên hợp đồng và phụ lục sửa đổi (PDF/DOCX), lưu trữ vector embedding trên `pgvector`.
- Trích xuất điều khoản theo cơ chế **Hybrid (Rule-based + LLM)** kèm trích dẫn nguyên văn và bước xác nhận của con người (`CONFIRMED`).
- Kiểm tra tuân thủ theo luật (`OK` / `WARN` / `BLOCKED`): giá trần, MOQ, thời gian giao, tỉ lệ giao đúng hạn cam kết, chiết khấu theo bậc số lượng.

### Nhà cung cấp & Chấm điểm WSM (`/suppliers`)
- Quản lý báo giá theo thời gian hiệu lực (kèm bậc chiết khấu số lượng) và cờ tuân thủ hợp đồng.
- Chấm điểm xếp hạng NCC bằng **Weighted Sum Model (WSM)** thang 0–100 (trọng số cấu hình được trong `/settings`):
  - **Giá:** tỷ lệ tương đối `min_price / price` (tránh lệch điểm đột ngột khi chênh giá nhỏ).
  - **Thời gian giao:** chuẩn hóa Min-Max đảo.
  - **Độ tin cậy:** `on_time_rate × (1 - defect_rate)` cập nhật từ lịch sử giao hàng thực tế (PO / GRN).

### Quản trị hệ thống (`/import`, `/admin/users`, `/settings`)
- **Nạp dữ liệu (`/import`):** nhập CSV tồn kho, bán hàng, báo giá, nhà cung cấp.
- **Quản lý người dùng (`/admin/users`):** khóa/mở tài khoản (`is_active`), đổi vai trò, đặt lại mật khẩu (`ADMIN`).
- **Cài đặt (`/settings`):** tùy chỉnh trọng số chấm điểm, ngưỡng cảnh báo thiếu/dư, quy tắc ưu tiên khẩn cấp, mức xử lý vi phạm hợp đồng (`HARD` / `SOFT`) kèm lịch sử phiên bản cấu hình.

---

## 3. Phân quyền & Bảo mật

| Vai trò | Quyền chính |
|---|---|
| `VIEWER` | Xem sổ cái tồn kho, tồn kho, báo giá, nhà cung cấp, hợp đồng, phiếu PR/PO |
| `PURCHASER` | Gọi Agent lập nháp, gộp SKU, sửa số lượng/hủy phiếu nháp, gửi duyệt, thao tác PO & nhập kho GRN |
| `MANAGER` | Toàn quyền mua hàng (trừ tự duyệt phiếu mình lập/gửi), phê duyệt/từ chối PR, đổi phương án NCC |
| `ADMIN` | Toàn quyền hệ thống, nạp dữ liệu CSV, cấu hình `/settings`, quản trị tài khoản `/admin/users` |

- **Guardrail tầng CSDL (`agent_svc`):** Agent dùng kết nối riêng (`AGENT_DATABASE_URL`) được phân quyền tối thiểu trong `db/permissions.sql` — chỉ đọc dữ liệu phân tích, tạo log chạy/cảnh báo/phiếu nháp; **bị chặn `INSERT/UPDATE/DELETE`** trên `purchase_orders`, `purchase_order_lines`, `goods_receipts`, `request_decisions`, `audit_logs`.

---

## 4. Cấu trúc thư mục

```text
AI-agent/
├── backend/
│   ├── agent/                # Orchestrator, system prompt, tool registry & tools
│   ├── core/                 # Config, DB, security, settings, RAG/compliance, P2P
│   ├── routers/              # FastAPI routers (auth, dashboard, alerts, requests, purchase_orders, contracts, suppliers, imports, settings, system, forecasts, agent)
│   ├── scripts/              # Script sinh dữ liệu/hợp đồng/backfill
│   ├── tests/                # Unit & integration tests
│   └── main.py               # Entrypoint FastAPI + background tasks
├── frontend/
│   └── src/
│       ├── api/              # Axios API clients
│       ├── components/       # Sidebar (+ business-date clock), Badge, ForecastChart, Modal, ...
│       └── pages/            # Dashboard, Inventory, AgentChat, Requests, RequestDetail, PurchaseOrders, PurchaseOrderDetail, Contracts, Suppliers, ImportData, AdminUsers, Settings
├── db/
│   ├── schema.sql            # DDL PostgreSQL 16 + pgvector
│   ├── permissions.sql       # Phân quyền role agent_svc
│   ├── load_to_postgres.py   # Nạp dataset Walmart M5 & dữ liệu mô phỏng
│   └── migrations/           # Các bản migration theo timestamp
├── ml/                       # Feature engineering, LightGBM training & save_forecasts.py
├── ollama/                   # Modelfile tối ưu cho Qwen 2.5 local
├── docs/                     # Tài liệu kiến trúc & ảnh chụp/biểu đồ báo cáo
├── scripts/                  # Script tiện ích & tối ưu GPU
├── docker-compose.yml        # db (pgvector/pg16), backend (FastAPI), frontend (Nginx)
└── .env.example              # Mẫu biến môi trường
```

---

## 5. Cài đặt & Khởi chạy

### Yêu cầu
- [Docker Desktop](https://www.docker.com/products/docker-desktop/) (Docker Compose v2+)
- [Ollama](https://ollama.com/) chạy trên máy host (mặc định `http://host.docker.internal:11434`, model `qwen2.5-3b-fast` & embedding `bge-m3`)

### Bước 1: Thiết lập biến môi trường
```powershell
Copy-Item .env.example .env
# Linux/macOS: cp .env.example .env
```
Cập nhật `DB_PASSWORD`, `JWT_SECRET_KEY`, và (tùy chọn) `AGENT_DATABASE_URL` trong `.env`.

### Bước 2: Build và khởi chạy toàn bộ stack
```bash
docker compose up -d --build
```
- **Frontend:** `http://localhost:3000`
- **Backend API (Swagger):** `http://localhost:8000/docs`
- **PostgreSQL 16 (pgvector):** `localhost:5432`

### Bước 3: Áp dụng phân quyền `agent_svc` & migration (nếu dùng DB có sẵn)
```bash
docker compose exec db psql -U app -d procurement -f /db/permissions.sql
docker compose exec db psql -U app -d procurement -f /db/migrations/2026122001_pr_lines_expected_delivery_date.sql
docker compose exec db psql -U app -d procurement -f /db/migrations/2026122101_phase3_procure_to_pay.sql
```

### Chạy lại dự báo LightGBM (28 ngày, đầy đủ `P10/P50/P90` và `mean`)
```bash
docker exec procurement_backend python -m ml.save_forecasts --mode production --source db --train-until 2016-05-22 --horizon 28
```

### Tài khoản mặc định (dữ liệu mẫu)
- `admin@poc.local` (`ADMIN`)
- `manager@poc.local` (`MANAGER`)
- `purchaser@poc.local` (`PURCHASER`)
- `viewer@poc.local` (`VIEWER`)

---

## 6. Kiểm thử

Chạy unit test nhanh (không cần kết nối DB):
```powershell
$env:PYTHONPATH="."; python -m unittest backend/tests/test_phase1a_fixes.py backend/tests/test_phase1b_fixes.py backend/tests/test_phase2.py backend/tests/test_phase3_p2p.py
```

Chạy bộ test tích hợp trên DB test riêng (`procurement_test_*`):
```bash
bash scripts/make_test_template.sh
pytest -v
```

---

## 7. CI/CD (GitHub Actions)

Workflow tại `.github/workflows/ci.yml`:
1. **CI (`lint-and-test`):** khởi tạo PostgreSQL 16, nạp schema/permissions/seed và chạy pytest.
2. **CD (`build-and-push`):** build và đẩy Docker image lên GHCR.
3. **CD (`deploy`):** triển khai qua `docker-compose.prod.yml` khi cấu hình GitHub Secrets.

---

## Quy tắc SQL (bắt buộc)

- Dùng `%(param)s` cho mọi parameterized query với `psycopg` 3 (không dùng `:param` hay f-string ghép SQL).
- Ký tự `%` trong `LIKE` phải viết `%%` (vd: `WHERE col LIKE '%%abc%%'`).
- Không tái sử dụng cùng một placeholder `%(param)s` ở hai ngữ cảnh kiểu khác nhau (vd vừa gán `VARCHAR` vừa so sánh `text`) để tránh lỗi `AmbiguousParameter` của psycopg 3.

"""API Quản lý Đơn mua hàng (PO), Nhập kho (GRN), Gộp PO cùng NCC và Xuất file PO gửi NCC."""
from __future__ import annotations

import csv
import datetime as dt
import html
import io
import json
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field

from backend.core.business_date import resolve_business_date
from backend.core.database import execute_sql, get_db, text
from backend.core.procure_to_pay import (
    _extract_id,
    _next_code_in_tx,
    _parse_date,
    price_consolidated_supplier_items,
    update_supplier_evaluation_in_tx,
)
from backend.core.security import get_current_user, require_role

router = APIRouter(prefix="/api/purchase-orders", tags=["Purchase Orders"])


class PoActionNotes(BaseModel):
    notes: Optional[str] = Field(None, description="Ghi chú thao tác")


class PoReasonRequired(BaseModel):
    reason: str = Field(..., min_length=1, description="Lý do bắt buộc")


class ReceiveLineInput(BaseModel):
    po_line_id: int
    good_qty: int = Field(0, ge=0)
    damaged_qty: int = Field(0, ge=0)
    notes: Optional[str] = None


class ReceiveGoodsRequest(BaseModel):
    received_date: Optional[str] = Field(None, description="Ngày nhận thực tế YYYY-MM-DD (mặc định ngày nghiệp vụ)")
    notes: Optional[str] = None
    lines: List[ReceiveLineInput]


class ConsolidatePOsRequest(BaseModel):
    po_ids: List[int] = Field(..., min_length=2, description="Danh sách >= 2 PO trạng thái CREATED cùng NCC")
    notes: Optional[str] = None


def _sync_alert_pair_safe(product_id: int, location_id: int) -> None:
    try:
        from backend.routers.alerts import sync_alert_for_pair

        sync_alert_for_pair(product_id, location_id)
    except Exception:
        pass


def _lock_po_or_404(session: Any, po_id: int) -> Dict[str, Any]:
    row = session.execute(
        text("SELECT * FROM purchase_orders WHERE id = %(id)s FOR UPDATE"),
        {"id": po_id},
    ).cursor.fetchone()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Không tìm thấy đơn mua hàng id={po_id}")
    return dict(row)


def _load_po_detail_data(po_id: int) -> Dict[str, Any]:
    po_rows = execute_sql(
        """SELECT po.*, s.code AS supplier_code, s.name AS supplier_name,
                  s.payment_terms_days, s.lead_time_days AS supplier_lead_time_days,
                  pr.code AS request_code
           FROM purchase_orders po
           JOIN suppliers s ON s.id = po.supplier_id
           LEFT JOIN purchase_requests pr ON pr.id = po.request_id
           WHERE po.id = %(id)s""",
        {"id": po_id},
    )
    if not po_rows:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Không tìm thấy đơn mua hàng id={po_id}")
    po = dict(po_rows[0])
    po["currency"] = str(po.get("currency") or "USD").strip()
    po["total_value"] = float(po.get("total_value") or 0)

    lines = execute_sql(
        """SELECT pol.id, pol.po_id, pol.request_id, pol.request_line_id,
                  pol.product_id, p.sku_code, p.name AS product_name, p.unit,
                  pol.location_id, l.code AS store_code, l.name AS store_name,
                  pol.quote_id, pol.ordered_qty, pol.received_good_qty, pol.received_damaged_qty,
                  GREATEST(0, pol.ordered_qty - pol.received_good_qty - pol.received_damaged_qty) AS remaining_qty,
                  pol.unit_price, pol.line_total, pol.expected_date
           FROM purchase_order_lines pol
           JOIN products p ON p.id = pol.product_id
           JOIN locations l ON l.id = pol.location_id
           WHERE pol.po_id = %(id)s
           ORDER BY pol.id ASC""",
        {"id": po_id},
    )
    for l in lines:
        l["unit_price"] = float(l.get("unit_price") or 0)
        l["line_total"] = float(l.get("line_total") or (int(l["ordered_qty"]) * l["unit_price"]))

    receipts = execute_sql(
        """SELECT gr.id, gr.grn_number, gr.po_id, gr.received_date, gr.notes, gr.created_at,
                  u.email AS received_by_email, u.full_name AS received_by_name
           FROM goods_receipts gr
           LEFT JOIN users u ON u.id = gr.received_by
           WHERE gr.po_id = %(id)s
           ORDER BY gr.received_date DESC, gr.id DESC""",
        {"id": po_id},
    )
    if receipts:
        grn_ids = [int(r["id"]) for r in receipts]
        grn_lines = execute_sql(
            """SELECT grl.id, grl.grn_id, grl.po_line_id, grl.product_id, p.sku_code,
                      grl.location_id, l.code AS store_code, grl.good_qty, grl.damaged_qty, grl.notes
               FROM goods_receipt_lines grl
               JOIN products p ON p.id = grl.product_id
               JOIN locations l ON l.id = grl.location_id
               WHERE grl.grn_id = ANY(%(gids)s)
               ORDER BY grl.id ASC""",
            {"gids": grn_ids},
        )
        by_grn: Dict[int, List[Dict[str, Any]]] = {}
        for gl in grn_lines:
            by_grn.setdefault(int(gl["grn_id"]), []).append(gl)
        for r in receipts:
            r["lines"] = by_grn.get(int(r["id"]), [])

    po["lines"] = lines
    po["receipts"] = receipts
    return po


@router.get("", summary="Danh sách đơn mua hàng (PO)")
def list_purchase_orders(
    status_filter: Optional[str] = Query(None, alias="status", description="CREATED, SENT, PARTIAL, RECEIVED, CLOSED, CANCELLED"),
    supplier_id: Optional[int] = Query(None),
    request_id: Optional[int] = Query(None),
    source: Optional[str] = Query(None, description="APP, IMPORT, SIMULATED"),
    q: Optional[str] = Query(None, description="Tìm theo mã PO, mã PR hoặc tên NCC"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    q_like = f"%{q.strip()}%" if q and q.strip() else None
    rows = execute_sql(
        """SELECT po.id, po.po_number, po.request_id, pr.code AS request_code,
                  po.supplier_id, s.code AS supplier_code, s.name AS supplier_name,
                  po.order_date, po.expected_date, po.received_date,
                  po.total_value, po.currency, po.status, po.source, po.notes,
                  po.sent_at, po.closed_at, po.created_at,
                  COALESCE(agg.line_count, 0)::int AS line_count,
                  COALESCE(agg.total_ordered_qty, 0)::int AS total_ordered_qty,
                  COALESCE(agg.total_received_good_qty, 0)::int AS total_received_good_qty,
                  COALESCE(agg.total_received_damaged_qty, 0)::int AS total_received_damaged_qty
           FROM purchase_orders po
           JOIN suppliers s ON s.id = po.supplier_id
           LEFT JOIN purchase_requests pr ON pr.id = po.request_id
           LEFT JOIN (
               SELECT po_id,
                      COUNT(*) AS line_count,
                      SUM(ordered_qty) AS total_ordered_qty,
                      SUM(received_good_qty) AS total_received_good_qty,
                      SUM(received_damaged_qty) AS total_received_damaged_qty
               FROM purchase_order_lines
               GROUP BY po_id
           ) agg ON agg.po_id = po.id
           WHERE (%(st)s::text IS NULL OR po.status = %(st)s)
             AND (%(sid)s::bigint IS NULL OR po.supplier_id = %(sid)s)
             AND (%(rid)s::bigint IS NULL OR po.request_id = %(rid)s)
             AND (%(src)s::text IS NULL OR po.source = %(src)s)
             AND (
                 %(q)s::text IS NULL
                 OR po.po_number ILIKE %(q)s
                 OR COALESCE(pr.code, '') ILIKE %(q)s
                 OR s.name ILIKE %(q)s
                 OR s.code ILIKE %(q)s
             )
           ORDER BY CASE po.status
                        WHEN 'CREATED' THEN 1
                        WHEN 'SENT' THEN 2
                        WHEN 'PARTIAL' THEN 3
                        WHEN 'RECEIVED' THEN 4
                        WHEN 'CLOSED' THEN 5
                        ELSE 6
                    END,
                    po.id DESC
           LIMIT %(limit)s OFFSET %(offset)s""",
        {
            "st": status_filter,
            "sid": supplier_id,
            "rid": request_id,
            "src": source,
            "q": q_like,
            "limit": limit,
            "offset": offset,
        },
    )
    count_rows = execute_sql(
        """SELECT status, COUNT(*)::int AS cnt
           FROM purchase_orders
           WHERE (%(src)s::text IS NULL OR source = %(src)s)
           GROUP BY status""",
        {"src": source},
    )
    counts = {r["status"]: int(r["cnt"]) for r in count_rows}
    try:
        biz_date = resolve_business_date()
    except Exception:
        biz_date = dt.date.today()

    items = []
    for r in rows:
        item = dict(r)
        item["currency"] = str(item.get("currency") or "USD").strip()
        item["total_value"] = float(item.get("total_value") or 0)
        exp_d = _parse_date(item.get("expected_date"))
        item["is_overdue"] = bool(
            exp_d is not None and exp_d < biz_date and item["status"] in ("CREATED", "SENT", "PARTIAL")
        )
        items.append(item)

    return {
        "items": items,
        "counts": counts,
        "total": sum(counts.values()),
        "business_date": biz_date.isoformat(),
    }


@router.post("/consolidate", summary="Gộp nhiều PO trạng thái CREATED cùng NCC thành 1 PO để đạt MOQ & chiết khấu")
def consolidate_purchase_orders(
    body: ConsolidatePOsRequest,
    current_user: Dict[str, Any] = Depends(require_role("PURCHASER", "MANAGER", "ADMIN")),
):
    po_ids = list(dict.fromkeys(int(x) for x in body.po_ids))
    if len(po_ids) < 2:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Cần chọn ít nhất 2 đơn mua hàng (PO) khác nhau để gộp.",
        )

    now = dt.datetime.now(dt.timezone.utc)
    with get_db() as session:
        pos = session.execute(
            text("SELECT * FROM purchase_orders WHERE id = ANY(%(ids)s) ORDER BY id ASC FOR UPDATE"),
            {"ids": po_ids},
        ).cursor.fetchall()
        if len(pos) != len(po_ids):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Một hoặc nhiều PO không tồn tại.")

        non_created = [p["po_number"] for p in pos if p["status"] != "CREATED"]
        if non_created:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Chỉ được gộp các PO ở trạng thái CREATED (không hợp lệ: {', '.join(non_created)}).",
            )

        sup_ids = {int(p["supplier_id"]) for p in pos}
        if len(sup_ids) > 1:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Chỉ có thể gộp các PO thuộc cùng một nhà cung cấp.",
            )
        supplier_id = next(iter(sup_ids))

        sup = session.execute(
            text("SELECT id, code, name, moq, lead_time_days FROM suppliers WHERE id = %(sid)s"),
            {"sid": supplier_id},
        ).cursor.fetchone()
        sup_moq = int((sup or {}).get("moq") or 1)

        raw_lines = session.execute(
            text(
                """SELECT pol.*, sq.base_unit_price, sq.moq AS quote_moq
                   FROM purchase_order_lines pol
                   LEFT JOIN supplier_quotes sq ON sq.id = pol.quote_id
                   WHERE pol.po_id = ANY(%(ids)s)
                   ORDER BY pol.id ASC"""
            ),
            {"ids": po_ids},
        ).cursor.fetchall()
        if not raw_lines:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Các PO được chọn không có dòng hàng hóa để gộp.",
            )

        # Gom các dòng trùng (product_id, location_id)
        merged_map: Dict[tuple[int, int], Dict[str, Any]] = {}
        quote_ids = sorted({int(l["quote_id"]) for l in raw_lines if l.get("quote_id") is not None})
        breaks_by_quote: Dict[int, List[Dict[str, Any]]] = {}
        if quote_ids:
            pb_rows = session.execute(
                text("SELECT quote_id, min_qty, unit_price FROM quote_price_breaks WHERE quote_id = ANY(%(qids)s) ORDER BY min_qty ASC"),
                {"qids": quote_ids},
            ).cursor.fetchall()
            for pb in pb_rows:
                breaks_by_quote.setdefault(int(pb["quote_id"]), []).append(
                    {"min_qty": int(pb["min_qty"]), "unit_price": float(pb["unit_price"])}
                )

        for l in raw_lines:
            key = (int(l["product_id"]), int(l["location_id"]))
            qid = int(l["quote_id"]) if l.get("quote_id") is not None else None
            base_up = float(l["base_unit_price"]) if l.get("base_unit_price") is not None else float(l["unit_price"])
            if key not in merged_map:
                merged_map[key] = {
                    "product_id": key[0],
                    "location_id": key[1],
                    "quote_id": qid,
                    "request_id": l.get("request_id"),
                    "request_line_id": l.get("request_line_id"),
                    "qty": int(l["ordered_qty"]),
                    "base_unit_price": base_up,
                    "quote_moq": int(l.get("quote_moq") or sup_moq),
                    "expected_date": _parse_date(l.get("expected_date")),
                    "price_breaks": breaks_by_quote.get(qid, []) if qid else [],
                }
            else:
                merged_map[key]["qty"] += int(l["ordered_qty"])
                cur_eta = merged_map[key]["expected_date"]
                new_eta = _parse_date(l.get("expected_date"))
                if new_eta and (cur_eta is None or new_eta > cur_eta):
                    merged_map[key]["expected_date"] = new_eta

        order_dates = [_parse_date(p.get("order_date")) for p in pos if _parse_date(p.get("order_date"))]
        order_date = max(order_dates) if order_dates else now.date()
        exp_dates = [_parse_date(p.get("expected_date")) for p in pos if _parse_date(p.get("expected_date"))]
        expected_date = max(exp_dates) if exp_dates else (order_date + dt.timedelta(days=7))
        currency = str(pos[0].get("currency") or "USD").strip() or "USD"

        priced = price_consolidated_supplier_items(
            session=session,
            supplier_id=supplier_id,
            supplier_moq=sup_moq,
            items=list(merged_map.values()),
            as_of=order_date,
        )

        old_total = round(sum(float(p.get("total_value") or 0) for p in pos), 2)
        new_total = min(old_total, priced["consolidated_total"]) if old_total > 0 else priced["consolidated_total"]
        savings = round(max(0.0, old_total - priced["consolidated_total"]), 2)
        old_numbers = [p["po_number"] for p in pos]

        po_number = _next_code_in_tx(session, "purchase_orders", "po_number", f"PO-{order_date:%Y%m%d}-")
        note_txt = (
            body.notes.strip()
            if body.notes and body.notes.strip()
            else f"Gộp từ {', '.join(old_numbers)} ({len(priced['lines'])} SKU, tổng {priced['combined_qty']} đv)"
        )

        ins_po = session.execute(
            text(
                """INSERT INTO purchase_orders (
                       po_number, request_id, supplier_id, order_date, expected_date,
                       total_value, currency, status, source, notes, created_by, created_at, updated_at
                   ) VALUES (
                       %(po_no)s, NULL, %(sid)s, %(odate)s, %(edate)s,
                       %(tot)s, %(curr)s, 'CREATED', 'APP', %(notes)s, %(uid)s, %(now)s, %(now)s
                   ) RETURNING id"""
            ),
            {
                "po_no": po_number,
                "sid": supplier_id,
                "odate": order_date,
                "edate": expected_date,
                "tot": priced["consolidated_total"],
                "curr": currency,
                "notes": note_txt,
                "uid": current_user["id"],
                "now": now,
            },
        )
        new_po_id = _extract_id(ins_po, default_id=1)

        # Tổng on_order không đổi vì số lượng SKU của các PO cũ chuyển nguyên vẹn sang PO gộp
        for l in priced["lines"]:
            session.execute(
                text(
                    """INSERT INTO purchase_order_lines (
                           po_id, request_id, request_line_id, product_id, location_id, quote_id,
                           ordered_qty, received_good_qty, received_damaged_qty, unit_price, expected_date, created_at
                       ) VALUES (
                           %(po_id)s, %(rid)s, %(rlid)s, %(pid)s, %(lid)s, %(qid)s,
                           %(qty)s, 0, 0, %(up)s, %(edate)s, %(now)s
                       )"""
                ),
                {
                    "po_id": new_po_id,
                    "rid": l.get("request_id"),
                    "rlid": l.get("request_line_id"),
                    "pid": l["product_id"],
                    "lid": l["location_id"],
                    "qid": l.get("quote_id"),
                    "qty": l["qty"],
                    "up": l["unit_price"],
                    "edate": l.get("expected_date") or expected_date,
                    "now": now,
                },
            )

        session.execute(
            text(
                """UPDATE purchase_orders
                   SET status = 'CANCELLED',
                       notes = CONCAT(COALESCE(notes, ''), CASE WHEN COALESCE(notes, '') = '' THEN '' ELSE ' · ' END, %(note)s),
                       updated_at = %(now)s
                   WHERE id = ANY(%(ids)s)"""
            ),
            {"note": f"Đã gộp vào {po_number}", "now": now, "ids": po_ids},
        )
        session.execute(
            text(
                """INSERT INTO audit_logs (actor_type, actor_id, action, entity, entity_id, after_data, created_at)
                   VALUES ('USER', %(uid)s, 'CONSOLIDATE_PO', 'purchase_orders', %(po_id)s, %(after)s::jsonb, %(now)s)"""
            ),
            {
                "uid": current_user["id"],
                "po_id": new_po_id,
                "after": json.dumps(
                    {
                        "po_number": po_number,
                        "merged_po_ids": po_ids,
                        "merged_po_numbers": old_numbers,
                        "old_total": old_total,
                        "new_total": priced["consolidated_total"],
                        "savings_amount": savings,
                    },
                    ensure_ascii=False,
                ),
                "now": now,
            },
        )

    return {
        "id": new_po_id,
        "po_number": po_number,
        "status": "CREATED",
        "supplier_id": supplier_id,
        "currency": currency,
        "merged_po_numbers": old_numbers,
        "line_count": len(priced["lines"]),
        "combined_qty": priced["combined_qty"],
        "moq_met": priced["moq_met"],
        "old_total": old_total,
        "total_value": priced["consolidated_total"],
        "savings_amount": savings,
        "unlocked_discount_pct": priced["unlocked_discount_pct"],
    }


@router.get("/{id}", summary="Chi tiết đơn mua hàng (PO) kèm dòng hàng và lịch sử nhập kho (GRN)")
def get_purchase_order_detail(
    id: int,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    return _load_po_detail_data(id)


@router.post("/{id}/send", summary="Đánh dấu đã gửi PO cho nhà cung cấp (CREATED -> SENT)")
def send_purchase_order(
    id: int,
    body: PoActionNotes = PoActionNotes(),
    current_user: Dict[str, Any] = Depends(require_role("PURCHASER", "MANAGER", "ADMIN")),
):
    now = dt.datetime.now(dt.timezone.utc)
    with get_db() as session:
        po = _lock_po_or_404(session, id)
        if po["status"] != "CREATED":
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Chỉ PO ở trạng thái CREATED mới có thể gửi NCC (hiện tại: {po['status']}).",
            )
        session.execute(
            text(
                """UPDATE purchase_orders
                   SET status = 'SENT',
                       sent_at = %(now)s,
                       notes = COALESCE(%(notes)s, notes),
                       updated_at = %(now)s
                   WHERE id = %(id)s"""
            ),
            {"now": now, "notes": body.notes.strip() if body.notes and body.notes.strip() else None, "id": id},
        )
        session.execute(
            text(
                """INSERT INTO audit_logs (actor_type, actor_id, action, entity, entity_id, after_data, created_at)
                   VALUES ('USER', %(uid)s, 'SEND_PO', 'purchase_orders', %(id)s, %(after)s::jsonb, %(now)s)"""
            ),
            {
                "uid": current_user["id"],
                "id": id,
                "after": json.dumps({"po_number": po["po_number"], "status": "SENT"}, ensure_ascii=False),
                "now": now,
            },
        )
    return {"id": po["id"], "po_number": po["po_number"], "status": "SENT", "sent_at": now}


@router.post("/{id}/receive", summary="Xác nhận nhập kho (GRN): cập nhật on_hand, on_order và supplier_evaluations")
def receive_purchase_order(
    id: int,
    body: ReceiveGoodsRequest,
    current_user: Dict[str, Any] = Depends(require_role("PURCHASER", "MANAGER", "ADMIN")),
):
    if not body.lines:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Cần nhập số lượng nhận cho ít nhất một dòng hàng.",
        )

    now = dt.datetime.now(dt.timezone.utc)
    recv_date = _parse_date(body.received_date)
    if recv_date is None:
        try:
            recv_date = resolve_business_date()
        except Exception:
            recv_date = now.date()

    with get_db() as session:
        po = _lock_po_or_404(session, id)
        if po["status"] not in ("CREATED", "SENT", "PARTIAL"):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Không thể nhập kho cho PO ở trạng thái {po['status']}.",
            )

        po_lines = session.execute(
            text("SELECT * FROM purchase_order_lines WHERE po_id = %(id)s ORDER BY id ASC FOR UPDATE"),
            {"id": id},
        ).cursor.fetchall()
        if not po_lines:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Đơn mua hàng chưa có dòng hàng hóa để nhập kho.",
            )
        lines_by_id = {int(l["id"]): dict(l) for l in po_lines}

        valid_entries: List[Dict[str, Any]] = []
        for entry in body.lines:
            if entry.good_qty == 0 and entry.damaged_qty == 0:
                continue
            pol = lines_by_id.get(int(entry.po_line_id))
            if not pol:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Không tìm thấy dòng PO #{entry.po_line_id} trong đơn {po['po_number']}.",
                )
            remaining = int(pol["ordered_qty"]) - int(pol.get("received_good_qty") or 0) - int(pol.get("received_damaged_qty") or 0)
            arrived = int(entry.good_qty) + int(entry.damaged_qty)
            if arrived > remaining:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=(
                        f"Dòng PO #{entry.po_line_id} chỉ còn {remaining} đv chưa nhận, "
                        f"không thể nhập {arrived} đv (tốt {entry.good_qty} + lỗi {entry.damaged_qty})."
                    ),
                )
            valid_entries.append({"pol": pol, "input": entry, "arrived": arrived})

        if not valid_entries:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Tổng số lượng nhập (hàng tốt + hàng lỗi) phải lớn hơn 0.",
            )

        grn_number = _next_code_in_tx(session, "goods_receipts", "grn_number", f"GRN-{recv_date:%Y%m%d}-")
        grn_ins = session.execute(
            text(
                """INSERT INTO goods_receipts (grn_number, po_id, received_date, received_by, notes, created_at)
                   VALUES (%(grn)s, %(po_id)s, %(rdate)s, %(uid)s, %(notes)s, %(now)s)
                   RETURNING id"""
            ),
            {
                "grn": grn_number,
                "po_id": id,
                "rdate": recv_date,
                "uid": current_user["id"],
                "notes": body.notes.strip() if body.notes and body.notes.strip() else None,
                "now": now,
            },
        )
        grn_id = _extract_id(grn_ins, default_id=1)

        total_good_in = 0
        total_damaged_in = 0
        for item in valid_entries:
            pol = item["pol"]
            inp: ReceiveLineInput = item["input"]
            arrived = item["arrived"]
            pid = int(pol["product_id"])
            lid = int(pol["location_id"])

            session.execute(
                text(
                    """INSERT INTO goods_receipt_lines (grn_id, po_line_id, product_id, location_id, good_qty, damaged_qty, notes)
                       VALUES (%(gid)s, %(plid)s, %(pid)s, %(lid)s, %(gq)s, %(dq)s, %(notes)s)"""
                ),
                {
                    "gid": grn_id,
                    "plid": int(pol["id"]),
                    "pid": pid,
                    "lid": lid,
                    "gq": int(inp.good_qty),
                    "dq": int(inp.damaged_qty),
                    "notes": inp.notes.strip() if inp.notes and inp.notes.strip() else None,
                },
            )
            session.execute(
                text(
                    """UPDATE purchase_order_lines
                       SET received_good_qty = received_good_qty + %(gq)s,
                           received_damaged_qty = received_damaged_qty + %(dq)s
                       WHERE id = %(plid)s"""
                ),
                {"gq": int(inp.good_qty), "dq": int(inp.damaged_qty), "plid": int(pol["id"])},
            )
            session.execute(
                text(
                    """INSERT INTO inventory_levels (product_id, location_id, on_hand, on_order, updated_at)
                       VALUES (%(pid)s, %(lid)s, %(gq)s, 0, %(now)s)
                       ON CONFLICT (product_id, location_id) DO UPDATE
                       SET on_hand = inventory_levels.on_hand + %(gq)s,
                           on_order = GREATEST(0, inventory_levels.on_order - %(arrived)s),
                           updated_at = %(now)s"""
                ),
                {"pid": pid, "lid": lid, "gq": int(inp.good_qty), "arrived": arrived, "now": now},
            )

            pol["received_good_qty"] = int(pol.get("received_good_qty") or 0) + int(inp.good_qty)
            pol["received_damaged_qty"] = int(pol.get("received_damaged_qty") or 0) + int(inp.damaged_qty)
            total_good_in += int(inp.good_qty)
            total_damaged_in += int(inp.damaged_qty)

        all_fulfilled = all(
            (int(l.get("received_good_qty") or 0) + int(l.get("received_damaged_qty") or 0)) >= int(l["ordered_qty"])
            for l in lines_by_id.values()
        )
        new_status = "RECEIVED" if all_fulfilled else "PARTIAL"
        new_recv_date = recv_date if new_status == "RECEIVED" else po.get("received_date")
        session.execute(
            text(
                """UPDATE purchase_orders
                   SET status = %(st)s,
                       received_date = %(rdate)s,
                       updated_at = %(now)s
                   WHERE id = %(id)s"""
            ),
            {"st": new_status, "rdate": new_recv_date, "now": now, "id": id},
        )

        sup_eval = update_supplier_evaluation_in_tx(
            session=session,
            supplier_id=int(po["supplier_id"]),
            received_date=recv_date,
            now=now,
        )

        session.execute(
            text(
                """INSERT INTO audit_logs (actor_type, actor_id, action, entity, entity_id, after_data, created_at)
                   VALUES ('USER', %(uid)s, 'RECEIVE_GRN', 'purchase_orders', %(id)s, %(after)s::jsonb, %(now)s)"""
            ),
            {
                "uid": current_user["id"],
                "id": id,
                "after": json.dumps(
                    {
                        "grn_number": grn_number,
                        "po_number": po["po_number"],
                        "status": new_status,
                        "received_date": recv_date.isoformat(),
                        "good_qty": total_good_in,
                        "damaged_qty": total_damaged_in,
                        "supplier_evaluation": sup_eval,
                    },
                    ensure_ascii=False,
                ),
                "now": now,
            },
        )

    affected_pairs = {(int(item["pol"]["product_id"]), int(item["pol"]["location_id"])) for item in valid_entries}
    for pid, lid in affected_pairs:
        _sync_alert_pair_safe(pid, lid)

    return {
        "grn_id": grn_id,
        "grn_number": grn_number,
        "po_id": po["id"],
        "po_number": po["po_number"],
        "status": new_status,
        "received_date": recv_date.isoformat(),
        "total_good_qty": total_good_in,
        "total_damaged_qty": total_damaged_in,
        "supplier_evaluation": sup_eval,
    }


@router.post("/{id}/close", summary="Đóng đơn mua hàng (RECEIVED hoặc PARTIAL -> CLOSED)")
def close_purchase_order(
    id: int,
    body: PoActionNotes = PoActionNotes(),
    current_user: Dict[str, Any] = Depends(require_role("PURCHASER", "MANAGER", "ADMIN")),
):
    now = dt.datetime.now(dt.timezone.utc)
    with get_db() as session:
        po = _lock_po_or_404(session, id)
        if po["status"] not in ("RECEIVED", "PARTIAL"):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Chỉ PO ở trạng thái RECEIVED hoặc PARTIAL mới có thể đóng (hiện tại: {po['status']}).",
            )
        if po["status"] == "PARTIAL" and not (body.notes and body.notes.strip()):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Cần nhập lý do khi đóng sớm đơn đang nhận một phần (PARTIAL).",
            )

        # Giải phóng phần on_order còn dư nếu đóng sớm PO ở trạng thái PARTIAL
        released_pairs: set[tuple[int, int]] = set()
        if po["status"] == "PARTIAL":
            rem_lines = session.execute(
                text(
                    """SELECT product_id, location_id,
                              GREATEST(0, ordered_qty - received_good_qty - received_damaged_qty) AS rem_qty
                       FROM purchase_order_lines
                       WHERE po_id = %(id)s"""
                ),
                {"id": id},
            ).cursor.fetchall()
            for rl in rem_lines:
                rem = int(rl.get("rem_qty") or 0)
                if rem > 0:
                    session.execute(
                        text(
                            """UPDATE inventory_levels
                               SET on_order = GREATEST(0, on_order - %(rem)s), updated_at = %(now)s
                               WHERE product_id = %(pid)s AND location_id = %(lid)s"""
                        ),
                        {"rem": rem, "now": now, "pid": int(rl["product_id"]), "lid": int(rl["location_id"])},
                    )
                    released_pairs.add((int(rl["product_id"]), int(rl["location_id"])))

        session.execute(
            text(
                """UPDATE purchase_orders
                   SET status = 'CLOSED', closed_at = %(now)s,
                       notes = COALESCE(%(notes)s, notes), updated_at = %(now)s
                   WHERE id = %(id)s"""
            ),
            {"now": now, "notes": body.notes.strip() if body.notes and body.notes.strip() else None, "id": id},
        )
    for pid, lid in released_pairs:
        _sync_alert_pair_safe(pid, lid)
    return {"id": po["id"], "po_number": po["po_number"], "status": "CLOSED", "closed_at": now}


@router.post("/{id}/cancel", summary="Hủy đơn mua hàng chưa nhập kho (CREATED / SENT -> CANCELLED)")
def cancel_purchase_order(
    id: int,
    body: PoReasonRequired,
    current_user: Dict[str, Any] = Depends(require_role("MANAGER", "ADMIN")),
):
    reason = body.reason.strip()
    if not reason:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Lý do hủy PO không được để trống.")

    now = dt.datetime.now(dt.timezone.utc)
    with get_db() as session:
        po = _lock_po_or_404(session, id)
        if po["status"] not in ("CREATED", "SENT"):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Không thể hủy PO ở trạng thái {po['status']} (đã có nhập kho hoặc đã kết thúc).",
            )

        po_lines = session.execute(
            text("SELECT product_id, location_id, ordered_qty FROM purchase_order_lines WHERE po_id = %(id)s"),
            {"id": id},
        ).cursor.fetchall()
        for l in po_lines:
            session.execute(
                text(
                    """UPDATE inventory_levels
                       SET on_order = GREATEST(0, on_order - %(qty)s), updated_at = %(now)s
                       WHERE product_id = %(pid)s AND location_id = %(lid)s"""
                ),
                {"qty": int(l["ordered_qty"]), "now": now, "pid": int(l["product_id"]), "lid": int(l["location_id"])},
            )

        session.execute(
            text(
                """UPDATE purchase_orders
                   SET status = 'CANCELLED', notes = %(reason)s, updated_at = %(now)s
                   WHERE id = %(id)s"""
            ),
            {"reason": reason, "now": now, "id": id},
        )
        cancelled_pairs = {(int(l["product_id"]), int(l["location_id"])) for l in po_lines}
        session.execute(
            text(
                """INSERT INTO audit_logs (actor_type, actor_id, action, entity, entity_id, after_data, created_at)
                   VALUES ('USER', %(uid)s, 'CANCEL_PO', 'purchase_orders', %(id)s, %(after)s::jsonb, %(now)s)"""
            ),
            {
                "uid": current_user["id"],
                "id": id,
                "after": json.dumps({"po_number": po["po_number"], "reason": reason}, ensure_ascii=False),
                "now": now,
            },
        )
    for pid, lid in cancelled_pairs:
        _sync_alert_pair_safe(pid, lid)
    return {"id": po["id"], "po_number": po["po_number"], "status": "CANCELLED"}


@router.get("/{id}/export", summary="Xuất file PO gửi nhà cung cấp (format=csv hoặc format=html)")
def export_purchase_order(
    id: int,
    format: str = Query("csv", pattern="^(csv|html)$"),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    po = _load_po_detail_data(id)
    po_no = po["po_number"]
    curr = po["currency"]

    if format == "csv":
        buf = io.StringIO()
        buf.write("\ufeff")
        writer = csv.writer(buf)
        writer.writerow(["PO Number", "Supplier Code", "Supplier Name", "Order Date", "Expected Date", "Status", "Currency"])
        writer.writerow([
            po_no,
            po.get("supplier_code", ""),
            po.get("supplier_name", ""),
            str(po.get("order_date") or "")[:10],
            str(po.get("expected_date") or "")[:10],
            po["status"],
            curr,
        ])
        writer.writerow([])
        writer.writerow(["SKU", "Product Name", "Store", "Ordered Qty", "Unit", "Unit Price", "Line Total", "Expected Date"])
        for l in po["lines"]:
            writer.writerow([
                l["sku_code"],
                l.get("product_name", ""),
                l["store_code"],
                l["ordered_qty"],
                l.get("unit", "pcs"),
                f"{l['unit_price']:.2f}",
                f"{l['line_total']:.2f}",
                str(l.get("expected_date") or "")[:10],
            ])
        writer.writerow([])
        writer.writerow(["", "", "", "", "", "TOTAL", f"{po['total_value']:.2f}", curr])

        return Response(
            content=buf.getvalue().encode("utf-8"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{po_no}.csv"'},
        )

    rows_html = "\n".join(
        f"""<tr>
            <td>{idx}</td>
            <td><strong>{html.escape(str(l['sku_code']))}</strong></td>
            <td>{html.escape(str(l.get('product_name') or ''))}</td>
            <td>{html.escape(str(l['store_code']))}</td>
            <td style="text-align:right">{int(l['ordered_qty'])} {html.escape(str(l.get('unit') or 'pcs'))}</td>
            <td style="text-align:right">{l['unit_price']:,.2f} {html.escape(curr)}</td>
            <td style="text-align:right"><strong>{l['line_total']:,.2f} {html.escape(curr)}</strong></td>
            <td>{html.escape(str(l.get('expected_date') or '')[:10])}</td>
        </tr>"""
        for idx, l in enumerate(po["lines"], start=1)
    )
    doc_html = f"""<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="utf-8" />
<title>Đơn mua hàng {html.escape(po_no)}</title>
<style>
  body {{ font-family: Arial, sans-serif; color: #1a1a1a; margin: 32px; }}
  h1 {{ margin: 0 0 4px 0; font-size: 22px; }}
  .meta {{ display: flex; justify-content: space-between; margin: 16px 0 24px 0; border-top: 2px solid #111; border-bottom: 1px solid #ccc; padding: 12px 0; font-size: 13px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ border: 1px solid #d4d4d4; padding: 8px 10px; text-align: left; }}
  th {{ background: #f3f4f6; }}
  .total {{ margin-top: 16px; text-align: right; font-size: 16px; font-weight: bold; }}
  .sign {{ display: flex; justify-content: space-between; margin-top: 48px; font-size: 13px; }}
  @media print {{ .no-print {{ display: none; }} }}
</style>
</head>
<body>
  <div style="display:flex; justify-content:space-between; align-items:center;">
    <div>
      <h1>ĐƠN ĐẶT MUA HÀNG (PURCHASE ORDER)</h1>
      <div style="color:#555; font-size:13px;">Mã đơn: <strong>{html.escape(po_no)}</strong> · Trạng thái: <strong>{html.escape(po['status'])}</strong></div>
    </div>
    <button class="no-print" onclick="window.print()" style="padding:8px 14px; cursor:pointer;">In / Lưu PDF</button>
  </div>
  <div class="meta">
    <div>
      <div><strong>Nhà cung cấp:</strong> {html.escape(str(po.get('supplier_name') or ''))} ({html.escape(str(po.get('supplier_code') or ''))})</div>
      <div><strong>Điều khoản thanh toán:</strong> Net {int(po.get('payment_terms_days') or 30)} ngày</div>
      <div><strong>Phiếu đề xuất gốc:</strong> {html.escape(str(po.get('request_code') or 'Đơn gộp'))}</div>
    </div>
    <div style="text-align:right;">
      <div><strong>Ngày đặt hàng:</strong> {html.escape(str(po.get('order_date') or '')[:10])}</div>
      <div><strong>Ngày giao dự kiến:</strong> {html.escape(str(po.get('expected_date') or '')[:10])}</div>
      <div><strong>Tiền tệ:</strong> {html.escape(curr)}</div>
    </div>
  </div>
  <table>
    <thead>
      <tr>
        <th>#</th><th>SKU</th><th>Tên sản phẩm</th><th>Kho nhận</th>
        <th style="text-align:right">Số lượng</th><th style="text-align:right">Đơn giá</th>
        <th style="text-align:right">Thành tiền</th><th>Ngày giao dự kiến</th>
      </tr>
    </thead>
    <tbody>{rows_html}</tbody>
  </table>
  <div class="total">TỔNG GIÁ TRỊ ĐƠN HÀNG: {po['total_value']:,.2f} {html.escape(curr)}</div>
  <div style="margin-top:12px; font-size:12px; color:#555;">Ghi chú: {html.escape(str(po.get('notes') or '—'))}</div>
  <div class="sign">
    <div><strong>Người lập đơn</strong><br/><br/><br/>(Ký, ghi rõ họ tên)</div>
    <div><strong>Quản lý phê duyệt</strong><br/><br/><br/>(Ký, đóng dấu)</div>
    <div><strong>Xác nhận nhà cung cấp</strong><br/><br/><br/>(Ký, đóng dấu)</div>
  </div>
</body>
</html>"""
    return Response(content=doc_html.encode("utf-8"), media_type="text/html; charset=utf-8")

"""Core Procure-to-Pay (Giai đoạn 3): PR -> PO -> Nhập kho (GRN), cập nhật tồn kho & NCC, và Gộp đơn Multi-SKU."""
from __future__ import annotations

import datetime as dt
import json
import logging
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException, status

from backend.core.business_date import resolve_business_date
from backend.core.contract_terms import get_supplier_effective_terms
from backend.core.database import execute_sql, get_db, text
from backend.core.p2p_schema import ensure_p2p_schema
from backend.core.settings import get_current_settings_version, get_scoring_weights

logger = logging.getLogger("procurement_backend")


def _parse_date(val: Any, fallback: Optional[dt.date] = None) -> Optional[dt.date]:
    if val is None:
        return fallback
    if isinstance(val, dt.datetime):
        return val.date()
    if isinstance(val, dt.date):
        return val
    s = str(val).strip()[:10]
    if not s:
        return fallback
    try:
        return dt.date.fromisoformat(s)
    except ValueError:
        return fallback


def _extract_id(res: Any, default_id: int = 1) -> int:
    """Trích xuất ID an toàn từ kết quả RETURNING id cho cả psycopg thực và FakeResult trong unit test."""
    if res is None:
        return default_id
    if hasattr(res, "cursor") and res.cursor is not None:
        row = res.cursor.fetchone()
        if isinstance(row, dict) and "id" in row:
            return int(row["id"])
        if isinstance(row, (list, tuple)) and row:
            return int(row[0])
    row = res.fetchone() if hasattr(res, "fetchone") else None
    if isinstance(row, dict) and "id" in row:
        return int(row["id"])
    if isinstance(row, (list, tuple)) and row:
        return int(row[0])
    return default_id


def _next_code_in_tx(session: Any, table: str, column: str, prefix: str) -> str:
    """Sinh mã tuần tự an toàn trong transaction (VD: PO-20160522-0001, GRN-20160522-0001)."""
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(%(lock_key)s))"),
        {"lock_key": f"{table}:{prefix}"},
    )
    start_idx = len(prefix) + 1
    row = session.execute(
        text(
            f"""SELECT COALESCE(MAX(CAST(SUBSTRING({column} FROM %(idx)s) AS INTEGER)), 0) AS max_seq
                FROM {table}
                WHERE {column} LIKE %(prefix)s
                  AND SUBSTRING({column} FROM %(idx)s) ~ '^[0-9]+$'"""
        ),
        {"idx": start_idx, "prefix": f"{prefix}%"},
    ).cursor.fetchone()
    max_seq = 0
    if isinstance(row, dict):
        max_seq = int(row.get("max_seq") or 0)
    elif isinstance(row, (list, tuple)) and row:
        max_seq = int(row[0] or 0)
    return f"{prefix}{max_seq + 1:04d}"


def select_winning_pr_lines(
    pr_lines: List[Dict[str, Any]],
    selected_option: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """
    Chọn dòng thắng cuộc cho từng cặp (product_id, location_id) trên phiếu PR:
      - Với PR 1 SKU (3 dòng phương án CHEAPEST/FASTEST/BALANCED): lấy 1 dòng đang chọn (is_selected > supplier khớp selected_option > is_recommended > dòng đầu).
      - Với PR gộp nhiều SKU: lấy dòng đang chọn của mỗi cặp (product_id, location_id).
    """
    if not pr_lines:
        return []

    by_pair: Dict[Tuple[int, int], List[Dict[str, Any]]] = {}
    for line in pr_lines:
        if line.get("product_id") is None or line.get("supplier_id") is None:
            continue
        key = (int(line["product_id"]), int(line.get("location_id") or 1))
        by_pair.setdefault(key, []).append(line)

    sel_opt_sup_id = int(selected_option["supplier_id"]) if selected_option and selected_option.get("supplier_id") is not None else None
    winners: List[Dict[str, Any]] = []

    for _, group in by_pair.items():
        chosen = next((l for l in group if bool(l.get("is_selected"))), None)
        if chosen is None and sel_opt_sup_id is not None:
            chosen = next((l for l in group if int(l["supplier_id"]) == sel_opt_sup_id), None)
        if chosen is None:
            chosen = next((l for l in group if bool(l.get("is_recommended"))), None)
        if chosen is None:
            chosen = group[0]
        winners.append(dict(chosen))

    # Nếu PR đơn lẻ có ảnh chụp purchase_request_options đang chọn, đồng bộ đơn giá sau chiết khấu và ETA
    if len(winners) == 1 and selected_option is not None:
        w = winners[0]
        if sel_opt_sup_id is not None:
            w["supplier_id"] = sel_opt_sup_id
        net_up = selected_option.get("net_unit_price")
        up = net_up if net_up is not None else selected_option.get("unit_price")
        if up is not None:
            w["unit_price"] = round(float(up), 2)
        if selected_option.get("qty") is not None:
            w["qty"] = int(selected_option["qty"])
        if selected_option.get("eta_date") is not None:
            w["expected_delivery_date"] = selected_option["eta_date"]
        if selected_option.get("total_after_discount") is not None:
            w["_override_po_total"] = round(float(selected_option["total_after_discount"]), 2)

    return winners


def create_pos_from_approved_pr_in_tx(
    session: Any,
    req: Dict[str, Any],
    actor_id: int,
    now: Optional[dt.datetime] = None,
) -> List[Dict[str, Any]]:
    """
    Khi Manager duyệt PR -> tự động sinh purchase_orders + purchase_order_lines (status='CREATED'),
    cộng ordered_qty vào inventory_levels.on_order trong cùng transaction.
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    req_id = int(req["id"])

    existing_po = session.execute(
        text(
            """SELECT id, po_number, supplier_id, status, total_value, currency, expected_date
               FROM purchase_orders
               WHERE request_id = %(rid)s AND status <> 'CANCELLED'
               ORDER BY id ASC"""
        ),
        {"rid": req_id},
    ).cursor.fetchall()
    if existing_po:
        return [
            {
                "id": int(p["id"]),
                "po_number": p["po_number"],
                "supplier_id": int(p["supplier_id"]),
                "status": p["status"],
                "total_value": float(p["total_value"] or 0),
                "currency": str(p.get("currency") or req.get("currency") or "USD").strip(),
                "expected_date": str(p["expected_date"])[:10] if p.get("expected_date") else None,
            }
            for p in existing_po
        ]

    pr_lines = session.execute(
        text(
            """SELECT id, product_id, location_id, supplier_id, quote_id, option_type,
                      qty, unit_price, needed_by_date,
                      (to_jsonb(purchase_request_lines)->>'expected_delivery_date') AS expected_delivery_date,
                      is_selected, is_recommended
               FROM purchase_request_lines
               WHERE request_id = %(rid)s
               ORDER BY id ASC"""
        ),
        {"rid": req_id},
    ).cursor.fetchall()
    if not pr_lines:
        return []

    sel_opt = session.execute(
        text(
            """SELECT id, supplier_id, unit_price, net_unit_price, qty, eta_date, total_after_discount
               FROM purchase_request_options
               WHERE purchase_request_id = %(rid)s AND is_selected = TRUE
               LIMIT 1"""
        ),
        {"rid": req_id},
    ).cursor.fetchone()

    winners = select_winning_pr_lines(pr_lines, sel_opt)
    if not winners:
        return []

    order_date = _parse_date(req.get("business_date")) or now.date()

    currency = str(req.get("currency") or "USD").strip() or "USD"

    by_supplier: Dict[int, List[Dict[str, Any]]] = {}
    for w in winners:
        by_supplier.setdefault(int(w["supplier_id"]), []).append(w)

    created_pos: List[Dict[str, Any]] = []
    for sup_id, sup_lines in by_supplier.items():
        prefix = f"PO-{order_date:%Y%m%d}-"
        po_number = _next_code_in_tx(session, "purchase_orders", "po_number", prefix)

        eta_dates = [
            d
            for d in (
                _parse_date(l.get("expected_delivery_date")) or _parse_date(l.get("needed_by_date"))
                for l in sup_lines
            )
            if d is not None
        ]
        expected_date = max(eta_dates) if eta_dates else (order_date + dt.timedelta(days=7))

        if len(sup_lines) == 1 and sup_lines[0].get("_override_po_total") is not None:
            po_total = round(float(sup_lines[0]["_override_po_total"]), 2)
        else:
            po_total = round(sum(int(l["qty"]) * float(l["unit_price"]) for l in sup_lines), 2)

        po_ins = session.execute(
            text(
                """INSERT INTO purchase_orders (
                       po_number, request_id, supplier_id, order_date, expected_date,
                       total_value, currency, status, source, notes, created_by, created_at, updated_at
                   ) VALUES (
                       %(po_no)s, %(rid)s, %(sid)s, %(odate)s, %(edate)s,
                       %(tot)s, %(curr)s, 'CREATED', 'APP', %(notes)s, %(uid)s, %(now)s, %(now)s
                   ) RETURNING id"""
            ),
            {
                "po_no": po_number,
                "rid": req_id,
                "sid": sup_id,
                "odate": order_date,
                "edate": expected_date,
                "tot": po_total,
                "curr": currency,
                "notes": f"Tự động sinh từ phiếu đề xuất {req.get('code') or req_id}",
                "uid": actor_id,
                "now": now,
            },
        )
        po_id = _extract_id(po_ins, default_id=1)

        for l in sup_lines:
            l_qty = int(l["qty"])
            l_up = round(float(l["unit_price"]), 2)
            l_loc_id = int(l.get("location_id") or 1)
            l_eta = _parse_date(l.get("expected_delivery_date")) or _parse_date(l.get("needed_by_date")) or expected_date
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
                    "po_id": po_id,
                    "rid": req_id,
                    "rlid": l.get("id"),
                    "pid": int(l["product_id"]),
                    "lid": l_loc_id,
                    "qid": l.get("quote_id"),
                    "qty": l_qty,
                    "up": l_up,
                    "edate": l_eta,
                    "now": now,
                },
            )
            session.execute(
                text(
                    """INSERT INTO inventory_levels (product_id, location_id, on_hand, on_order, updated_at)
                       VALUES (%(pid)s, %(lid)s, 0, %(qty)s, %(now)s)
                       ON CONFLICT (product_id, location_id) DO UPDATE
                       SET on_order = inventory_levels.on_order + %(qty)s,
                           updated_at = %(now)s"""
                ),
                {
                    "pid": int(l["product_id"]),
                    "lid": l_loc_id,
                    "qty": l_qty,
                    "now": now,
                },
            )

        session.execute(
            text(
                """INSERT INTO audit_logs (actor_type, actor_id, action, entity, entity_id, after_data, created_at)
                   VALUES ('USER', %(uid)s, 'CREATE_PO_FROM_PR', 'purchase_orders', %(po_id)s, %(after)s::jsonb, %(now)s)"""
            ),
            {
                "uid": actor_id,
                "po_id": po_id,
                "after": json.dumps(
                    {
                        "po_number": po_number,
                        "request_id": req_id,
                        "request_code": req.get("code"),
                        "supplier_id": sup_id,
                        "total_value": po_total,
                        "currency": currency,
                        "lines_count": len(sup_lines),
                    },
                    ensure_ascii=False,
                ),
                "now": now,
            },
        )

        created_pos.append(
            {
                "id": po_id,
                "po_number": po_number,
                "supplier_id": sup_id,
                "status": "CREATED",
                "total_value": po_total,
                "currency": currency,
                "expected_date": expected_date.isoformat() if expected_date else None,
                "line_count": len(sup_lines),
            }
        )

    return created_pos


def update_supplier_evaluation_in_tx(
    session: Any,
    supplier_id: int,
    received_date: dt.date,
    now: Optional[dt.datetime] = None,
) -> Dict[str, Any]:
    """
    Tính toán lại on_time_rate, defect_rate, avg_lead_time, total_score từ lịch sử nhận hàng thực tế
    và ghi bản ghi mới vào supplier_evaluations.
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    sup_row = session.execute(
        text("SELECT id, lead_time_days FROM suppliers WHERE id = %(sid)s"),
        {"sid": supplier_id},
    ).cursor.fetchone()
    promised_lt = float(sup_row["lead_time_days"]) if sup_row and sup_row.get("lead_time_days") is not None else 7.0

    prev_eval = session.execute(
        text(
            """SELECT on_time_rate, defect_rate, avg_lead_time, price_index, weights, period_end
               FROM supplier_evaluations
               WHERE supplier_id = %(sid)s
               ORDER BY evaluated_at DESC, period_end DESC, id DESC
               LIMIT 1"""
        ),
        {"sid": supplier_id},
    ).cursor.fetchone()

    po_stats = session.execute(
        text(
            """SELECT COUNT(*)::int AS total_orders,
                      COUNT(*) FILTER (
                          WHERE expected_date IS NULL OR received_date <= expected_date
                      )::int AS on_time_orders,
                      AVG(GREATEST(0, (received_date - order_date)))::float AS avg_lead_days
               FROM purchase_orders
               WHERE supplier_id = %(sid)s
                 AND status IN ('RECEIVED', 'CLOSED')
                 AND received_date IS NOT NULL"""
        ),
        {"sid": supplier_id},
    ).cursor.fetchone()

    grn_stats = session.execute(
        text(
            """SELECT COUNT(*)::int AS total_grns,
                      COUNT(*) FILTER (
                          WHERE po.expected_date IS NULL OR gr.received_date <= po.expected_date
                      )::int AS on_time_grns,
                      AVG(GREATEST(0, (gr.received_date - po.order_date)))::float AS avg_grn_lead
               FROM goods_receipts gr
               JOIN purchase_orders po ON po.id = gr.po_id
               WHERE po.supplier_id = %(sid)s"""
        ),
        {"sid": supplier_id},
    ).cursor.fetchone()

    line_stats = session.execute(
        text(
            """SELECT COALESCE(SUM(pol.received_good_qty), 0)::int AS total_good,
                      COALESCE(SUM(pol.received_damaged_qty), 0)::int AS total_damaged
               FROM purchase_order_lines pol
               JOIN purchase_orders po ON po.id = pol.po_id
               WHERE po.supplier_id = %(sid)s
                 AND (pol.received_good_qty + pol.received_damaged_qty) > 0"""
        ),
        {"sid": supplier_id},
    ).cursor.fetchone()

    total_orders = int((po_stats or {}).get("total_orders") or 0)
    total_grns = int((grn_stats or {}).get("total_grns") or 0)
    if total_orders > 0:
        on_time_orders = int(po_stats.get("on_time_orders") or 0)
        on_time_rate = round(max(0.0, min(1.0, on_time_orders / total_orders)), 4)
        avg_lead_time = round(float(po_stats.get("avg_lead_days") or promised_lt), 2)
    elif total_grns > 0:
        on_time_grns = int(grn_stats.get("on_time_grns") or 0)
        on_time_rate = round(max(0.0, min(1.0, on_time_grns / total_grns)), 4)
        avg_lead_time = round(float(grn_stats.get("avg_grn_lead") or promised_lt), 2)
    else:
        on_time_rate = round(float((prev_eval or {}).get("on_time_rate") or 0.85), 4)
        avg_lead_time = round(float((prev_eval or {}).get("avg_lead_time") or promised_lt), 2)

    total_good = int((line_stats or {}).get("total_good") or 0)
    total_damaged = int((line_stats or {}).get("total_damaged") or 0)
    total_inspected = total_good + total_damaged
    if total_inspected > 0:
        defect_rate = round(max(0.0, min(1.0, total_damaged / total_inspected)), 4)
    else:
        defect_rate = round(float((prev_eval or {}).get("defect_rate") or 0.02), 4)

    price_index = float(prev_eval["price_index"]) if prev_eval and prev_eval.get("price_index") is not None else 1.0
    try:
        weights = get_scoring_weights()
    except Exception:
        weights = {"price": 0.4, "lead_time": 0.3, "reliability": 0.3}

    w_price = float(weights.get("price", 0.4))
    w_lead = float(weights.get("lead_time", 0.3))
    w_rel = float(weights.get("reliability", 0.3))

    price_comp = min(1.0, 1.0 / price_index) if price_index > 0 else 0.85
    lead_comp = min(1.0, max(1.0, promised_lt) / max(1.0, avg_lead_time))
    rel_comp = on_time_rate * (1.0 - defect_rate)
    total_score = round((w_price * price_comp + w_lead * lead_comp + w_rel * rel_comp) * 100.0, 2)

    prev_end = _parse_date((prev_eval or {}).get("period_end"))
    period_end = max(received_date, prev_end) if prev_end is not None else received_date
    period_start = min(received_date - dt.timedelta(days=90), period_end)

    ins = session.execute(
        text(
            """INSERT INTO supplier_evaluations (
                   supplier_id, period_start, period_end,
                   on_time_rate, defect_rate, avg_lead_time, price_index,
                   weights, total_score, evaluated_at
               ) VALUES (
                   %(sid)s, %(pstart)s, %(pend)s,
                   %(ot)s, %(dr)s, %(alt)s, %(pi)s,
                   %(w)s::jsonb, %(score)s, %(now)s
               ) RETURNING id"""
        ),
        {
            "sid": supplier_id,
            "pstart": period_start,
            "pend": period_end,
            "ot": on_time_rate,
            "dr": defect_rate,
            "alt": avg_lead_time,
            "pi": round(price_index, 4),
            "w": json.dumps(weights),
            "score": total_score,
            "now": now,
        },
    )
    eval_id = _extract_id(ins, default_id=1)

    return {
        "id": eval_id,
        "supplier_id": supplier_id,
        "period_start": period_start.isoformat(),
        "period_end": period_end.isoformat(),
        "on_time_rate": on_time_rate,
        "defect_rate": defect_rate,
        "avg_lead_time": avg_lead_time,
        "total_score": total_score,
    }


def _resolve_supplier_contract_volume_terms(
    session: Any,
    supplier_id: int,
    as_of: dt.date,
) -> Tuple[Optional[str], Optional[int], List[Dict[str, Any]]]:
    """Lấy (contract_no, contract_moq, discount_tiers) đang hiệu lực của NCC nếu có."""
    try:
        eff = get_supplier_effective_terms(session, supplier_id, as_of=as_of)
    except Exception:
        return None, None, []
    if not eff or not eff.get("contract"):
        return None, None, []

    c_no = eff["contract"].get("contract_no")
    terms = [t for t in (eff.get("terms") or []) if str(t.get("status") or "").upper() == "CONFIRMED"]
    moq_vals = [int(float(t["value_num"])) for t in terms if t.get("term_type") == "MOQ" and t.get("value_num") is not None]
    contract_moq = max(moq_vals) if moq_vals else None

    disc_tiers: List[Dict[str, Any]] = []
    for t in terms:
        if t.get("term_type") == "DISCOUNT_TIER" and t.get("value_num") is not None:
            disc_tiers.append(
                {
                    "min_qty": int(t.get("min_qty") or 0),
                    "discount_pct": float(t["value_num"]),
                    "clause_no": t.get("clause_no"),
                }
            )
    disc_tiers.sort(key=lambda x: (x["min_qty"], x["discount_pct"]), reverse=True)
    return c_no, contract_moq, disc_tiers


def _reprice_for_qty(base_unit_price: float, price_breaks: List[Dict[str, Any]], qty: int) -> Tuple[float, float]:
    """Trả về (applicable_unit_price, discount_rate) theo bậc số lượng qty."""
    eff_qty = max(0, int(qty))
    base_p = float(base_unit_price)
    app_p = base_p
    disc = 0.0
    for pb in sorted(price_breaks or [], key=lambda x: int(x["min_qty"]), reverse=True):
        if eff_qty >= int(pb["min_qty"]):
            app_p = float(pb["unit_price"])
            disc = round((1.0 - app_p / base_p), 4) if base_p > 0 else 0.0
            break
    return round(app_p, 2), disc


def price_consolidated_supplier_items(
    session: Any,
    supplier_id: int,
    supplier_moq: int,
    items: List[Dict[str, Any]],
    as_of: dt.date,
) -> Dict[str, Any]:
    """
    Tính toán lợi ích gộp nhiều SKU cùng NCC:
      - Đạt MOQ tổng đơn (combined_qty >= effective_moq) thay vì từng SKU phải tự bù MOQ riêng lẻ.
      - Mở khóa chiết khấu bậc số lượng theo tổng sản lượng gộp (Contract DISCOUNT_TIER hoặc Quote price breaks).
    """
    contract_no, contract_moq, contract_disc_tiers = _resolve_supplier_contract_volume_terms(
        session, supplier_id, as_of
    )
    eff_order_moq = max(int(supplier_moq or 1), int(contract_moq or 0))
    combined_qty = sum(max(1, int(it["qty"])) for it in items)

    # Bậc chiết khấu hợp đồng mở khóa theo tổng số lượng gộp
    unlocked_contract_tier = next(
        (t for t in contract_disc_tiers if combined_qty >= int(t["min_qty"])),
        None,
    )
    contract_disc_pct = float(unlocked_contract_tier["discount_pct"]) if unlocked_contract_tier else 0.0

    # Bậc tiếp theo (để gợi ý trên UI nếu thiếu vài đơn vị nữa là đạt bậc chiết khấu cao hơn)
    higher_tiers = [t for t in contract_disc_tiers if int(t["min_qty"]) > combined_qty]
    next_tier = min(higher_tiers, key=lambda x: int(x["min_qty"])) if higher_tiers else None

    priced_lines: List[Dict[str, Any]] = []
    standalone_total = 0.0
    consolidated_total = 0.0

    for it in items:
        raw_qty = max(1, int(it["qty"]))
        base_up = round(float(it["base_unit_price"]), 2)
        line_moq = max(1, int(it.get("quote_moq") or supplier_moq or 1))
        price_breaks = list(it.get("price_breaks") or [])

        # Giá nếu đặt lẻ từng SKU: phải đặt tối thiểu line_moq và chỉ hưởng chiết khấu trên số lượng lẻ
        standalone_qty = max(raw_qty, line_moq) if len(items) > 1 else raw_qty
        standalone_q_up, _ = _reprice_for_qty(base_up, price_breaks, standalone_qty)
        standalone_ct_tier = next(
            (t for t in contract_disc_tiers if standalone_qty >= int(t["min_qty"])),
            None,
        )
        standalone_ct_up = (
            round(base_up * (1.0 - float(standalone_ct_tier["discount_pct"]) / 100.0), 2)
            if standalone_ct_tier
            else base_up
        )
        standalone_up = min(standalone_q_up, standalone_ct_up)
        standalone_line_cost = round(standalone_qty * standalone_up, 2)

        # Giá khi gộp đơn cùng NCC: hưởng bậc chiết khấu trên tổng combined_qty
        cons_quote_up, cons_quote_disc = _reprice_for_qty(base_up, price_breaks, combined_qty)
        cons_ct_up = (
            round(base_up * (1.0 - contract_disc_pct / 100.0), 2)
            if contract_disc_pct > 0
            else base_up
        )

        if cons_ct_up <= cons_quote_up and contract_disc_pct > 0:
            final_up = cons_ct_up
            disc_source = "CONTRACT_VOLUME"
            disc_pct = round(contract_disc_pct, 2)
        elif cons_quote_up < base_up:
            final_up = cons_quote_up
            disc_source = "QUOTE_BREAK_VOLUME"
            disc_pct = round(cons_quote_disc * 100.0, 2)
        else:
            final_up = base_up
            disc_source = "NONE"
            disc_pct = 0.0

        cons_line_total = round(raw_qty * final_up, 2)
        standalone_total += standalone_line_cost
        consolidated_total += cons_line_total

        if next_tier is None and price_breaks:
            higher_pbs = [pb for pb in price_breaks if int(pb["min_qty"]) > combined_qty]
            if higher_pbs:
                npb = min(higher_pbs, key=lambda x: int(x["min_qty"]))
                pb_disc = round((1.0 - float(npb["unit_price"]) / base_up) * 100.0, 1) if base_up > 0 else 0.0
                if pb_disc > 0:
                    next_tier = {"min_qty": int(npb["min_qty"]), "discount_pct": pb_disc, "clause_no": None}

        enriched = dict(it)
        enriched.update(
            {
                "qty": raw_qty,
                "base_unit_price": base_up,
                "standalone_qty": standalone_qty,
                "standalone_unit_price": standalone_up,
                "standalone_line_total": standalone_line_cost,
                "unit_price": final_up,
                "line_total": cons_line_total,
                "discount_source": disc_source,
                "discount_pct": disc_pct,
            }
        )
        priced_lines.append(enriched)

    standalone_total = round(standalone_total, 2)
    consolidated_total = round(consolidated_total, 2)
    savings_amount = round(max(0.0, standalone_total - consolidated_total), 2)
    savings_pct = round((savings_amount / standalone_total) * 100.0, 2) if standalone_total > 0 else 0.0

    return {
        "supplier_id": supplier_id,
        "contract_no": contract_no,
        "order_moq": eff_order_moq,
        "combined_qty": combined_qty,
        "moq_met": combined_qty >= eff_order_moq,
        "moq_shortfall": max(0, eff_order_moq - combined_qty),
        "unlocked_discount_pct": max((l["discount_pct"] for l in priced_lines), default=0.0),
        "next_discount_tier": next_tier,
        "standalone_total": standalone_total,
        "consolidated_total": consolidated_total,
        "savings_amount": savings_amount,
        "savings_pct": savings_pct,
        "lines": priced_lines,
    }


def get_shortage_consolidation_candidates() -> Dict[str, Any]:
    """
    Quét các cảnh báo thiếu hàng (SHORTAGE, status='OPEN') chưa nằm trong PR đang chờ duyệt,
    nhóm các SKU theo Nhà cung cấp có báo giá hợp lệ để gợi ý gộp phiếu mua hàng (Multi-SKU PR).
    """
    ensure_p2p_schema()
    biz_date = resolve_business_date()

    open_alerts = execute_sql(
        """SELECT sa.id AS alert_id, sa.product_id, sa.location_id, sa.severity, sa.details,
                  p.sku_code, p.name AS product_name, l.code AS store_code, l.name AS store_name
           FROM stock_alerts sa
           JOIN products p ON p.id = sa.product_id
           JOIN locations l ON l.id = sa.location_id
           WHERE sa.status = 'OPEN'
             AND sa.alert_type = 'SHORTAGE'
             AND p.is_active = TRUE
             AND NOT EXISTS (
                 SELECT 1
                 FROM purchase_requests pr
                 JOIN purchase_request_lines prl ON prl.request_id = pr.id
                 WHERE pr.status IN ('DRAFT', 'PENDING_APPROVAL', 'REVISION_REQUESTED')
                   AND prl.product_id = sa.product_id
                   AND prl.location_id = sa.location_id
             )
           ORDER BY CASE sa.severity WHEN 'HIGH' THEN 1 WHEN 'MEDIUM' THEN 2 ELSE 3 END, sa.id DESC""",
        {},
    )
    if not open_alerts:
        return {"business_date": biz_date.isoformat(), "groups": []}

    # Giữ tối đa 1 cảnh báo mới nhất cho mỗi cặp (product_id, location_id)
    dedup_alerts: Dict[Tuple[int, int], Dict[str, Any]] = {}
    for a in open_alerts:
        key = (int(a["product_id"]), int(a["location_id"]))
        if key not in dedup_alerts:
            det = a.get("details")
            if isinstance(det, str):
                try:
                    det = json.loads(det)
                except Exception:
                    det = {}
            det = det if isinstance(det, dict) else {}
            rec_qty = int(det.get("recommended_qty") or det.get("order_qty") or 50)
            if rec_qty <= 0:
                rec_qty = 50
            item = dict(a)
            item["recommended_qty"] = rec_qty
            dedup_alerts[key] = item

    prod_ids = sorted({k[0] for k in dedup_alerts.keys()})
    quote_rows = execute_sql(
        """SELECT sq.id AS quote_id, sq.supplier_id, sq.product_id, sq.location_id,
                  sq.base_unit_price, sq.currency, sq.lead_time_days, sq.moq AS quote_moq,
                  sq.valid_from, sq.valid_to,
                  s.code AS supplier_code, s.name AS supplier_name, s.moq AS supplier_moq,
                  qpb.min_qty AS break_min_qty, qpb.unit_price AS break_unit_price
           FROM supplier_quotes sq
           JOIN suppliers s ON s.id = sq.supplier_id
           LEFT JOIN quote_price_breaks qpb ON qpb.quote_id = sq.id
           WHERE s.is_active = TRUE
             AND sq.product_id = ANY(%(pids)s)
             AND sq.valid_from <= %(biz)s::date
             AND (sq.valid_to IS NULL OR sq.valid_to >= %(biz)s::date)
           ORDER BY sq.id ASC, qpb.min_qty ASC""",
        {"pids": prod_ids, "biz": biz_date},
    )
    if not quote_rows:
        # Fallback cho dữ liệu lịch sử nếu báo giá không đặt valid_to mới
        quote_rows = execute_sql(
            """SELECT sq.id AS quote_id, sq.supplier_id, sq.product_id, sq.location_id,
                      sq.base_unit_price, sq.currency, sq.lead_time_days, sq.moq AS quote_moq,
                      sq.valid_from, sq.valid_to,
                      s.code AS supplier_code, s.name AS supplier_name, s.moq AS supplier_moq,
                      qpb.min_qty AS break_min_qty, qpb.unit_price AS break_unit_price
               FROM supplier_quotes sq
               JOIN suppliers s ON s.id = sq.supplier_id
               LEFT JOIN quote_price_breaks qpb ON qpb.quote_id = sq.id
               WHERE s.is_active = TRUE
                 AND sq.product_id = ANY(%(pids)s)
               ORDER BY sq.valid_from DESC, sq.id ASC, qpb.min_qty ASC""",
            {"pids": prod_ids},
        )

    quotes_by_id: Dict[int, Dict[str, Any]] = {}
    for r in quote_rows:
        qid = int(r["quote_id"])
        if qid not in quotes_by_id:
            quotes_by_id[qid] = {
                "quote_id": qid,
                "supplier_id": int(r["supplier_id"]),
                "supplier_code": r["supplier_code"],
                "supplier_name": r["supplier_name"],
                "supplier_moq": int(r["supplier_moq"] or 1),
                "product_id": int(r["product_id"]),
                "location_id": int(r["location_id"]) if r.get("location_id") is not None else None,
                "base_unit_price": float(r["base_unit_price"]),
                "currency": str(r.get("currency") or "USD").strip(),
                "lead_time_days": int(r["lead_time_days"]),
                "quote_moq": int(r["quote_moq"] or 1),
                "price_breaks": [],
            }
        if r.get("break_min_qty") is not None and r.get("break_unit_price") is not None:
            quotes_by_id[qid]["price_breaks"].append(
                {"min_qty": int(r["break_min_qty"]), "unit_price": float(r["break_unit_price"])}
            )

    # Ghép từng cảnh báo thiếu hàng vào từng NCC có báo giá phù hợp
    supplier_buckets: Dict[int, Dict[str, Any]] = {}
    for (pid, lid), alert_info in dedup_alerts.items():
        matching_quotes = [
            q
            for q in quotes_by_id.values()
            if q["product_id"] == pid and (q["location_id"] is None or q["location_id"] == lid)
        ]
        # Nếu cùng 1 NCC có cả báo giá riêng cho kho và báo giá chung, ưu tiên báo giá riêng cho kho
        best_by_sup: Dict[int, Dict[str, Any]] = {}
        for q in matching_quotes:
            sid = q["supplier_id"]
            prev = best_by_sup.get(sid)
            if prev is None or (prev["location_id"] is None and q["location_id"] == lid):
                best_by_sup[sid] = q

        for sid, q in best_by_sup.items():
            bucket = supplier_buckets.setdefault(
                sid,
                {
                    "supplier_id": sid,
                    "supplier_code": q["supplier_code"],
                    "supplier_name": q["supplier_name"],
                    "supplier_moq": q["supplier_moq"],
                    "currency": q["currency"],
                    "lead_time_days": q["lead_time_days"],
                    "items": [],
                },
            )
            bucket["lead_time_days"] = max(bucket["lead_time_days"], q["lead_time_days"])
            bucket["items"].append(
                {
                    "alert_id": int(alert_info["alert_id"]),
                    "product_id": pid,
                    "sku_code": alert_info["sku_code"],
                    "product_name": alert_info["product_name"],
                    "location_id": lid,
                    "store_code": alert_info["store_code"],
                    "store_name": alert_info["store_name"],
                    "severity": alert_info["severity"],
                    "qty": alert_info["recommended_qty"],
                    "quote_id": q["quote_id"],
                    "base_unit_price": q["base_unit_price"],
                    "quote_moq": q["quote_moq"],
                    "lead_time_days": q["lead_time_days"],
                    "price_breaks": q["price_breaks"],
                }
            )

    groups: List[Dict[str, Any]] = []
    with get_db() as session:
        for sid, bucket in supplier_buckets.items():
            if len(bucket["items"]) < 2:
                continue
            priced = price_consolidated_supplier_items(
                session=session,
                supplier_id=sid,
                supplier_moq=bucket["supplier_moq"],
                items=bucket["items"],
                as_of=biz_date,
            )
            groups.append(
                {
                    "supplier_id": sid,
                    "supplier_code": bucket["supplier_code"],
                    "supplier_name": bucket["supplier_name"],
                    "currency": bucket["currency"],
                    "lead_time_days": bucket["lead_time_days"],
                    "sku_count": len(priced["lines"]),
                    **priced,
                }
            )

    groups.sort(key=lambda g: (-g["sku_count"], -g["savings_amount"], g["supplier_id"]))
    return {"business_date": biz_date.isoformat(), "groups": groups}


def create_consolidated_multi_sku_pr(
    supplier_id: int,
    items: List[Dict[str, Any]],
    actor_id: int,
    summary_note: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Tạo 1 Phiếu đề xuất mua hàng gộp nhiều SKU (Multi-SKU PR, trạng thái DRAFT) cho cùng 1 nhà cung cấp,
    áp dụng đơn giá bậc chiết khấu tổng sản lượng.
    """
    ensure_p2p_schema()
    if not items or len(items) < 1:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Cần chọn ít nhất 1 dòng SKU để lập phiếu đề xuất mua gộp.",
        )

    biz_date = resolve_business_date()
    with get_db() as session:
        sup = session.execute(
            text("SELECT id, code, name, moq, lead_time_days, is_active FROM suppliers WHERE id = %(sid)s"),
            {"sid": supplier_id},
        ).cursor.fetchone()
        if not sup or not sup.get("is_active", True):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Nhà cung cấp #{supplier_id} không tồn tại hoặc đã ngừng hoạt động.",
            )

        prepared_items: List[Dict[str, Any]] = []
        currency = "USD"
        for raw_it in items:
            pid = int(raw_it["product_id"])
            lid = int(raw_it["location_id"])
            qty = int(raw_it["qty"])
            if qty <= 0:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Số lượng đặt của mỗi SKU phải lớn hơn 0.",
                )

            prod = session.execute(
                text("SELECT id, sku_code, name, is_active FROM products WHERE id = %(pid)s"),
                {"pid": pid},
            ).cursor.fetchone()
            loc = session.execute(
                text("SELECT id, code, name FROM locations WHERE id = %(lid)s"),
                {"lid": lid},
            ).cursor.fetchone()
            if not prod or not prod.get("is_active", True) or not loc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Cặp sản phẩm #{pid} / kho #{lid} không hợp lệ.",
                )

            q_rows = session.execute(
                text(
                    """SELECT sq.id AS quote_id, sq.base_unit_price, sq.currency, sq.lead_time_days, sq.moq
                       FROM supplier_quotes sq
                       WHERE sq.supplier_id = %(sid)s
                         AND sq.product_id = %(pid)s
                         AND (sq.location_id = %(lid)s OR sq.location_id IS NULL)
                       ORDER BY (sq.location_id = %(lid)s) DESC, sq.valid_from DESC, sq.id DESC
                       LIMIT 1"""
                ),
                {"sid": supplier_id, "pid": pid, "lid": lid},
            ).cursor.fetchall()
            if not q_rows:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Nhà cung cấp {sup['name']} chưa có báo giá cho {prod['sku_code']} tại {loc['code']}.",
                )
            q = q_rows[0]
            currency = str(q.get("currency") or currency).strip() or "USD"
            pbs = session.execute(
                text("SELECT min_qty, unit_price FROM quote_price_breaks WHERE quote_id = %(qid)s ORDER BY min_qty ASC"),
                {"qid": int(q["quote_id"])},
            ).cursor.fetchall()

            prepared_items.append(
                {
                    "product_id": pid,
                    "sku_code": prod["sku_code"],
                    "location_id": lid,
                    "store_code": loc["code"],
                    "qty": qty,
                    "alert_id": raw_it.get("alert_id"),
                    "quote_id": int(q["quote_id"]),
                    "base_unit_price": float(q["base_unit_price"]),
                    "quote_moq": int(q["moq"] or 1),
                    "lead_time_days": int(q["lead_time_days"] or sup["lead_time_days"] or 7),
                    "price_breaks": [{"min_qty": int(pb["min_qty"]), "unit_price": float(pb["unit_price"])} for pb in pbs],
                }
            )

        priced = price_consolidated_supplier_items(
            session=session,
            supplier_id=supplier_id,
            supplier_moq=int(sup["moq"] or 1),
            items=prepared_items,
            as_of=biz_date,
        )

        prefix = f"PR-{biz_date:%Y%m%d}-"
        pr_code = _next_code_in_tx(session, "purchase_requests", "code", prefix)
        sku_list_txt = ", ".join(f"{l['sku_code']}@{l['store_code']}" for l in priced["lines"][:5])
        if len(priced["lines"]) > 5:
            sku_list_txt += f" (+{len(priced['lines']) - 5} SKU)"

        auto_summary = (
            summary_note.strip()
            if summary_note and summary_note.strip()
            else (
                f"Phiếu mua gộp {len(priced['lines'])} SKU từ {sup['name']} ({sku_list_txt}) · "
                f"Tổng SL {priced['combined_qty']} đv"
                + (
                    f" · Tiết kiệm {priced['savings_amount']:.2f} {currency} ({priced['savings_pct']}%)"
                    if priced["savings_amount"] > 0
                    else ""
                )
            )
        )

        settings_ver = get_current_settings_version()
        pr_ins = session.execute(
            text(
                """INSERT INTO purchase_requests (
                       code, status, total_value, currency, summary, business_date,
                       recommendation_basis, recommendation_reason, settings_version,
                       created_by_user, created_at
                   ) VALUES (
                       %(code)s, 'DRAFT', %(tot)s, %(curr)s, %(sum)s, %(biz)s,
                       'SCORE', %(rec_reason)s, %(sver)s,
                       %(uid)s, now()
                   ) RETURNING id"""
            ),
            {
                "code": pr_code,
                "tot": priced["consolidated_total"],
                "curr": currency,
                "sum": auto_summary,
                "biz": biz_date,
                "rec_reason": (
                    f"Gộp {len(priced['lines'])} SKU cùng nhà cung cấp {sup['name']} (tổng {priced['combined_qty']} đv, "
                    f"MOQ đơn {priced['order_moq']} đv, chiết khấu gộp {priced['unlocked_discount_pct']}%)."
                ),
                "sver": settings_ver,
                "uid": actor_id,
            },
        )
        pr_id = _extract_id(pr_ins, default_id=1)

        for l in priced["lines"]:
            eta = biz_date + dt.timedelta(days=int(l["lead_time_days"]))
            reason_txt = (
                f"Đơn mua gộp Multi-SKU ({priced['combined_qty']} đv) với {sup['name']}: "
                f"đơn giá {l['unit_price']} {currency}"
                + (f" (giảm {l['discount_pct']}% từ {l['base_unit_price']} {currency})" if l["discount_pct"] > 0 else "")
            )
            session.execute(
                text(
                    """INSERT INTO purchase_request_lines (
                           request_id, product_id, location_id, supplier_id, quote_id,
                           option_type, qty, unit_price, needed_by_date, expected_delivery_date,
                           is_recommended, is_selected, reason, alert_id
                       ) VALUES (
                           %(rid)s, %(pid)s, %(lid)s, %(sid)s, %(qid)s,
                           'BALANCED', %(qty)s, %(up)s, %(eta)s, %(eta)s,
                           TRUE, TRUE, %(reason)s, %(aid)s
                       )"""
                ),
                {
                    "rid": pr_id,
                    "pid": l["product_id"],
                    "lid": l["location_id"],
                    "sid": supplier_id,
                    "qid": l["quote_id"],
                    "qty": l["qty"],
                    "up": l["unit_price"],
                    "eta": eta,
                    "reason": reason_txt,
                    "aid": l.get("alert_id"),
                },
            )

    return {
        "id": pr_id,
        "code": pr_code,
        "status": "DRAFT",
        "supplier_id": supplier_id,
        "supplier_name": sup["name"],
        "currency": currency,
        "sku_count": len(priced["lines"]),
        "combined_qty": priced["combined_qty"],
        "order_moq": priced["order_moq"],
        "moq_met": priced["moq_met"],
        "standalone_total": priced["standalone_total"],
        "total_value": priced["consolidated_total"],
        "savings_amount": priced["savings_amount"],
        "savings_pct": priced["savings_pct"],
        "lines": priced["lines"],
    }

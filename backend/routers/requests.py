import datetime as dt
import json
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from backend.core.database import execute_sql, get_db, text
from backend.core.p2p_schema import ensure_p2p_schema
from backend.core.procure_to_pay import (
    create_consolidated_multi_sku_pr,
    create_pos_from_approved_pr_in_tx,
    get_shortage_consolidation_candidates,
)
from backend.core.security import get_current_user, require_role
from backend.core.settings import get_current_settings_version, get_setting, validate_reason_length

router = APIRouter(tags=["Purchase Requests"])


class ApproveRequest(BaseModel):
    reason: Optional[str] = Field(None, description="Lý do phê duyệt")
    allow_stale_quote: bool = Field(False, description="Cho phép phê duyệt ngoại lệ khi báo giá đã hết hạn")
    override_reason: Optional[str] = Field(
        None,
        description="Lý do bắt buộc khi phê duyệt ngoại lệ (báo giá hết hạn hoặc dự báo không hợp lệ)",
    )


class EditLineRequest(BaseModel):
    qty: Optional[float] = Field(None, gt=0, description="Số lượng đặt hàng mới (> 0)")
    supplier_id: Optional[int] = Field(None, description="ID nhà cung cấp mới")
    quote_id: Optional[int] = Field(None, description="ID báo giá mới")
    reason: str = Field(..., min_length=1, description="Lý do chỉnh sửa dòng phiếu")


class ConsolidateLineInput(BaseModel):
    product_id: int
    location_id: int
    qty: int = Field(..., gt=0)
    alert_id: Optional[int] = None


class ConsolidatePRRequest(BaseModel):
    supplier_id: int
    items: List[ConsolidateLineInput]
    summary: Optional[str] = None


class ReasonRequiredRequest(BaseModel):
    reason: str = Field(..., min_length=1, description="Lý do bắt buộc")


class SelectOptionRequest(BaseModel):
    option_id: int = Field(..., description="ID phương án trong purchase_request_options")
    reason: str = Field(..., description="Lý do đổi phương án (tối thiểu 10 ký tự sau khi bỏ khoảng trắng)")


def _get_request_or_404(request_id: int) -> Dict[str, Any]:
    rows = execute_sql(
        "SELECT * FROM purchase_requests WHERE id = %(id)s",
        {"id": request_id},
    )
    if not rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Không tìm thấy phiếu đề xuất có id={request_id}",
        )
    return rows[0]


def _lock_request_or_404(session: Any, request_id: int) -> Dict[str, Any]:
    row = session.execute(
        text("SELECT * FROM purchase_requests WHERE id = %(id)s FOR UPDATE"),
        {"id": request_id},
    ).cursor.fetchone()
    if not row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Không tìm thấy phiếu đề xuất có id={request_id}",
        )
    return row


def _build_snapshot(req: Dict[str, Any], session: Optional[Any] = None) -> str:
    sql = """SELECT prl.product_id, p.sku_code, prl.supplier_id, prl.qty, prl.unit_price, prl.option_type
             FROM purchase_request_lines prl
             JOIN products p ON prl.product_id = p.id
             WHERE prl.request_id = %(req_id)s"""
    if session is not None:
        lines = session.execute(text(sql), {"req_id": req["id"]}).cursor.fetchall()
    else:
        lines = execute_sql(sql, {"req_id": req["id"]})
    snap = {
        "request_id": req["id"],
        "code": req["code"],
        "status_before": req["status"],
        "total_value": float(req["total_value"]) if req.get("total_value") is not None else 0.0,
        "lines": [
            {
                "product_id": l["product_id"],
                "sku_code": l["sku_code"],
                "supplier_id": l["supplier_id"],
                "qty": l["qty"],
                "unit_price": float(l["unit_price"]),
                "option_type": l["option_type"],
            }
            for l in lines
        ],
        "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    return json.dumps(snap)


@router.get("", summary="Lấy danh sách phiếu đề xuất mua hàng")
def list_requests(
    status_filter: Optional[str] = Query(None, alias="status", description="Lọc theo trạng thái"),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    count_rows = execute_sql(
        "SELECT COUNT(*) AS cnt FROM purchase_requests WHERE (%(st)s::text IS NULL OR status = %(st)s)",
        {"st": status_filter},
    )
    total = count_rows[0]["cnt"] if count_rows else 0

    items = execute_sql(
        """SELECT pr.id, pr.code, pr.status, pr.total_value, pr.currency,
                  pr.summary, pr.business_date, pr.recommendation_basis,
                  pr.settings_version, pr.created_by_run_id, pr.created_at,
                  pr.submitted_at, pr.decided_at,
                  COUNT(prl.id)::int AS lines_count,
                  COALESCE(AVG(prl.confidence), 0)::float AS confidence_avg,
                  COALESCE(BOOL_OR(fr.is_valid = FALSE), FALSE) AS based_on_invalid_forecast
           FROM purchase_requests pr
           LEFT JOIN purchase_request_lines prl ON pr.id = prl.request_id
           LEFT JOIN forecast_runs fr ON fr.id = prl.forecast_run_id
           WHERE (%(st)s::text IS NULL OR pr.status = %(st)s)
           GROUP BY pr.id
           ORDER BY pr.id DESC
           LIMIT %(limit)s OFFSET %(offset)s""",
        {"st": status_filter, "limit": limit, "offset": offset},
    )
    for item in items:
        item["business_date"] = str(item["business_date"]) if item.get("business_date") is not None else None
    return {"total": total, "items": items}


def _serialize_pr_option(opt: Dict[str, Any]) -> Dict[str, Any]:
    checks = opt.get("compliance_checks")
    if isinstance(checks, str):
        try:
            checks = json.loads(checks)
        except Exception:
            checks = []
    opt_plan = opt.get("order_plan")
    if isinstance(opt_plan, str):
        try:
            opt_plan = json.loads(opt_plan)
        except Exception:
            opt_plan = None
    return {
        "id": int(opt["id"]),
        "purchase_request_id": int(opt["purchase_request_id"]),
        "supplier_id": int(opt["supplier_id"]),
        "supplier_code": opt.get("supplier_code"),
        "supplier_name": opt.get("supplier_name"),
        "role_labels": list(opt.get("role_labels") or []),
        "base_unit_price": float(opt["base_unit_price"]) if opt.get("base_unit_price") is not None else None,
        "unit_price": float(opt["unit_price"]),
        "net_unit_price": float(opt["net_unit_price"]) if opt.get("net_unit_price") is not None else float(opt["unit_price"]),
        "qty": int(opt["qty"]),
        "moq_used": int(opt["moq_used"]) if opt.get("moq_used") is not None else None,
        "lead_time_used": int(opt["lead_time_used"]) if opt.get("lead_time_used") is not None else None,
        "eta_date": str(opt["eta_date"]) if opt.get("eta_date") is not None else None,
        "discount_source": opt.get("discount_source"),
        "discount_pct": float(opt["discount_pct"]) if opt.get("discount_pct") is not None else 0.0,
        "discount_clause": opt.get("discount_clause"),
        "total_before_discount": float(opt["total_before_discount"]),
        "total_after_discount": float(opt["total_after_discount"]),
        "score": float(opt["score"]) if opt.get("score") is not None else None,
        "compliance_status": opt["compliance_status"],
        "compliance_checks": checks if isinstance(checks, list) else [],
        "order_plan": opt_plan if isinstance(opt_plan, dict) else None,
        "no_history": bool(opt.get("no_history", False)),
        "is_recommended": bool(opt.get("is_recommended", False)),
        "is_selected": bool(opt.get("is_selected", False)),
        "created_at": opt["created_at"].isoformat() if hasattr(opt.get("created_at"), "isoformat") else opt.get("created_at"),
    }


def _parse_iso_date(val: Any) -> Optional[dt.date]:
    if val is None:
        return None
    if isinstance(val, dt.datetime):
        return val.date()
    if isinstance(val, dt.date):
        return val
    try:
        return dt.date.fromisoformat(str(val).strip()[:10])
    except ValueError:
        return None


def _option_summary_payload(opt: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "option_id": opt["id"],
        "supplier_id": opt["supplier_id"],
        "supplier_code": opt["supplier_code"],
        "supplier_name": opt["supplier_name"],
        "qty": opt["qty"],
        "base_unit_price": opt["base_unit_price"],
        "net_unit_price": opt["net_unit_price"],
        "unit_price": opt["unit_price"],
        "discount_source": opt["discount_source"],
        "discount_pct": opt["discount_pct"],
        "discount_clause": opt["discount_clause"],
        "total_before_discount": opt["total_before_discount"],
        "total_after_discount": opt["total_after_discount"],
        "eta_date": opt["eta_date"],
        "lead_time_used": opt["lead_time_used"],
    }


@router.get("/lookup-codes", summary="Tra cứu id phiếu đề xuất theo danh sách mã phiếu (dùng gắn link trên giao diện)")
def lookup_requests_by_codes(
    codes: str = Query(..., description="Danh sách mã phiếu cách nhau bằng dấu phẩy"),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    code_list = [c.strip().upper() for c in (codes or "").split(",") if c.strip()][:50]
    if not code_list:
        return {"items": {}}
    rows = execute_sql(
        "SELECT id, code FROM purchase_requests WHERE UPPER(code) = ANY(%(codes)s)",
        {"codes": code_list},
    )
    return {"items": {str(r["code"]).upper(): int(r["id"]) for r in rows}}


@router.get("/stats/recommendation-acceptance", summary="Thống kê tỉ lệ giữ khuyến nghị trên các phiếu đã duyệt có ảnh chụp")
def get_recommendation_acceptance_stats(
    current_user: Dict[str, Any] = Depends(require_role("ADMIN", "MANAGER")),
):
    rows = execute_sql(
        """SELECT pr.id,
                  EXISTS (
                      SELECT 1
                      FROM purchase_request_options o
                      WHERE o.purchase_request_id = pr.id
                        AND o.is_recommended = TRUE
                        AND o.is_selected = TRUE
                  ) AS kept_recommendation
           FROM purchase_requests pr
           WHERE pr.status = 'APPROVED'
             AND EXISTS (
                 SELECT 1 FROM purchase_request_options o2 WHERE o2.purchase_request_id = pr.id
             )"""
    )
    total = len(rows)
    kept_count = sum(1 for r in rows if r["kept_recommendation"])
    changed_count = total - kept_count
    acceptance_rate = (kept_count / total) if total > 0 else None

    change_rows = execute_sql(
        """SELECT c.id, c.purchase_request_id, pr.code AS request_code,
                  c.from_option_id, c.to_option_id,
                  sf.name AS from_supplier_name, st.name AS to_supplier_name,
                  c.changed_by, u.email AS changed_by_email,
                  c.reason, c.changed_at
           FROM purchase_request_option_changes c
           JOIN purchase_requests pr ON pr.id = c.purchase_request_id
           JOIN purchase_request_options ofrom ON ofrom.id = c.from_option_id
           JOIN purchase_request_options oto ON oto.id = c.to_option_id
           JOIN suppliers sf ON sf.id = ofrom.supplier_id
           JOIN suppliers st ON st.id = oto.supplier_id
           JOIN users u ON u.id = c.changed_by
           WHERE pr.status = 'APPROVED'
           ORDER BY c.changed_at DESC, c.id DESC"""
    )
    return {
        "total_approved_with_snapshot": total,
        "kept_count": kept_count,
        "changed_count": changed_count,
        "acceptance_rate": acceptance_rate,
        "change_reasons": [
            {
                "id": int(r["id"]),
                "purchase_request_id": int(r["purchase_request_id"]),
                "request_code": r["request_code"],
                "from_option_id": int(r["from_option_id"]),
                "to_option_id": int(r["to_option_id"]),
                "from_supplier_name": r["from_supplier_name"],
                "to_supplier_name": r["to_supplier_name"],
                "changed_by": int(r["changed_by"]),
                "changed_by_email": r["changed_by_email"],
                "reason": r["reason"],
                "changed_at": r["changed_at"].isoformat() if hasattr(r["changed_at"], "isoformat") else r["changed_at"],
            }
            for r in change_rows
        ],
    }


@router.get("/consolidation-candidates", summary="Gợi ý gom các SKU thiếu hàng cùng NCC để đạt MOQ & chiết khấu bậc số lượng")
def list_consolidation_candidates(
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    return get_shortage_consolidation_candidates()


@router.post("/consolidate", summary="Tạo phiếu đề xuất mua hàng gộp nhiều SKU (Multi-SKU PR)")
def consolidate_purchase_request(
    body: ConsolidatePRRequest,
    current_user: Dict[str, Any] = Depends(require_role("PURCHASER", "MANAGER", "ADMIN")),
):
    return create_consolidated_multi_sku_pr(
        supplier_id=body.supplier_id,
        items=[it.model_dump() for it in body.items],
        actor_id=int(current_user["id"]),
        summary_note=body.summary,
    )


@router.get("/{id}", summary="Lấy chi tiết một phiếu đề xuất mua hàng")
def get_request_detail(
    id: int,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    req = _get_request_or_404(id)

    lines = execute_sql(
        """SELECT prl.id, prl.product_id, prl.location_id, p.sku_code, l.code AS store_code,
                  prl.supplier_id, s.code AS supplier_code, s.name AS supplier_name, prl.option_type,
                  prl.quote_id, sq.valid_from AS quote_valid_from, sq.valid_to AS quote_valid_to,
                  prl.qty, prl.unit_price, prl.line_value,
                  prl.needed_by_date, (to_jsonb(prl)->>'expected_delivery_date') AS _raw_expected_delivery_date,
                  prl.alert_id, prl.is_recommended, prl.is_selected,
                  prl.score, prl.confidence, prl.reason, prl.forecast_run_id,
                  se.on_time_rate AS supplier_on_time_rate,
                  se.defect_rate AS supplier_defect_rate,
                  s.lead_time_days AS supplier_lead_time,
                  fr.is_valid AS _forecast_run_is_valid
           FROM purchase_request_lines prl
           JOIN products p ON prl.product_id = p.id
           JOIN locations l ON prl.location_id = l.id
           JOIN suppliers s ON prl.supplier_id = s.id
           LEFT JOIN supplier_quotes sq ON sq.id = prl.quote_id
           LEFT JOIN forecast_runs fr ON fr.id = prl.forecast_run_id
           LEFT JOIN LATERAL (
               SELECT on_time_rate, defect_rate
               FROM supplier_evaluations
               WHERE supplier_id = s.id
               ORDER BY evaluated_at DESC LIMIT 1
           ) se ON TRUE
           WHERE prl.request_id = %(req_id)s
           ORDER BY prl.id ASC""",
        {"req_id": id},
    )
    req_biz_date = _parse_iso_date(req.get("business_date"))
    req_stockout_d = _parse_iso_date(req.get("stockout_date_estimate"))
    for line in lines:
        line["score"] = float(line["score"]) if line.get("score") is not None else None
        raw_eta = line.pop("_raw_expected_delivery_date", None)
        eta_str = str(raw_eta)[:10] if raw_eta else (str(line["needed_by_date"])[:10] if line.get("needed_by_date") is not None else None)
        req_by_str = req_stockout_d.isoformat() if req_stockout_d is not None else eta_str
        eta_d = _parse_iso_date(eta_str)
        req_by_d = _parse_iso_date(req_by_str)
        line["expected_delivery_date"] = eta_str
        line["required_by_date"] = req_by_str
        line["delivery_vs_required_days"] = (eta_d - req_by_d).days if (eta_d and req_by_d) else None
        line["needed_by_date_basis"] = "STOCKOUT_ESTIMATE" if req_stockout_d is not None else "LEAD_TIME"
        if line.get("quote_id") is None:
            line["quote_id"] = None
            line["quote_valid_from"] = None
            line["quote_valid_to"] = None
            line["quote_is_stale"] = None
        else:
            vf = line.get("quote_valid_from")
            vt = line.get("quote_valid_to")
            vt_date = dt.date.fromisoformat(str(vt)[:10]) if vt is not None else None
            line["quote_valid_from"] = str(vf) if vf is not None else None
            line["quote_valid_to"] = str(vt) if vt is not None else None
            line["quote_is_stale"] = bool(
                vt_date is not None and req_biz_date is not None and vt_date < req_biz_date
            )

    decisions = execute_sql(
        """SELECT rd.id, rd.actor_id, u.email AS actor_email, rd.action,
                  rd.reason, rd.created_at
           FROM request_decisions rd
           JOIN users u ON rd.actor_id = u.id
           WHERE rd.request_id = %(req_id)s
           ORDER BY rd.created_at ASC""",
        {"req_id": id},
    )

    res = dict(req)
    res["agent_note"] = req.get("agent_note")
    biz_d = req.get("business_date")
    res["business_date"] = str(biz_d) if biz_d is not None else None
    stockout_est = req.get("stockout_date_estimate")
    res["stockout_date_estimate"] = str(stockout_est) if stockout_est is not None else None
    res["recommendation_basis"] = req.get("recommendation_basis")
    res["recommendation_reason"] = req.get("recommendation_reason")
    raw_order_plan = req.get("order_plan")
    if isinstance(raw_order_plan, str):
        try:
            raw_order_plan = json.loads(raw_order_plan)
        except Exception:
            raw_order_plan = None
    res["order_plan"] = raw_order_plan
    res["based_on_invalid_forecast"] = any(line.pop("_forecast_run_is_valid", None) is False for line in lines)
    res["lines"] = lines
    res["decisions"] = decisions

    # S3.3: Ảnh chụp phương án và lịch sử đổi phương án
    opt_rows = execute_sql(
        """SELECT o.*, s.code AS supplier_code, s.name AS supplier_name
           FROM purchase_request_options o
           JOIN suppliers s ON s.id = o.supplier_id
           WHERE o.purchase_request_id = %(req_id)s
           ORDER BY o.id ASC""",
        {"req_id": id},
    )
    change_rows = execute_sql(
        """SELECT c.id, c.purchase_request_id, c.from_option_id, c.to_option_id,
                  c.changed_by, u.email AS changed_by_email, u.full_name AS changed_by_name,
                  sf.name AS from_supplier_name, st.name AS to_supplier_name,
                  c.reason, c.changed_at
           FROM purchase_request_option_changes c
           JOIN users u ON u.id = c.changed_by
           JOIN purchase_request_options ofrom ON ofrom.id = c.from_option_id
           JOIN purchase_request_options oto ON oto.id = c.to_option_id
           JOIN suppliers sf ON sf.id = ofrom.supplier_id
           JOIN suppliers st ON st.id = oto.supplier_id
           WHERE c.purchase_request_id = %(req_id)s
           ORDER BY c.changed_at ASC, c.id ASC""",
        {"req_id": id},
    )
    res["options_snapshot_available"] = len(opt_rows) > 0
    allowed_select_statuses = list(get_setting("approval.select_option_statuses") or ["DRAFT", "PENDING_APPROVAL"])
    res["settings_version"] = int(req.get("settings_version") or 1)
    res["current_settings_version"] = get_current_settings_version()
    res["min_reason_chars"] = int(get_setting("approval.min_reason_chars"))
    user_role = str(current_user.get("role") or "").upper()
    purchaser_allowed_statuses = {"DRAFT", "REVISION_REQUESTED"}
    res["can_select_option"] = bool(
        len(opt_rows) > 0
        and (
            (user_role in ("ADMIN", "MANAGER") and req["status"] in set(allowed_select_statuses) | purchaser_allowed_statuses)
            or (user_role == "PURCHASER" and req["status"] in purchaser_allowed_statuses)
        )
    )
    try:
        linked_pos = execute_sql(
            """SELECT po.id, po.po_number, po.supplier_id, s.code AS supplier_code, s.name AS supplier_name,
                      po.status, po.total_value, po.currency, po.order_date, po.expected_date, po.received_date
               FROM purchase_orders po
               JOIN suppliers s ON s.id = po.supplier_id
               WHERE po.request_id = %(rid)s
               ORDER BY po.id DESC""",
            {"rid": id},
        )
    except Exception:
        linked_pos = []
    res["linked_pos"] = linked_pos
    serialized_options = [_serialize_pr_option(o) for o in opt_rows]
    serialized_changes = [
        {
            "id": int(c["id"]),
            "purchase_request_id": int(c["purchase_request_id"]),
            "from_option_id": int(c["from_option_id"]),
            "to_option_id": int(c["to_option_id"]),
            "from_supplier_name": c["from_supplier_name"],
            "to_supplier_name": c["to_supplier_name"],
            "changed_by": int(c["changed_by"]),
            "changed_by_email": c["changed_by_email"],
            "changed_by_name": c["changed_by_name"],
            "reason": c["reason"],
            "changed_at": c["changed_at"].isoformat() if hasattr(c["changed_at"], "isoformat") else c["changed_at"],
        }
        for c in change_rows
    ]
    res["options"] = serialized_options
    res["option_changes"] = serialized_changes

    # FIX 3C2 (B2): Tách riêng đề xuất gốc của Agent và phương án đang chọn hiện tại
    rec_opt = next((o for o in serialized_options if o["is_recommended"]), None)
    sel_opt = next((o for o in serialized_options if o["is_selected"]), None)
    res["agent_recommendation"] = (
        {
            **_option_summary_payload(rec_opt),
            "summary_at_creation": req.get("summary"),
        }
        if rec_opt is not None
        else None
    )
    if sel_opt is not None:
        stockout_d = _parse_iso_date(req.get("stockout_date_estimate"))
        sel_eta = _parse_iso_date(sel_opt.get("eta_date"))
        days_late_vs_stockout = (sel_eta - stockout_d).days if (sel_eta and stockout_d) else None
        valid_with_eta = [
            o for o in serialized_options
            if o["compliance_status"] != "BLOCKED" and _parse_iso_date(o.get("eta_date")) is not None
        ]
        earliest_opt = (
            min(valid_with_eta, key=lambda o: (_parse_iso_date(o["eta_date"]), o["id"]))
            if valid_with_eta
            else None
        )
        earliest_eta = _parse_iso_date(earliest_opt["eta_date"]) if earliest_opt else None
        is_earliest_valid = bool(
            earliest_eta is not None and sel_eta is not None and sel_eta <= earliest_eta
        )
        earliest_valid = (
            {
                "option_id": earliest_opt["id"],
                "supplier_id": earliest_opt["supplier_id"],
                "supplier_name": earliest_opt["supplier_name"],
                "eta_date": earliest_opt["eta_date"],
            }
            if earliest_opt is not None
            else None
        )
        last_chg = serialized_changes[-1] if serialized_changes else None
        res["current_selection"] = {
            **_option_summary_payload(sel_opt),
            "days_late_vs_stockout": days_late_vs_stockout,
            "is_earliest_valid": is_earliest_valid,
            "earliest_valid": earliest_valid,
            "changed_by": (last_chg["changed_by_name"] or last_chg["changed_by_email"]) if last_chg else None,
            "changed_by_email": last_chg["changed_by_email"] if last_chg else None,
            "changed_at": last_chg["changed_at"] if last_chg else None,
            "reason": last_chg["reason"] if last_chg else None,
        }
    else:
        res["current_selection"] = None

    # A5: Đính kèm agent_trace theo quyền xem phiếu, không phụ thuộc quyền xem phiên hay trạng thái xóa mềm
    created_run_id = req.get("created_by_run_id")
    if created_run_id is not None:
        run_rows = execute_sql(
            "SELECT id, final_answer FROM agent_runs WHERE id = %(rid)s",
            {"rid": int(created_run_id)},
        )
        if run_rows:
            tcalls = execute_sql(
                """SELECT seq, tool_name, arguments, result
                   FROM agent_tool_calls
                   WHERE run_id = %(rid)s
                     AND tool_name IN ('get_forecasts_summary', 'evaluate_supplier_options')
                   ORDER BY seq ASC""",
                {"rid": int(created_run_id)},
            )
            for tc in tcalls:
                for field_name in ("arguments", "result"):
                    if isinstance(tc.get(field_name), str):
                        try:
                            tc[field_name] = json.loads(tc[field_name])
                        except Exception:
                            pass
            fc_tc = next((tc for tc in tcalls if tc["tool_name"] == "get_forecasts_summary"), None)
            ev_tc = next((tc for tc in tcalls if tc["tool_name"] == "evaluate_supplier_options"), None)
            res["agent_trace"] = {
                "agent_run_id": int(created_run_id),
                "final_answer": run_rows[0].get("final_answer"),
                "tool_calls": tcalls,
                "get_forecasts_summary": (
                    {"arguments": fc_tc["arguments"], "result": fc_tc["result"]} if fc_tc else None
                ),
                "evaluate_supplier_options": (
                    {"arguments": ev_tc["arguments"], "result": ev_tc["result"]} if ev_tc else None
                ),
            }
        else:
            res["agent_trace"] = None
    else:
        res["agent_trace"] = None

    return res


@router.post("/{id}/select-option", summary="Đổi phương án được chọn trên phiếu theo ảnh chụp (PURCHASER/MANAGER/ADMIN)")
def select_request_option(
    id: int,
    body: SelectOptionRequest,
    current_user: Dict[str, Any] = Depends(require_role("PURCHASER", "MANAGER", "ADMIN")),
):
    from backend.agent.tools.purchase_request import _ensure_schema_migrations

    _ensure_schema_migrations()
    user_role = str(current_user.get("role") or "").upper()
    if user_role == "PURCHASER":
        allowed_select_statuses = ["DRAFT", "REVISION_REQUESTED"]
    else:
        base_allowed = list(get_setting("approval.select_option_statuses") or ["DRAFT", "PENDING_APPROVAL"])
        allowed_select_statuses = list(dict.fromkeys(base_allowed + ["REVISION_REQUESTED"]))

    with get_db() as session:
        req = _lock_request_or_404(session, id)

        all_opts = session.execute(
            text(
                """SELECT o.*, s.code AS supplier_code, s.name AS supplier_name
                   FROM purchase_request_options o
                   JOIN suppliers s ON s.id = o.supplier_id
                   WHERE o.purchase_request_id = %(req_id)s
                   ORDER BY o.id ASC
                   FOR UPDATE OF o"""
            ),
            {"req_id": id},
        ).cursor.fetchall()
        if not all_opts:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="phiếu lập trước khi có ảnh chụp phương án",
            )

        if req["status"] not in allowed_select_statuses:
            allowed_txt = " hoặc ".join(allowed_select_statuses)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Chỉ phiếu ở trạng thái {allowed_txt} mới có thể đổi phương án (trạng thái hiện tại: {req['status']})",
            )

        to_opt = next((o for o in all_opts if int(o["id"]) == int(body.option_id)), None)
        if to_opt is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Không tìm thấy phương án id={body.option_id} thuộc phiếu id={id}",
            )

        if to_opt["compliance_status"] == "BLOCKED":
            checks = to_opt.get("compliance_checks")
            if isinstance(checks, str):
                try:
                    checks = json.loads(checks)
                except Exception:
                    checks = []
            hard_msgs = [
                c.get("message_vi")
                for c in (checks or [])
                if isinstance(c, dict) and c.get("severity") == "HARD" and c.get("message_vi")
            ]
            detail_msg = (
                f"Không thể chọn phương án bị chặn ({to_opt['supplier_name']}): "
                + ("; ".join(hard_msgs) if hard_msgs else "vi phạm điều khoản hợp đồng")
            )
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=detail_msg,
            )

        clean_reason, reason_err = validate_reason_length(body.reason)
        if reason_err:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=reason_err,
            )

        if bool(to_opt["is_selected"]):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Phương án này đang được chọn.",
            )

        from_opt = next((o for o in all_opts if bool(o["is_selected"])), None)
        if from_opt is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Phiếu chưa có phương án đang chọn hợp lệ trong ảnh chụp.",
            )

        to_total = round(float(to_opt["total_after_discount"]), 2)
        to_unit_price = round(float(to_opt["unit_price"]), 2)
        to_qty = int(to_opt["qty"])
        to_eta = to_opt["eta_date"]
        to_score = float(to_opt["score"]) if to_opt.get("score") is not None else None
        to_sup_id = int(to_opt["supplier_id"])

        # Đổi cờ is_selected (tắt cũ trước vì có unique partial index)
        session.execute(
            text("UPDATE purchase_request_options SET is_selected = FALSE WHERE id = %(fid)s"),
            {"fid": int(from_opt["id"])},
        )
        session.execute(
            text("UPDATE purchase_request_options SET is_selected = TRUE WHERE id = %(tid)s"),
            {"tid": int(to_opt["id"])},
        )

        # Cập nhật tổng tiền phiếu theo ảnh chụp (không tính lại)
        session.execute(
            text("UPDATE purchase_requests SET total_value = %(tot)s WHERE id = %(rid)s"),
            {"tot": to_total, "rid": id},
        )

        # Cập nhật dòng phiếu theo ảnh chụp
        session.execute(
            text("UPDATE purchase_request_lines SET is_selected = FALSE WHERE request_id = %(rid)s"),
            {"rid": id},
        )
        existing_lines = session.execute(
            text(
                """SELECT id, product_id, location_id, supplier_id, option_type, forecast_run_id
                   FROM purchase_request_lines
                   WHERE request_id = %(rid)s
                   ORDER BY id ASC"""
            ),
            {"rid": id},
        ).cursor.fetchall()

        match_line = next((l for l in existing_lines if int(l["supplier_id"]) == to_sup_id), None)
        if match_line is not None:
            session.execute(
                text(
                    """UPDATE purchase_request_lines
                       SET qty = %(qty)s,
                           unit_price = %(up)s,
                           needed_by_date = %(eta)s,
                           expected_delivery_date = %(eta)s,
                           score = %(score)s,
                           is_selected = TRUE
                       WHERE id = %(lid)s"""
                ),
                {
                    "qty": to_qty,
                    "up": to_unit_price,
                    "eta": to_eta,
                    "score": to_score,
                    "lid": int(match_line["id"]),
                },
            )
        elif existing_lines:
            ref_line = existing_lines[0]
            session.execute(
                text(
                    """INSERT INTO purchase_request_lines (
                           request_id, product_id, location_id, supplier_id,
                           option_type, qty, unit_price, needed_by_date, expected_delivery_date,
                           is_recommended, is_selected, score, reason, forecast_run_id
                       ) VALUES (
                           %(rid)s, %(pid)s, %(lid)s, %(sid)s,
                           'MANUAL', %(qty)s, %(up)s, %(eta)s, %(eta)s,
                           FALSE, TRUE, %(score)s, %(reason)s, %(frid)s
                       )"""
                ),
                {
                    "rid": id,
                    "pid": int(ref_line["product_id"]),
                    "lid": int(ref_line["location_id"]),
                    "sid": to_sup_id,
                    "qty": to_qty,
                    "up": to_unit_price,
                    "eta": to_eta,
                    "score": to_score,
                    "reason": clean_reason,
                    "frid": ref_line.get("forecast_run_id"),
                },
            )

        chg_res = session.execute(
            text(
                """INSERT INTO purchase_request_option_changes
                     (purchase_request_id, from_option_id, to_option_id, changed_by, reason)
                   VALUES (%(rid)s, %(fid)s, %(tid)s, %(uid)s, %(reason)s)
                   RETURNING id, changed_at"""
            ),
            {
                "rid": id,
                "fid": int(from_opt["id"]),
                "tid": int(to_opt["id"]),
                "uid": int(current_user["id"]),
                "reason": clean_reason,
            },
        ).cursor.fetchone()

    to_opt_ser = _serialize_pr_option({**to_opt, "is_selected": True})
    return {
        "purchase_request_id": id,
        "from_option_id": int(from_opt["id"]),
        "to_option_id": int(to_opt["id"]),
        "total_value": to_total,
        "selected_option": to_opt_ser,
        "change": {
            "id": int(chg_res["id"]),
            "purchase_request_id": id,
            "from_option_id": int(from_opt["id"]),
            "to_option_id": int(to_opt["id"]),
            "changed_by": int(current_user["id"]),
            "reason": clean_reason,
            "changed_at": chg_res["changed_at"].isoformat() if hasattr(chg_res["changed_at"], "isoformat") else chg_res["changed_at"],
        },
    }


def _sync_linked_alerts_in_tx(session: Any, request_id: int, target_status: str) -> None:
    """Đồng bộ trạng thái stock_alerts liên kết với các dòng của phiếu trong cùng transaction."""
    if target_status == "IN_REVIEW":
        session.execute(
            text(
                """UPDATE stock_alerts sa
                   SET status = 'IN_REVIEW'
                   WHERE sa.status = 'OPEN'
                     AND (
                         sa.id IN (SELECT alert_id FROM purchase_request_lines WHERE request_id = %(rid)s AND alert_id IS NOT NULL)
                         OR (sa.product_id, sa.location_id) IN (
                             SELECT product_id, location_id FROM purchase_request_lines WHERE request_id = %(rid)s
                         )
                     )"""
            ),
            {"rid": request_id},
        )
    elif target_status == "RESOLVED":
        session.execute(
            text(
                """UPDATE stock_alerts sa
                   SET status = 'RESOLVED'
                   WHERE sa.status IN ('OPEN', 'IN_REVIEW')
                     AND (
                         sa.id IN (SELECT alert_id FROM purchase_request_lines WHERE request_id = %(rid)s AND alert_id IS NOT NULL)
                         OR (sa.product_id, sa.location_id) IN (
                             SELECT product_id, location_id FROM purchase_request_lines WHERE request_id = %(rid)s
                         )
                     )"""
            ),
            {"rid": request_id},
        )
    elif target_status == "OPEN":
        session.execute(
            text(
                """UPDATE stock_alerts sa
                   SET status = 'OPEN'
                   WHERE sa.status = 'IN_REVIEW'
                     AND (
                         sa.id IN (SELECT alert_id FROM purchase_request_lines WHERE request_id = %(rid)s AND alert_id IS NOT NULL)
                         OR (sa.product_id, sa.location_id) IN (
                             SELECT product_id, location_id FROM purchase_request_lines WHERE request_id = %(rid)s
                         )
                     )
                     AND NOT EXISTS (
                         SELECT 1
                         FROM purchase_requests pr2
                         JOIN purchase_request_lines prl2 ON prl2.request_id = pr2.id
                         WHERE pr2.id <> %(rid)s
                           AND pr2.status = 'PENDING_APPROVAL'
                           AND EXISTS (SELECT 1 FROM purchase_request_options o2 WHERE o2.purchase_request_id = pr2.id)
                           AND prl2.product_id = sa.product_id
                           AND prl2.location_id = sa.location_id
                     )"""
            ),
            {"rid": request_id},
        )


@router.post("/{id}/submit", summary="Gửi duyệt phiếu đề xuất (DRAFT -> PENDING_APPROVAL)")
def submit_request(
    id: int,
    current_user: Dict[str, Any] = Depends(require_role("PURCHASER", "MANAGER", "ADMIN")),
):
    now = dt.datetime.now(dt.timezone.utc)
    with get_db() as session:
        req = _lock_request_or_404(session, id)
        if req["status"] not in ("DRAFT", "REVISION_REQUESTED"):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Chỉ phiếu ở trạng thái DRAFT hoặc REVISION_REQUESTED mới có thể gửi duyệt (trạng thái hiện tại: {req['status']})",
            )

        dup_pending = session.execute(
            text(
                """SELECT pr.code, p.sku_code, l.code AS store_code
                   FROM purchase_requests pr
                   JOIN purchase_request_lines prl ON prl.request_id = pr.id
                   JOIN products p ON p.id = prl.product_id
                   JOIN locations l ON l.id = prl.location_id
                   WHERE pr.id <> %(rid)s
                     AND pr.status = 'PENDING_APPROVAL'
                     AND EXISTS (SELECT 1 FROM purchase_request_options o WHERE o.purchase_request_id = pr.id)
                     AND (prl.product_id, prl.location_id) IN (
                         SELECT product_id, location_id FROM purchase_request_lines WHERE request_id = %(rid)s
                     )
                   ORDER BY pr.id DESC
                   LIMIT 1"""
            ),
            {"rid": id},
        ).cursor.fetchone()
        if dup_pending:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Đã có phiếu {dup_pending['code']} đang chờ phê duyệt cho "
                    f"{dup_pending['sku_code']} tại {dup_pending['store_code']}."
                ),
            )

        snap_json = _build_snapshot(req, session=session)
        session.execute(
            text(
                """UPDATE purchase_requests
                   SET status = 'PENDING_APPROVAL', submitted_at = %(now)s
                   WHERE id = %(id)s"""
            ),
            {"now": now, "id": id},
        )
        session.execute(
            text(
                """INSERT INTO request_decisions (request_id, actor_id, action, reason, snapshot, created_at)
                   VALUES (%(req_id)s, %(actor_id)s, 'SUBMIT', NULL, %(snap)s::jsonb, %(now)s)"""
            ),
            {
                "req_id": id,
                "actor_id": current_user["id"],
                "snap": snap_json,
                "now": now,
            },
        )
        _sync_linked_alerts_in_tx(session, id, "IN_REVIEW")

    return {
        "id": req["id"],
        "code": req["code"],
        "status": "PENDING_APPROVAL",
        "submitted_at": now,
    }


@router.post("/{id}/approve", summary="Phê duyệt phiếu đề xuất (PENDING_APPROVAL -> APPROVED)")
def approve_request(
    id: int,
    body: ApproveRequest = ApproveRequest(),
    current_user: Dict[str, Any] = Depends(require_role("MANAGER", "ADMIN")),
):
    now = dt.datetime.now(dt.timezone.utc)
    with get_db() as session:
        req = _lock_request_or_404(session, id)
        if req["status"] != "PENDING_APPROVAL":
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Chỉ phiếu ở trạng thái PENDING_APPROVAL mới có thể phê duyệt (trạng thái hiện tại: {req['status']})",
            )

        actor_id = current_user["id"]
        submit_decision = session.execute(
            text(
                """SELECT actor_id
                   FROM request_decisions
                   WHERE request_id = %(rid)s AND action = 'SUBMIT'
                   ORDER BY created_at DESC, id DESC
                   LIMIT 1"""
            ),
            {"rid": id},
        ).cursor.fetchone()
        last_submitter_id = submit_decision.get("actor_id") if isinstance(submit_decision, dict) else None

        if (
            req.get("created_by") == actor_id
            or req.get("created_by_user") == actor_id
            or req.get("submitted_by") == actor_id
            or (last_submitter_id is not None and int(last_submitter_id) == int(actor_id))
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Kiểm soát nội bộ: Người lập hoặc người gửi duyệt không được tự phê duyệt phiếu của chính mình.",
            )

        blocked_opt = session.execute(
            text(
                """SELECT o.id, s.name AS supplier_name
                   FROM purchase_request_options o
                   JOIN suppliers s ON s.id = o.supplier_id
                   WHERE o.purchase_request_id = %(rid)s
                     AND o.is_selected = TRUE
                     AND o.compliance_status = 'BLOCKED'
                   LIMIT 1"""
            ),
            {"rid": id},
        ).cursor.fetchone()
        if blocked_opt:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Không thể phê duyệt phiếu có phương án đang chọn bị chặn theo hợp đồng ({blocked_opt['supplier_name']}).",
            )

        override_text = (body.override_reason or "").strip()
        has_invalid_forecast = req.get("forecast_valid") is False
        if not has_invalid_forecast:
            inv_fc = session.execute(
                text(
                    """SELECT fr.id, fr.is_valid
                       FROM forecast_runs fr
                       WHERE fr.is_valid = FALSE
                         AND EXISTS (
                             SELECT 1 FROM purchase_request_lines l_fc
                             WHERE l_fc.request_id = %(rid)s AND l_fc.forecast_run_id = fr.id
                         )
                       LIMIT 1"""
                ),
                {"rid": id},
            ).cursor.fetchone()
            has_invalid_forecast = isinstance(inv_fc, dict) and inv_fc.get("is_valid") is False

        if has_invalid_forecast and not override_text:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Phiếu dựa trên dự báo không hợp lệ; vui lòng cung cấp override_reason để phê duyệt ngoại lệ.",
            )

        req_biz_date = _parse_iso_date(req.get("business_date"))
        if req_biz_date is not None and not (body.allow_stale_quote or override_text):
            stale_line = session.execute(
                text(
                    """SELECT sq.id AS quote_id, sq.valid_to
                       FROM purchase_request_lines prl
                       JOIN supplier_quotes sq ON sq.id = prl.quote_id
                       WHERE prl.request_id = %(rid)s
                         AND (prl.is_selected = TRUE OR prl.is_recommended = TRUE)
                         AND sq.valid_to IS NOT NULL
                         AND sq.valid_to < %(biz)s::date
                       ORDER BY prl.is_selected DESC, prl.id ASC
                       LIMIT 1"""
                ),
                {"rid": id, "biz": req_biz_date},
            ).cursor.fetchone()
            if stale_line:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=(
                        f"Báo giá #{stale_line['quote_id']} của phương án đang chọn đã hết hạn ({stale_line['valid_to']}); "
                        "vui lòng cập nhật báo giá mới hoặc nhập override_reason để phê duyệt ngoại lệ."
                    ),
                )

        effective_reason = override_text if override_text else body.reason
        snap_json = _build_snapshot(req, session=session)
        session.execute(
            text(
                """UPDATE purchase_requests
                   SET status = 'APPROVED', decided_at = %(now)s, decided_by = %(actor_id)s
                   WHERE id = %(id)s"""
            ),
            {"now": now, "actor_id": current_user["id"], "id": id},
        )
        session.execute(
            text(
                """INSERT INTO request_decisions (request_id, actor_id, action, reason, snapshot, created_at)
                   VALUES (%(req_id)s, %(actor_id)s, 'APPROVE', %(reason)s, %(snap)s::jsonb, %(now)s)"""
            ),
            {
                "req_id": id,
                "actor_id": current_user["id"],
                "reason": effective_reason,
                "snap": snap_json,
                "now": now,
            },
        )
        _sync_linked_alerts_in_tx(session, id, "RESOLVED")
        created_pos = create_pos_from_approved_pr_in_tx(
            session=session,
            req=req,
            actor_id=int(current_user["id"]),
            now=now,
        )

    return {
        "id": req["id"],
        "code": req["code"],
        "status": "APPROVED",
        "decided_at": now,
        "purchase_orders": created_pos,
        "po_number": created_pos[0]["po_number"] if created_pos else None,
    }


@router.post("/{id}/reject", summary="Từ chối phiếu đề xuất (PENDING_APPROVAL -> REJECTED)")
def reject_request(
    id: int,
    body: ReasonRequiredRequest,
    current_user: Dict[str, Any] = Depends(require_role("MANAGER", "ADMIN")),
):
    clean_reason, reason_err = validate_reason_length(body.reason)
    if reason_err:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=reason_err,
        )

    now = dt.datetime.now(dt.timezone.utc)
    with get_db() as session:
        req = _lock_request_or_404(session, id)
        if req["status"] != "PENDING_APPROVAL":
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Chỉ phiếu ở trạng thái PENDING_APPROVAL mới có thể từ chối (trạng thái hiện tại: {req['status']})",
            )

        snap_json = _build_snapshot(req, session=session)
        session.execute(
            text(
                """UPDATE purchase_requests
                   SET status = 'REJECTED', decided_at = %(now)s, decided_by = %(actor_id)s
                   WHERE id = %(id)s"""
            ),
            {"now": now, "actor_id": current_user["id"], "id": id},
        )
        session.execute(
            text(
                """INSERT INTO request_decisions (request_id, actor_id, action, reason, snapshot, created_at)
                   VALUES (%(req_id)s, %(actor_id)s, 'REJECT', %(reason)s, %(snap)s::jsonb, %(now)s)"""
            ),
            {
                "req_id": id,
                "actor_id": current_user["id"],
                "reason": clean_reason,
                "snap": snap_json,
                "now": now,
            },
        )
        _sync_linked_alerts_in_tx(session, id, "OPEN")

    return {
        "id": req["id"],
        "code": req["code"],
        "status": "REJECTED",
        "decided_at": now,
    }


@router.post("/{id}/revise", summary="Yêu cầu sửa đổi phiếu (PENDING_APPROVAL -> DRAFT)")
def revise_request(
    id: int,
    body: ReasonRequiredRequest,
    current_user: Dict[str, Any] = Depends(require_role("MANAGER", "ADMIN")),
):
    clean_reason, reason_err = validate_reason_length(body.reason)
    if reason_err:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=reason_err,
        )

    now = dt.datetime.now(dt.timezone.utc)
    with get_db() as session:
        req = _lock_request_or_404(session, id)
        if req["status"] != "PENDING_APPROVAL":
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Chỉ phiếu ở trạng thái PENDING_APPROVAL mới có thể yêu cầu sửa đổi (trạng thái hiện tại: {req['status']})",
            )

        snap_json = _build_snapshot(req, session=session)
        session.execute(
            text("UPDATE purchase_requests SET status = 'DRAFT' WHERE id = %(id)s"),
            {"id": id},
        )
        session.execute(
            text(
                """INSERT INTO request_decisions (request_id, actor_id, action, reason, snapshot, created_at)
                   VALUES (%(req_id)s, %(actor_id)s, 'REQUEST_CHANGES', %(reason)s, %(snap)s::jsonb, %(now)s)"""
            ),
            {
                "req_id": id,
                "actor_id": current_user["id"],
                "reason": clean_reason,
                "snap": snap_json,
                "now": now,
            },
        )
        _sync_linked_alerts_in_tx(session, id, "OPEN")

    return {
        "id": req["id"],
        "code": req["code"],
        "status": "DRAFT",
    }


@router.patch("/{id}/lines/{line_id}", summary="Chỉnh sửa dòng phiếu (DRAFT / REVISION_REQUESTED)")
def edit_request_line(
    id: int,
    line_id: int,
    body: EditLineRequest,
    current_user: Dict[str, Any] = Depends(require_role("PURCHASER", "ADMIN")),
):
    clean_reason = body.reason.strip()
    if not clean_reason:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Lý do chỉnh sửa dòng phiếu không được để trống.",
        )
    if body.qty is None and body.supplier_id is None and body.quote_id is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Cần cung cấp ít nhất một trường cần sửa (qty, supplier_id hoặc quote_id).",
        )

    now = dt.datetime.now(dt.timezone.utc)
    with get_db() as session:
        req = _lock_request_or_404(session, id)
        if req["status"] not in ("DRAFT", "REVISION_REQUESTED"):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Chỉ được sửa dòng phiếu khi ở trạng thái DRAFT hoặc REVISION_REQUESTED (hiện tại: {req['status']})",
            )

        line = session.execute(
            text("SELECT * FROM purchase_request_lines WHERE id = %(lid)s AND request_id = %(rid)s"),
            {"lid": line_id, "rid": id},
        ).cursor.fetchone()
        if not line:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Không tìm thấy dòng phiếu #{line_id}")

        new_qty = int(round(float(body.qty))) if body.qty is not None else int(round(float(line.get("qty") or 1)))
        new_supplier_id = body.supplier_id if body.supplier_id is not None else line.get("supplier_id")
        new_quote_id = body.quote_id if body.quote_id is not None else line.get("quote_id")
        unit_price = float(line.get("unit_price") or 0)
        new_line_total = round(new_qty * unit_price, 4)

        session.execute(
            text(
                """UPDATE purchase_request_lines
                   SET qty = %(qty)s,
                       supplier_id = %(sid)s,
                       quote_id = %(qid)s
                   WHERE id = %(lid)s"""
            ),
            {
                "qty": new_qty,
                "sid": new_supplier_id,
                "qid": new_quote_id,
                "lid": line_id,
            },
        )
        session.execute(
            text(
                """UPDATE purchase_requests
                   SET total_value = COALESCE((
                       SELECT SUM(qty * unit_price)
                       FROM purchase_request_lines
                       WHERE request_id = %(rid)s
                         AND (
                             is_selected = TRUE
                             OR (
                                 NOT EXISTS (SELECT 1 FROM purchase_request_lines l2 WHERE l2.request_id = %(rid)s AND l2.is_selected = TRUE)
                                 AND is_recommended = TRUE
                             )
                         )
                   ), %(fallback_tot)s)
                   WHERE id = %(rid)s"""
            ),
            {"rid": id, "fallback_tot": round(new_line_total, 2)},
        )
        snap_json = _build_snapshot(req, session=session)
        session.execute(
            text(
                """INSERT INTO request_decisions (request_id, actor_id, action, reason, snapshot, created_at)
                   VALUES (%(req_id)s, %(actor_id)s, 'EDIT_LINE', %(reason)s, %(snap)s::jsonb, %(now)s)"""
            ),
            {
                "req_id": id,
                "actor_id": current_user["id"],
                "reason": clean_reason,
                "snap": snap_json,
                "now": now,
            },
        )

    return {
        "id": req["id"],
        "line_id": line_id,
        "qty": new_qty,
        "supplier_id": new_supplier_id,
        "quote_id": new_quote_id,
        "line_total": new_line_total,
        "status": req["status"],
    }


@router.post("/{id}/cancel", summary="Hủy phiếu đề xuất (DRAFT / REVISION_REQUESTED / PENDING_APPROVAL -> CANCELLED)")
def cancel_request(
    id: int,
    body: ReasonRequiredRequest,
    current_user: Dict[str, Any] = Depends(require_role("PURCHASER", "ADMIN")),
):
    clean_reason = body.reason.strip()
    if not clean_reason:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Lý do hủy phiếu không được để trống.",
        )

    now = dt.datetime.now(dt.timezone.utc)
    with get_db() as session:
        req = _lock_request_or_404(session, id)
        if req["status"] not in ("DRAFT", "REVISION_REQUESTED", "PENDING_APPROVAL"):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Không thể hủy phiếu ở trạng thái {req['status']}",
            )

        snap_json = _build_snapshot(req, session=session)
        session.execute(
            text(
                """UPDATE purchase_requests
                   SET status = 'CANCELLED', decided_at = %(now)s, decided_by = %(actor_id)s
                   WHERE id = %(id)s"""
            ),
            {"now": now, "actor_id": current_user["id"], "id": id},
        )
        session.execute(
            text(
                """INSERT INTO request_decisions (request_id, actor_id, action, reason, snapshot, created_at)
                   VALUES (%(req_id)s, %(actor_id)s, 'CANCEL', %(reason)s, %(snap)s::jsonb, %(now)s)"""
            ),
            {
                "req_id": id,
                "actor_id": current_user["id"],
                "reason": clean_reason,
                "snap": snap_json,
                "now": now,
            },
        )
        _sync_linked_alerts_in_tx(session, id, "OPEN")

    return {
        "id": req["id"],
        "code": req["code"],
        "status": "CANCELLED",
        "decided_at": now,
    }


@router.get("/{id}/decisions", summary="Lấy lịch sử quyết định của phiếu")
def get_request_decisions(
    id: int,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    _get_request_or_404(id)
    rows = execute_sql(
        """SELECT rd.id, rd.action, rd.reason,
                  u.email AS actor_email, u.role AS actor_role,
                  rd.created_at, rd.snapshot
           FROM request_decisions rd
           JOIN users u ON rd.actor_id = u.id
           WHERE rd.request_id = %(req_id)s
           ORDER BY rd.created_at ASC""",
        {"req_id": id},
    )
    return rows


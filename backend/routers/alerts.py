import datetime as dt
import json
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from backend.core.business_date import get_active_forecast_run, resolve_business_date
from backend.core.database import execute_sql, get_db, text
from backend.core.lead_time import preload_scan_cache
from backend.core.security import get_current_user, require_role
from backend.core.settings import _open_alert_counts_db, get_current_settings_version
from backend.agent.tools.stock_risk import get_stock_risk

router = APIRouter(prefix="/api/alerts", tags=["Stock Alerts"])

_SEVERITY_RANK: Dict[str, int] = {"LOW": 1, "MEDIUM": 2, "HIGH": 3}


class DismissRequest(BaseModel):
    reason: Optional[str] = Field(None, description="Lý do hủy/bỏ qua cảnh báo")
    snooze_days: int = Field(7, ge=1, le=90, description="Số ngày tạm ẩn cảnh báo tính từ ngày nghiệp vụ")


def _parse_alert_details(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return dict(parsed) if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _is_snoozed_dismissal(
    dismissed_row: Optional[Dict[str, Any]],
    biz_date_str: str,
    new_alert_type: str,
    new_severity: str,
) -> bool:
    """Trả về True nếu cảnh báo DISMISSED vẫn còn trong hạn snooze và mức rủi ro không tăng nặng."""
    if not dismissed_row:
        return False
    det = _parse_alert_details(dismissed_row.get("details"))
    dismissal = det.get("dismissal")
    if not isinstance(dismissal, dict):
        return False
    snooze_until = str(dismissal.get("snooze_until") or "")[:10]
    cur_biz = str(biz_date_str or "")[:10]
    if not snooze_until or not cur_biz or cur_biz > snooze_until:
        return False

    old_type = str(dismissal.get("alert_type_at_dismiss") or dismissed_row.get("alert_type") or "").upper()
    old_sev = str(dismissal.get("severity_at_dismiss") or dismissed_row.get("severity") or "").upper()
    if str(new_alert_type).upper() != old_type:
        return False
    if _SEVERITY_RANK.get(str(new_severity).upper(), 0) > _SEVERITY_RANK.get(old_sev, 0):
        return False
    return True


def sync_alert_for_pair(product_id: int, location_id: int) -> Optional[Dict[str, Any]]:
    """Đồng bộ tức thì trạng thái stock_alerts cho 1 cặp (product_id, location_id) sau khi đổi tồn kho/nhập kho."""
    try:
        risk = get_stock_risk(int(product_id), int(location_id))
    except Exception:
        return None
    if not isinstance(risk, dict) or "error" in risk:
        return None

    eff_ver = get_current_settings_version()
    risk_level = risk.get("risk_level", "NONE")
    alert_type = risk.get("risk_type", "SHORTAGE")
    if alert_type not in ("SHORTAGE", "EXCESS"):
        alert_type = "SHORTAGE"

    with get_db() as session:
        existing = session.execute(
            text(
                """SELECT id FROM stock_alerts
                   WHERE product_id = %(p)s AND location_id = %(l)s AND status IN ('OPEN', 'IN_REVIEW')
                   ORDER BY id DESC LIMIT 1"""
            ),
            {"p": int(product_id), "l": int(location_id)},
        ).cursor.fetchone()

        if risk_level == "NONE":
            if existing:
                session.execute(
                    text("UPDATE stock_alerts SET status = 'RESOLVED', settings_version = %(sver)s WHERE id = %(id)s"),
                    {"sver": eff_ver, "id": int(existing["id"])},
                )
            return {"status": "RESOLVED", "risk_level": "NONE"}

        proj_date = None if alert_type == "EXCESS" else risk.get("projected_stockout_date")
        on_hand_val = risk.get("on_hand", 0)
        on_order_val = risk.get("on_order", 0)
        details = {
            "on_hand": on_hand_val,
            "reorder_point": risk.get("reorder_point", 0),
            "days_of_cover": risk.get("days_of_cover", 0),
            "on_hand_cover_days": risk.get("days_of_cover", 0),
            "days_of_supply": risk.get("days_of_supply"),
            "days_of_supply_display": risk.get("days_of_supply_display"),
            "excess_qty": risk.get("excess_qty", 0),
            "reduce_qty": risk.get("reduce_qty", 0),
            "suggested_action": risk.get("suggested_action"),
            "avg_daily_demand": risk.get("avg_daily_demand_28d", 0),
            "on_order": on_order_val,
            "net_inventory": risk.get("net_inventory", on_hand_val + on_order_val),
            "lead_time_days": risk.get("lead_time_days"),
            "lead_time_source": risk.get("lead_time_source"),
            "recommended_option": risk.get("recommended_option"),
            "default_supplier": risk.get("default_supplier"),
            "mean_total_lead": risk.get("mean_total_lead"),
            "safety_stock": risk.get("safety_stock", 0),
            "order_up_to": risk.get("order_up_to", 0),
            "recommended_qty": 0 if alert_type == "EXCESS" else risk.get("recommended_qty", 0),
            "basis": risk.get("demand_basis"),
            "forecast_run_id": risk.get("forecast_run_id"),
            "safety_days": risk.get("safety_days"),
            "risk_reason": risk.get("risk_reason"),
            "qty_note": risk.get("qty_note"),
        }
        details_json = json.dumps(details, ensure_ascii=False)
        if existing:
            session.execute(
                text(
                    """UPDATE stock_alerts
                       SET severity = %(sev)s, alert_type = %(atype)s, projected_date = %(pdate)s,
                           details = %(det)s::jsonb, settings_version = %(sver)s, status = 'OPEN'
                       WHERE id = %(id)s"""
                ),
                {"sev": risk_level, "atype": alert_type, "pdate": proj_date, "det": details_json, "sver": eff_ver, "id": int(existing["id"])},
            )
        else:
            session.execute(
                text(
                    """INSERT INTO stock_alerts (product_id, location_id, alert_type, severity, projected_date, details, status, settings_version, detected_at)
                       VALUES (%(p)s, %(l)s, %(atype)s, %(sev)s, %(pdate)s, %(det)s::jsonb, 'OPEN', %(sver)s, now())"""
                ),
                {"p": int(product_id), "l": int(location_id), "atype": alert_type, "sev": risk_level, "pdate": proj_date, "det": details_json, "sver": eff_ver},
            )
    return {"status": "OPEN", "alert_type": alert_type, "risk_level": risk_level}


def get_alerts_settings_version() -> int:
    rows = execute_sql(
        "SELECT MIN(settings_version) AS v FROM stock_alerts WHERE status = 'OPEN'",
        {},
    )
    if rows and rows[0].get("v") is not None:
        return int(rows[0]["v"])
    return get_current_settings_version()


@router.get("", summary="Lấy danh sách cảnh báo tồn kho")
def list_alerts(
    status: Optional[str] = Query(None, description="Lọc theo status: OPEN, IN_REVIEW, RESOLVED, DISMISSED"),
    severity: Optional[str] = Query(None, description="Lọc theo mức độ nghiêm trọng: LOW, MEDIUM, HIGH"),
    alert_type: Optional[str] = Query(None, description="Lọc theo loại: SHORTAGE, EXCESS"),
    location: Optional[str] = Query(None, description="Lọc theo mã cửa hàng"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    count_rows = execute_sql(
        """SELECT COUNT(*) AS cnt
           FROM stock_alerts sa
           JOIN locations l ON sa.location_id = l.id
           WHERE (%(st)s::text IS NULL OR sa.status = %(st)s)
             AND (%(sev)s::text IS NULL OR sa.severity = %(sev)s)
             AND (%(atype)s::text IS NULL OR sa.alert_type = %(atype)s)
             AND (%(loc)s::text IS NULL OR l.code = %(loc)s)""",
        {"st": status, "sev": severity, "atype": alert_type, "loc": location},
    )
    total = count_rows[0]["cnt"] if count_rows else 0

    items = execute_sql(
        """SELECT sa.id, sa.product_id, sa.location_id, p.sku_code, l.code AS store_code,
                  sa.alert_type, sa.severity, sa.status, sa.settings_version,
                  sa.projected_date, sa.detected_at, sa.details,
                  ss.forecast_method, ss.data_status, ss.has_inventory,
                  ss.history_days, ss.lag_days, ss.note AS series_note
           FROM stock_alerts sa
           JOIN products p ON sa.product_id = p.id
           JOIN locations l ON sa.location_id = l.id
           LEFT JOIN series_state ss ON ss.product_id = sa.product_id AND ss.location_id = sa.location_id
           WHERE (%(st)s::text IS NULL OR sa.status = %(st)s)
             AND (%(sev)s::text IS NULL OR sa.severity = %(sev)s)
             AND (%(atype)s::text IS NULL OR sa.alert_type = %(atype)s)
             AND (%(loc)s::text IS NULL OR l.code = %(loc)s)
           ORDER BY sa.id DESC
           LIMIT %(limit)s OFFSET %(offset)s""",
        {"st": status, "sev": severity, "atype": alert_type, "loc": location, "limit": limit, "offset": offset},
    )
    return {
        "total": total,
        "items": items,
        "settings_version": get_alerts_settings_version(),
        "current_settings_version": get_current_settings_version(),
    }


@router.get("/{id}", summary="Lấy chi tiết cảnh báo kèm dự báo nhu cầu")
def get_alert_detail(
    id: int,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    rows = execute_sql(
        """SELECT sa.id, sa.product_id, sa.location_id, p.sku_code, l.code AS store_code,
                  sa.alert_type, sa.severity, sa.status,
                  sa.projected_date, sa.detected_at, sa.details, sa.run_id,
                  ss.forecast_method, ss.data_status, ss.has_inventory,
                  ss.history_days, ss.lag_days, ss.note AS series_note
           FROM stock_alerts sa
           JOIN products p ON sa.product_id = p.id
           JOIN locations l ON sa.location_id = l.id
           LEFT JOIN series_state ss ON ss.product_id = sa.product_id AND ss.location_id = sa.location_id
           WHERE sa.id = %(id)s""",
        {"id": id},
    )
    if not rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Không tìm thấy cảnh báo với id={id}",
        )

    alert = rows[0]
    active_run = get_active_forecast_run()
    if active_run:
        forecast_rows = execute_sql(
            """SELECT df.forecast_date, df.p10, df.p50, df.p90, df.mean
               FROM demand_forecasts df
               WHERE df.run_id = %(rid)s AND df.product_id = %(p)s AND df.location_id = %(l)s
               ORDER BY df.forecast_date ASC
               LIMIT 28""",
            {"rid": active_run["id"], "p": alert["product_id"], "l": alert["location_id"]},
        )
    else:
        forecast_rows = []
    alert["forecasts"] = forecast_rows
    return alert


def run_alert_scan_internal(settings_version: Optional[int] = None) -> Dict[str, Any]:
    """Chạy quét cảnh báo toàn bộ SKU có tồn kho và lưu kèm settings_version hiện hành."""
    eff_ver = int(get_current_settings_version() if settings_version is None else settings_version)
    scan_cache = preload_scan_cache()
    pair_order = scan_cache["pair_order"]
    open_alerts = scan_cache["open_alerts"]
    dismissed_alerts = scan_cache.get("dismissed_alerts") or {}
    biz_date_str = str(scan_cache["business_date"])
    scan_ctx = {"business_date": biz_date_str, "_scan_cache": scan_cache}

    new_count = 0
    updated_count = 0
    snoozed_skipped = 0
    severity_counts = {"HIGH": 0, "MEDIUM": 0, "LOW": 0}
    to_resolve: List[int] = []
    to_update: List[Dict[str, Any]] = []
    to_insert: List[Dict[str, Any]] = []

    for pid, lid in pair_order:
        try:
            risk = get_stock_risk(pid, lid, context=scan_ctx)
        except Exception:
            continue

        if isinstance(risk, dict) and "error" in risk:
            continue

        risk_level = risk.get("risk_level", "NONE")
        if risk_level == "NONE":
            existing_id = open_alerts.get((pid, lid))
            if existing_id is not None:
                to_resolve.append(existing_id)
            continue

        alert_type = risk.get("risk_type", "SHORTAGE")
        if alert_type not in ("SHORTAGE", "EXCESS"):
            alert_type = "SHORTAGE"

        existing_id = open_alerts.get((pid, lid))
        if existing_id is None and _is_snoozed_dismissal(
            dismissed_alerts.get((pid, lid)),
            biz_date_str,
            alert_type,
            risk_level,
        ):
            snoozed_skipped += 1
            continue

        if risk_level in severity_counts:
            severity_counts[risk_level] += 1

        proj_date = None if alert_type == "EXCESS" else risk.get("projected_stockout_date")
        on_hand_val = risk.get("on_hand", 0)
        on_order_val = risk.get("on_order", 0)
        rec_opt = risk.get("recommended_option")
        details = {
            "on_hand": on_hand_val,
            "reorder_point": risk.get("reorder_point", 0),
            "days_of_cover": risk.get("days_of_cover", 0),
            "on_hand_cover_days": risk.get("days_of_cover", 0),
            "days_of_supply": risk.get("days_of_supply"),
            "days_of_supply_display": risk.get("days_of_supply_display"),
            "excess_qty": risk.get("excess_qty", 0),
            "reduce_qty": risk.get("reduce_qty", 0),
            "suggested_action": risk.get("suggested_action"),
            "avg_daily_demand": risk.get("avg_daily_demand_28d", 0),
            "on_order": on_order_val,
            "net_inventory": risk.get("net_inventory", on_hand_val + on_order_val),
            "lead_time_days": risk.get("lead_time_days"),
            "lead_time_source": risk.get("lead_time_source"),
            "recommended_option": rec_opt,
            "default_supplier": risk.get("default_supplier"),
            "mean_total_lead": risk.get("mean_total_lead"),
            "safety_stock": risk.get("safety_stock", 0),
            "order_up_to": risk.get("order_up_to", 0),
            "recommended_qty": 0 if alert_type == "EXCESS" else risk.get("recommended_qty", 0),
            "basis": risk.get("demand_basis"),
            "forecast_run_id": risk.get("forecast_run_id"),
            "safety_days": risk.get("safety_days"),
            "risk_reason": risk.get("risk_reason"),
            "qty_note": risk.get("qty_note"),
        }
        details_json = json.dumps(details, ensure_ascii=False)

        existing_id = open_alerts.get((pid, lid))
        if existing_id is not None:
            to_update.append(
                {
                    "sev": risk_level,
                    "atype": alert_type,
                    "pdate": proj_date,
                    "details": details_json,
                    "sver": eff_ver,
                    "id": existing_id,
                }
            )
            updated_count += 1
        else:
            to_insert.append(
                {
                    "p": pid,
                    "l": lid,
                    "atype": alert_type,
                    "sev": risk_level,
                    "pdate": proj_date,
                    "details": details_json,
                    "sver": eff_ver,
                }
            )
            new_count += 1

    with get_db() as session:
        if scan_cache.get("has_in_review"):
            session.execute(
                text(
                    """UPDATE stock_alerts sa
                       SET status = 'OPEN'
                       WHERE sa.status = 'IN_REVIEW'
                         AND NOT EXISTS (
                             SELECT 1
                             FROM purchase_requests pr
                             JOIN purchase_request_lines prl ON prl.request_id = pr.id
                             WHERE pr.status = 'PENDING_APPROVAL'
                               AND EXISTS (SELECT 1 FROM purchase_request_options o WHERE o.purchase_request_id = pr.id)
                               AND prl.product_id = sa.product_id
                               AND prl.location_id = sa.location_id
                         )"""
                )
            )
        for aid in to_resolve:
            session.execute(
                text(
                    "UPDATE stock_alerts SET status = 'RESOLVED', settings_version = %(sver)s "
                    "WHERE id = %(id)s AND status IN ('OPEN', 'IN_REVIEW')"
                ),
                {"id": aid, "sver": eff_ver},
            )
        for upd in to_update:
            session.execute(
                text(
                    """UPDATE stock_alerts
                       SET severity = %(sev)s,
                           alert_type = %(atype)s,
                           projected_date = %(pdate)s,
                           details = %(details)s::jsonb,
                           settings_version = %(sver)s
                       WHERE id = %(id)s"""
                ),
                upd,
            )
        for ins in to_insert:
            session.execute(
                text(
                    """INSERT INTO stock_alerts
                         (product_id, location_id, alert_type, severity, projected_date, details, status, settings_version)
                       VALUES (%(p)s, %(l)s, %(atype)s, %(sev)s, %(pdate)s, %(details)s::jsonb, 'OPEN', %(sver)s)"""
                ),
                ins,
            )

    return {
        "scanned": len(pair_order),
        "new_alerts": new_count,
        "updated_alerts": updated_count,
        "snoozed_skipped": snoozed_skipped,
        "alerts_by_severity": severity_counts,
        "settings_version": eff_ver,
    }


@router.post("/scan", summary="Quét rủi ro tồn kho toàn bộ SKU và cập nhật cảnh báo")
def scan_alerts(
    current_user: Dict[str, Any] = Depends(require_role("PURCHASER", "MANAGER", "ADMIN")),
):
    return run_alert_scan_internal()


@router.post("/rescan", summary="Quét lại cảnh báo theo cấu hình hiện tại (ADMIN, ghi nhật ký kiểm toán)")
def rescan_alerts(
    current_user: Dict[str, Any] = Depends(require_role("ADMIN")),
):
    before_counts = _open_alert_counts_db()
    cur_ver = get_current_settings_version()
    scan_out = run_alert_scan_internal(settings_version=cur_ver)
    after_counts = _open_alert_counts_db()

    with get_db() as session:
        session.execute(
            text(
                """INSERT INTO audit_logs
                     (actor_type, actor_id, action, entity, entity_id, before_data, after_data)
                   VALUES ('USER', %(uid)s, 'ALERTS_RESCAN', 'stock_alerts', %(ver)s, %(before)s::jsonb, %(after)s::jsonb)"""
            ),
            {
                "uid": current_user.get("id"),
                "ver": cur_ver,
                "before": json.dumps(before_counts, ensure_ascii=False),
                "after": json.dumps(
                    {"settings_version": cur_ver, "alerts_after": after_counts, "trigger": "MANUAL_RESCAN"},
                    ensure_ascii=False,
                ),
            },
        )
        # Ghi nhận rescan_result cho phiên bản cấu hình hiện hành nếu chưa có
        session.execute(
            text(
                """UPDATE settings_versions
                   SET rescan_result = %(rr)s::jsonb
                   WHERE version = %(ver)s AND rescan_result IS NULL"""
            ),
            {
                "ver": cur_ver,
                "rr": json.dumps(
                    {
                        "before": before_counts,
                        "after": after_counts,
                        "scanned": scan_out["scanned"],
                        "new_alerts": scan_out["new_alerts"],
                        "updated_alerts": scan_out["updated_alerts"],
                        "settings_version": cur_ver,
                    },
                    ensure_ascii=False,
                ),
            },
        )

    return {
        **scan_out,
        "before": before_counts,
        "after": after_counts,
    }


@router.put("/{id}/dismiss", summary="Bỏ qua cảnh báo (DISMISSED) kèm lý do và thời hạn tạm ẩn")
def dismiss_alert(
    id: int,
    body: DismissRequest = DismissRequest(),
    current_user: Dict[str, Any] = Depends(require_role("MANAGER", "ADMIN")),
):
    clean_reason = body.reason.strip() if isinstance(body.reason, str) and body.reason.strip() else None
    biz_date = resolve_business_date()
    snooze_until = (biz_date + dt.timedelta(days=int(body.snooze_days))).isoformat()
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()

    with get_db() as session:
        row = session.execute(
            text(
                """SELECT id, product_id, location_id, alert_type, severity, status, details
                   FROM stock_alerts
                   WHERE id = %(id)s
                   FOR UPDATE"""
            ),
            {"id": id},
        ).cursor.fetchone()
        if not row:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Không tìm thấy cảnh báo với id={id}",
            )
        if row["status"] == "RESOLVED":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Không thể bỏ qua cảnh báo đã được xử lý (RESOLVED)",
            )

        det = _parse_alert_details(row.get("details"))
        dismissal = {
            "reason": clean_reason,
            "dismissed_by": int(current_user["id"]),
            "dismissed_at": now_iso,
            "business_date": biz_date.isoformat(),
            "snooze_days": int(body.snooze_days),
            "snooze_until": snooze_until,
            "severity_at_dismiss": row["severity"],
            "alert_type_at_dismiss": row["alert_type"],
        }
        det["dismissal"] = dismissal

        session.execute(
            text(
                """UPDATE stock_alerts
                   SET status = 'DISMISSED',
                       details = %(details)s::jsonb
                   WHERE id = %(id)s"""
            ),
            {"id": id, "details": json.dumps(det, ensure_ascii=False)},
        )
        session.execute(
            text(
                """INSERT INTO audit_logs
                     (actor_type, actor_id, action, entity, entity_id, before_data, after_data)
                   VALUES ('USER', %(uid)s, 'ALERT_DISMISS', 'stock_alerts', %(eid)s, %(before)s::jsonb, %(after)s::jsonb)"""
            ),
            {
                "uid": int(current_user["id"]),
                "eid": id,
                "before": json.dumps({"status": row["status"]}, ensure_ascii=False),
                "after": json.dumps({"status": "DISMISSED", **dismissal}, ensure_ascii=False),
            },
        )

    return {
        "message": "Đã bỏ qua cảnh báo thành công",
        "id": id,
        "status": "DISMISSED",
        "reason": clean_reason,
        "snooze_until": snooze_until,
    }


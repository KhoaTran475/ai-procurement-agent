import datetime as dt
from typing import Optional, Union, Dict, Any, List
from backend.core.business_date import resolve_business_date
from backend.core.lead_time import resolve_order_option
from backend.core.settings import get_scoring_weights
from backend.core.validators import resolve_sku_and_location

OPTION_VI_LABELS: Dict[str, str] = {
    "FASTEST": "Nhanh nhất",
    "BALANCED": "Cân bằng",
    "CHEAPEST": "Rẻ nhất",
}


def score_supplier_quotes(
    quotes: List[Dict[str, Any]],
    weights: Optional[Dict[str, float]] = None,
    biz_date: Optional[dt.date] = None,
) -> List[Dict[str, Any]]:
    """Chấm điểm danh sách báo giá đã tính giá theo số lượng với trọng số (giá 40%, thời gian giao 30%, độ tin cậy 30%)."""
    if not quotes:
        return []
    weights = weights or get_scoring_weights()
    w_price = weights.get("price", 0.4)
    w_lead = weights.get("lead_time", 0.3)
    w_rel = weights.get("reliability", 0.3)

    prices = [float(q["applicable_unit_price"]) for q in quotes]
    leads = [float(q["lead_time_days"]) for q in quotes]
    min_p = min(prices)
    min_l, max_l = min(leads), max(leads)

    scored_quotes = []
    for q in quotes:
        price = float(q["applicable_unit_price"])
        price_score = (min_p / price) if (price > 0 and min_p > 0) else 1.0
        norm_l = (float(q["lead_time_days"]) - min_l) / (max_l - min_l) if max_l > min_l else 0.0
        on_time = max(0.0, min(1.0, float(q.get("on_time_rate", 0.85))))
        defect_rate = max(0.0, min(1.0, float(q.get("defect_rate", 0.0))))
        reliability = on_time * (1.0 - defect_rate)

        composite_score = (
            w_price * price_score +
            w_lead * (1.0 - norm_l) +
            w_rel * reliability
        ) * 100.0

        item = dict(q)
        quote_curr = str(q.get("currency") or "USD").strip().upper()
        contract_curr = str(q.get("contract_currency") or "").strip().upper()
        if contract_curr and quote_curr != contract_curr:
            item["currency_mismatch"] = True
        item["composite_score"] = round(composite_score, 2)
        if biz_date is not None:
            item["expected_delivery_date"] = str(biz_date + dt.timedelta(days=int(q["lead_time_days"])))
        scored_quotes.append(item)
    return scored_quotes


def evaluate_supplier_options(
    product_id: Union[int, str] = "FOODS_3_795",
    location_id: Optional[Union[int, str]] = None,
    qty: Optional[int] = None,
    needed_by_date: Optional[str] = None,
    weights: Optional[Dict[str, float]] = None,
    context: Optional[Dict[str, Any]] = None,
    **kwargs
) -> Dict[str, Any]:
    """
    Đánh giá và xếp hạng các nhà cung cấp theo 3 phương án: CHEAPEST, FASTEST, BALANCED.
    Gọi thẳng resolve_order_option() dùng chung với cảnh báo và bước lập phiếu (A1).
    """
    err, resolved_sku = resolve_sku_and_location(product_id, location_id, allow_auto_single=True)
    if err is not None:
        return err

    p_id = int(resolved_sku["product_id"])
    l_id = int(resolved_sku["location_id"])
    sku_code = str(resolved_sku["sku_code"])
    store_code = str(resolved_sku["store_code"])

    fallback_qty = max(1, int(qty if qty is not None else (kwargs.get("quantity") or 100)))
    biz_date = resolve_business_date(context)

    resolved = resolve_order_option(
        product_id=p_id,
        location_id=l_id,
        business_date=biz_date,
        fallback_qty=fallback_qty,
        weights=weights,
        allow_stale_fallback=True,
    )
    if isinstance(resolved, dict) and "error" in resolved:
        return resolved
    if resolved.get("all_blocked"):
        all_ranked = [
            {rk: rv for rk, rv in item.items() if rk != "order_plan"}
            for item in resolved["all_ranked_suppliers"]
        ]
        res = {
            "product_id": p_id,
            "location_id": l_id,
            "sku_code": sku_code,
            "store_code": store_code,
            "qty": resolved["qty"],
            "currency": resolved["currency"],
            "business_date": str(biz_date),
            "stockout_date_estimate": resolved["stockout_date_estimate"],
            "needed_by_date": resolved["expected_delivery_date"],
            "recommended": None,
            "recommended_option": None,
            "recommendation_basis": None,
            "recommendation_reason": resolved["no_valid_option_reason"],
            "no_valid_option_reason": resolved["no_valid_option_reason"],
            "options": {},
            "all_ranked_suppliers": all_ranked,
        }
        if isinstance(context, dict):
            context.setdefault("evaluations", {})[(p_id, l_id)] = res
        return res

    if resolved["option_type"] == "DEFAULT_FALLBACK" or not resolved.get("options_map"):
        return {
            "error": "NO_QUOTES_FOUND",
            "product_id": str(product_id),
            "message": f"Không có báo giá hiệu lực nào cho sản phẩm '{product_id}'.",
        }

    # Bỏ khóa order_plan nội bộ khỏi options trả cho tool/UI để giữ gọn payload
    options = {
        k: {ok: ov for ok, ov in v.items() if ok != "order_plan"}
        for k, v in resolved["options_map"].items()
    }
    all_ranked = [
        {rk: rv for rk, rv in item.items() if rk != "order_plan"}
        for item in resolved["all_ranked_suppliers"]
    ]
    res = {
        "product_id": p_id,
        "location_id": l_id,
        "sku_code": sku_code,
        "store_code": store_code,
        "qty": resolved["qty"],
        "currency": resolved["currency"],
        "business_date": str(biz_date),
        "stockout_date_estimate": resolved["stockout_date_estimate"],
        "needed_by_date": resolved["expected_delivery_date"],
        "recommended": resolved["option_type"],
        "recommended_option": resolved["option_type"],
        "recommendation_basis": resolved["recommendation_basis"],
        "recommendation_reason": resolved["recommendation_reason"],
        "no_valid_option_reason": None,
        "options": options,
        "all_ranked_suppliers": all_ranked,
    }
    if isinstance(context, dict):
        context.setdefault("evaluations", {})[(p_id, l_id)] = res
    return res

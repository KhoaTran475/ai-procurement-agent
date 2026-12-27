import datetime as dt
import sys
import types
import unittest
from contextlib import contextmanager
from unittest.mock import patch

for _opt_mod, _attrs in (
    ("pandas", {"DataFrame": object, "isna": lambda v: v is None}),
    ("pypdf", {"PdfReader": object}),
    ("docx", {"Document": object, "__path__": []}),
    ("docx.oxml", {"__path__": []}),
    ("docx.oxml.table", {"CT_Tbl": object}),
    ("docx.oxml.text", {"__path__": []}),
    ("docx.oxml.text.paragraph", {"CT_P": object}),
    ("docx.table", {"Table": object}),
    ("docx.text", {"__path__": []}),
    ("docx.text.paragraph", {"Paragraph": object}),
):
    try:
        __import__(_opt_mod)
    except ModuleNotFoundError:
        _m = types.ModuleType(_opt_mod)
        for _k, _v in _attrs.items():
            setattr(_m, _k, _v)
        sys.modules[_opt_mod] = _m

from fastapi import HTTPException

from backend.agent import answer_slots as slots_mod
from backend.agent.tools import purchase_request as pr_mod
from backend.agent.tools import stock_risk as sr_mod
from backend.routers import requests as req_mod


class _FakeCursor:
    def __init__(self, rows):
        self._rows = list(rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeResult:
    def __init__(self, rows):
        self.cursor = _FakeCursor(rows)

    def fetchone(self):
        row = self.cursor.fetchone()
        if isinstance(row, dict):
            return tuple(row.values())
        return row


class _RecordingSession:
    def __init__(self, responder):
        self.responder = responder
        self.calls = []
        self.committed = False

    def execute(self, sql_clause, params=None):
        sql_str = str(sql_clause)
        self.calls.append((sql_str, params))
        return _FakeResult(self.responder(sql_str, params) or [])


class TestPhase1BFixes(unittest.TestCase):
    def test_duplicate_pending_pr_blocked_in_create_purchase_request(self):
        ctx = {
            "actor_id": 2,
            "actor_role": "MANAGER",
            "business_date": "2016-05-22",
            "risk_targets": {
                (1, 1): {
                    "product_id": 1,
                    "location_id": 1,
                    "sku_code": "FOODS_3_795",
                    "store_code": "CA_1",
                    "risk_level": "HIGH",
                    "risk_type": "SHORTAGE",
                    "recommended_qty": 100,
                }
            },
            "evaluations": {(1, 1): {"options": {"FASTEST": {"supplier_id": 1}}}},
            "limitations_and_skipped_checks": {},
        }

        def fake_exec(sql, params=None):
            if "FROM purchase_requests pr" in sql:
                return [{"id": 88, "code": "PR-20261220-0003", "status": "PENDING_APPROVAL"}]
            return []

        with patch.object(pr_mod, "_ensure_schema_migrations"), patch.object(
            pr_mod,
            "resolve_sku_and_location",
            return_value=(None, {"product_id": 1, "sku_code": "FOODS_3_795", "location_id": 1, "store_code": "CA_1"}),
        ), patch.object(pr_mod, "execute_sql", side_effect=fake_exec):
            res = pr_mod.create_purchase_request(
                product_id="FOODS_3_795",
                location_id="CA_1",
                recommended_option="FASTEST",
                summary="Thử lập trùng",
                context=ctx,
            )
            self.assertEqual(res["error"], "DUPLICATE_PENDING_PR")
            self.assertEqual(res["existing_request_code"], "PR-20261220-0003")
            self.assertIn("PR-20261220-0003", ctx["limitations_and_skipped_checks"]["purchase_request_skipped"])

    def test_submit_blocks_duplicate_pending_and_sets_alert_in_review(self):
        # Nhánh 1: Đã có phiếu PENDING_APPROVAL khác cho cùng (SKU, kho) -> 409
        def responder_dup(sql, params):
            if "FROM purchase_requests WHERE id" in sql and "FOR UPDATE" in sql:
                return [{"id": 10, "code": "PR-20261220-0010", "status": "DRAFT", "total_value": 200.0}]
            if "pr.status = 'PENDING_APPROVAL'" in sql:
                return [{"code": "PR-20261220-0009", "sku_code": "FOODS_3_795", "store_code": "CA_1"}]
            return []

        sess_dup = _RecordingSession(responder_dup)

        @contextmanager
        def fake_db_dup():
            yield sess_dup

        with patch.object(req_mod, "get_db", fake_db_dup):
            with self.assertRaises(HTTPException) as err_ctx:
                req_mod.submit_request(10, current_user={"id": 3, "role": "PURCHASER"})
            self.assertEqual(err_ctx.exception.status_code, 409)
            self.assertIn("PR-20261220-0009", err_ctx.exception.detail)

        # Nhánh 2: Không trùng -> chuyển PENDING_APPROVAL và đồng bộ stock_alerts sang IN_REVIEW
        def responder_ok(sql, params):
            if "FROM purchase_requests WHERE id" in sql and "FOR UPDATE" in sql:
                return [{"id": 11, "code": "PR-20261220-0011", "status": "DRAFT", "total_value": 200.0}]
            if "FROM purchase_request_lines prl" in sql:
                return [{"product_id": 1, "sku_code": "FOODS_3_795", "supplier_id": 1, "qty": 20, "unit_price": 10.0, "option_type": "FASTEST"}]
            return []

        sess_ok = _RecordingSession(responder_ok)

        @contextmanager
        def fake_db_ok():
            yield sess_ok
            sess_ok.committed = True

        with patch.object(req_mod, "get_db", fake_db_ok):
            out = req_mod.submit_request(11, current_user={"id": 3, "role": "PURCHASER"})
            self.assertEqual(out["status"], "PENDING_APPROVAL")
            self.assertTrue(sess_ok.committed)
            self.assertTrue(any("SET status = 'IN_REVIEW'" in c[0] for c in sess_ok.calls))

    def test_approve_guards_stale_quote_and_resolves_alert(self):
        def responder_stale(sql, params):
            if "FROM purchase_requests WHERE id" in sql and "FOR UPDATE" in sql:
                return [{"id": 15, "code": "PR-20261220-0015", "status": "PENDING_APPROVAL", "business_date": "2016-07-15", "total_value": 150.0}]
            if "JOIN supplier_quotes sq" in sql:
                return [{"quote_id": 77, "valid_to": dt.date(2016, 6, 30)}]
            if "FROM purchase_request_lines prl" in sql:
                return [{"product_id": 1, "sku_code": "FOODS_3_795", "supplier_id": 1, "qty": 15, "unit_price": 10.0, "option_type": "FASTEST"}]
            return []

        sess_stale = _RecordingSession(responder_stale)

        @contextmanager
        def fake_db_stale():
            yield sess_stale

        with patch.object(req_mod, "get_db", fake_db_stale):
            with self.assertRaises(HTTPException) as err_ctx:
                req_mod.approve_request(15, req_mod.ApproveRequest(reason="Duyệt"), current_user={"id": 2, "role": "MANAGER"})
            self.assertEqual(err_ctx.exception.status_code, 422)
            self.assertIn("đã hết hạn", err_ctx.exception.detail)

        # Cho phép duyệt ngoại lệ khi allow_stale_quote=True và đóng cảnh báo RESOLVED
        sess_override = _RecordingSession(responder_stale)

        @contextmanager
        def fake_db_override():
            yield sess_override
            sess_override.committed = True

        with patch.object(req_mod, "get_db", fake_db_override):
            out = req_mod.approve_request(
                15,
                req_mod.ApproveRequest(reason="Duyệt ngoại lệ chờ báo giá kỳ mới", allow_stale_quote=True),
                current_user={"id": 2, "role": "MANAGER"},
            )
            self.assertEqual(out["status"], "APPROVED")
            self.assertTrue(any("SET status = 'RESOLVED'" in c[0] for c in sess_override.calls))

    def test_sku_custom_max_stock_days_and_default_preservation(self):
        fake_settings = {
            "alerts.medium_rop_multiplier": 1.3,
            "alerts.warning_rop_multiplier": 1.5,
            "alerts.excess_medium_days": 56,
            "alerts.excess_high_days": 90,
        }
        with patch.object(sr_mod, "get_setting", side_effect=lambda k: fake_settings[k]), patch.object(
            slots_mod, "get_setting", side_effect=lambda k: fake_settings[k]
        ):
            # Mặc định max_stock_days=60 giữ nguyên 56/90 -> DoS=40 là NONE
            lvl_default, typ_default = sr_mod.classify_stock_risk(
                net_inventory=80,
                on_hand=80,
                reorder_point=15.0,
                days_of_cover=40.0,
                safety_days=7.0,
                avg_demand=2.0,
                max_stock_days=60.0,
                order_up_to=50.0,
                raw_avg_demand=2.0,
            )
            self.assertEqual((lvl_default, typ_default), ("NONE", "NONE"))

            # SKU tươi sống có max_stock_days=25 -> ngưỡng dư MEDIUM=25, HIGH=37.5 -> DoS=40 là HIGH EXCESS
            lvl_fresh, typ_fresh = sr_mod.classify_stock_risk(
                net_inventory=80,
                on_hand=80,
                reorder_point=15.0,
                days_of_cover=40.0,
                safety_days=7.0,
                avg_demand=2.0,
                max_stock_days=25.0,
                order_up_to=50.0,
                raw_avg_demand=2.0,
            )
            self.assertEqual((lvl_fresh, typ_fresh), ("HIGH", "EXCESS"))
            reason_obj = sr_mod._build_risk_reason(
                "HIGH",
                80,
                15.0,
                40.0,
                7.0,
                risk_type="EXCESS",
                days_of_supply=40.0,
                order_up_to=50.0,
                max_stock_days=25.0,
            )
            self.assertIn("> 38 ngày", reason_obj["text"])

            slot_txt = slots_mod.format_excess_reason(
                {
                    "risk_type": "EXCESS",
                    "risk_level": "MEDIUM",
                    "net_inventory": 60,
                    "on_order": 0,
                    "days_of_supply": 30.0,
                    "order_up_to": 44.0,
                    "excess_threshold_days": 25,
                }
            )
            self.assertIn("vượt ngưỡng 25 ngày", slot_txt)

    def test_request_detail_separates_expected_delivery_and_required_by_date(self):
        def fake_exec(sql, params=None):
            if "SELECT * FROM purchase_requests WHERE id" in sql:
                return [
                    {
                        "id": 30,
                        "code": "PR-20261220-0030",
                        "status": "DRAFT",
                        "total_value": 100.0,
                        "currency": "USD",
                        "business_date": dt.date(2016, 5, 22),
                        "stockout_date_estimate": dt.date(2016, 5, 24),
                        "settings_version": 1,
                        "created_by_run_id": None,
                    }
                ]
            if "FROM purchase_request_lines prl" in sql:
                return [
                    {
                        "id": 1,
                        "product_id": 1,
                        "location_id": 1,
                        "sku_code": "FOODS_3_795",
                        "store_code": "CA_1",
                        "supplier_id": 1,
                        "supplier_code": "SUP_FOOD_FAST",
                        "supplier_name": "NCC giao nhanh",
                        "option_type": "FASTEST",
                        "quote_id": 10,
                        "quote_valid_from": dt.date(2016, 5, 1),
                        "quote_valid_to": dt.date(2016, 5, 31),
                        "qty": 50,
                        "unit_price": 2.0,
                        "line_value": 100.0,
                        "needed_by_date": dt.date(2016, 5, 25),
                        "_raw_expected_delivery_date": "2016-05-25",
                        "alert_id": 12,
                        "is_recommended": True,
                        "is_selected": True,
                        "score": 88.0,
                        "confidence": 0.9,
                        "reason": "Test",
                        "forecast_run_id": 1,
                        "_forecast_run_is_valid": True,
                    }
                ]
            return []

        with patch.object(req_mod, "execute_sql", side_effect=fake_exec), patch.object(
            req_mod, "get_setting", side_effect=lambda k: ["DRAFT", "PENDING_APPROVAL"] if "statuses" in k else 10
        ), patch.object(req_mod, "get_current_settings_version", return_value=1):
            detail = req_mod.get_request_detail(30, current_user={"id": 2, "role": "MANAGER"})
            line = detail["lines"][0]
            self.assertEqual(line["expected_delivery_date"], "2016-05-25")
            self.assertEqual(line["required_by_date"], "2016-05-24")
            self.assertEqual(line["delivery_vs_required_days"], 1)
            self.assertEqual(line["needed_by_date_basis"], "STOCKOUT_ESTIMATE")


if __name__ == "__main__":
    unittest.main()

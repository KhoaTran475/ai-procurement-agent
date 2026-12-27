import datetime as dt
import json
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

from backend.agent.tools import purchase_request as pr_mod
from backend.agent.tools import supplier_quotes as sq_mod
from backend.core import lead_time as lt_mod
from backend.core import validators as val_mod
from backend.routers import alerts as alerts_mod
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
        self.rolled_back = False

    def execute(self, sql_clause, params=None):
        sql_str = str(sql_clause)
        self.calls.append((sql_str, params))
        rows = self.responder(sql_str, params)
        return _FakeResult(rows or [])


class TestPhase1AFixes(unittest.TestCase):
    def test_inactive_product_rejected_in_validators_and_lead_time(self):
        with patch.object(
            val_mod,
            "execute_sql",
            return_value=[{"id": 9, "sku_code": "FOODS_1_001", "name": "Inactive SKU", "is_active": False}],
        ):
            err, resolved = val_mod.resolve_sku_and_location("FOODS_1_001", "CA_1")
            self.assertIsNone(resolved)
            self.assertEqual(err["error"], "SKU_INACTIVE")

        with patch.object(lt_mod, "ensure_policy_lead_time_schema"), patch.object(
            lt_mod,
            "execute_sql",
            return_value=[{"sku_code": "FOODS_1_001", "is_active": False, "store_code": "CA_1"}],
        ):
            res = lt_mod.resolve_order_option(9, 1, business_date="2016-05-22")
            self.assertEqual(res["error"], "SKU_INACTIVE")

    def test_supplier_quotes_filters_active_suppliers(self):
        captured_sql = []

        def fake_exec(sql, params=None):
            captured_sql.append(str(sql))
            return []

        with patch.object(
            sq_mod,
            "resolve_sku_and_location",
            return_value=(None, {"product_id": 1, "sku_code": "FOODS_3_795", "location_id": 1, "store_code": "CA_1"}),
        ), patch.object(sq_mod, "resolve_business_date", return_value=dt.date(2016, 5, 22)), patch.object(
            sq_mod, "execute_sql", side_effect=fake_exec
        ):
            out = sq_mod.get_supplier_quotes("FOODS_3_795", "CA_1", qty=50)
            self.assertEqual(out, [])
            self.assertTrue(all("s.is_active = TRUE" in q for q in captured_sql))

    def test_snooze_dismissal_logic_and_escalation(self):
        dismissed_row = {
            "id": 10,
            "alert_type": "SHORTAGE",
            "severity": "MEDIUM",
            "details": {
                "dismissal": {
                    "reason": "Đang chờ hàng điều chuyển",
                    "snooze_until": "2016-05-29",
                    "severity_at_dismiss": "MEDIUM",
                    "alert_type_at_dismiss": "SHORTAGE",
                }
            },
        }
        # Cùng mức hoặc nhẹ hơn trong hạn snooze -> bỏ qua
        self.assertTrue(alerts_mod._is_snoozed_dismissal(dismissed_row, "2016-05-25", "SHORTAGE", "MEDIUM"))
        self.assertTrue(alerts_mod._is_snoozed_dismissal(dismissed_row, "2016-05-29", "SHORTAGE", "LOW"))
        # Quá hạn snooze -> cảnh báo lại
        self.assertFalse(alerts_mod._is_snoozed_dismissal(dismissed_row, "2016-05-30", "SHORTAGE", "MEDIUM"))
        # Tăng nặng MEDIUM -> HIGH -> cảnh báo lại ngay
        self.assertFalse(alerts_mod._is_snoozed_dismissal(dismissed_row, "2016-05-23", "SHORTAGE", "HIGH"))
        # Đổi loại cảnh báo -> cảnh báo lại ngay
        self.assertFalse(alerts_mod._is_snoozed_dismissal(dismissed_row, "2016-05-23", "EXCESS", "MEDIUM"))

    def test_dismiss_alert_persists_reason_audit_and_rejects_resolved(self):
        def responder_resolved(sql, params):
            if "FROM stock_alerts" in sql:
                return [{"id": 5, "product_id": 1, "location_id": 1, "alert_type": "SHORTAGE", "severity": "MEDIUM", "status": "RESOLVED", "details": {}}]
            return []

        sess_resolved = _RecordingSession(responder_resolved)

        @contextmanager
        def fake_db_resolved():
            yield sess_resolved

        with patch.object(alerts_mod, "get_db", fake_db_resolved), patch.object(
            alerts_mod, "resolve_business_date", return_value=dt.date(2016, 5, 22)
        ):
            with self.assertRaises(HTTPException) as ctx:
                alerts_mod.dismiss_alert(
                    5,
                    alerts_mod.DismissRequest(reason="Đã xử lý"),
                    current_user={"id": 2, "role": "MANAGER"},
                )
            self.assertEqual(ctx.exception.status_code, 409)

        def responder_open(sql, params):
            if "FROM stock_alerts" in sql and "FOR UPDATE" in sql:
                return [{"id": 7, "product_id": 1, "location_id": 1, "alert_type": "SHORTAGE", "severity": "MEDIUM", "status": "OPEN", "details": {"on_hand": 10}}]
            return []

        sess_open = _RecordingSession(responder_open)

        @contextmanager
        def fake_db_open():
            yield sess_open
            sess_open.committed = True

        with patch.object(alerts_mod, "get_db", fake_db_open), patch.object(
            alerts_mod, "resolve_business_date", return_value=dt.date(2016, 5, 22)
        ):
            out = alerts_mod.dismiss_alert(
                7,
                alerts_mod.DismissRequest(reason="  Tạm hoãn đặt hàng tuần này  ", snooze_days=5),
                current_user={"id": 2, "role": "MANAGER"},
            )
            self.assertTrue(sess_open.committed)
            self.assertEqual(out["status"], "DISMISSED")
            self.assertEqual(out["reason"], "Tạm hoãn đặt hàng tuần này")
            self.assertEqual(out["snooze_until"], "2016-05-27")

            upd_calls = [c for c in sess_open.calls if "UPDATE stock_alerts" in c[0]]
            audit_calls = [c for c in sess_open.calls if "INSERT INTO audit_logs" in c[0]]
            self.assertEqual(len(upd_calls), 1)
            self.assertEqual(len(audit_calls), 1)
            saved_details = json.loads(upd_calls[0][1]["details"])
            self.assertEqual(saved_details["on_hand"], 10)
            self.assertEqual(saved_details["dismissal"]["reason"], "Tạm hoãn đặt hàng tuần này")
            self.assertEqual(saved_details["dismissal"]["snooze_until"], "2016-05-27")

    def test_scan_skips_snoozed_dismissed_alert(self):
        fake_cache = {
            "business_date": "2016-05-22",
            "pair_order": [(1, 1)],
            "open_alerts": {},
            "dismissed_alerts": {
                (1, 1): {
                    "id": 99,
                    "alert_type": "SHORTAGE",
                    "severity": "MEDIUM",
                    "details": {
                        "dismissal": {
                            "snooze_until": "2016-05-29",
                            "severity_at_dismiss": "MEDIUM",
                            "alert_type_at_dismiss": "SHORTAGE",
                        }
                    },
                }
            },
        }
        sess = _RecordingSession(lambda s, p: [])

        @contextmanager
        def fake_db():
            yield sess

        with patch.object(alerts_mod, "get_current_settings_version", return_value=1), patch.object(
            alerts_mod, "preload_scan_cache", return_value=fake_cache
        ), patch.object(
            alerts_mod,
            "get_stock_risk",
            return_value={"risk_level": "MEDIUM", "risk_type": "SHORTAGE", "on_hand": 8, "on_order": 0},
        ), patch.object(alerts_mod, "get_db", fake_db):
            res = alerts_mod.run_alert_scan_internal(settings_version=1)
            self.assertEqual(res["scanned"], 1)
            self.assertEqual(res["new_alerts"], 0)
            self.assertEqual(res["snoozed_skipped"], 1)
            self.assertEqual(sess.calls, [])

    def test_approve_request_atomic_for_update_and_rollback(self):
        def responder_fail_decision(sql, params):
            if "FROM purchase_requests" in sql and "FOR UPDATE" in sql:
                return [{"id": 42, "code": "PR-20261220-0001", "status": "PENDING_APPROVAL", "total_value": 120.0}]
            if "FROM purchase_request_lines" in sql:
                return [{"product_id": 1, "sku_code": "FOODS_3_795", "supplier_id": 1, "qty": 12, "unit_price": 10.0, "option_type": "FASTEST"}]
            if "INSERT INTO request_decisions" in sql:
                raise RuntimeError("DB failure after status update")
            return []

        sess = _RecordingSession(responder_fail_decision)

        @contextmanager
        def fake_db():
            try:
                yield sess
                sess.committed = True
            except Exception:
                sess.rolled_back = True
                raise

        with patch.object(req_mod, "get_db", fake_db):
            with self.assertRaises(RuntimeError):
                req_mod.approve_request(
                    42,
                    req_mod.ApproveRequest(reason="Duyệt"),
                    current_user={"id": 2, "role": "MANAGER"},
                )
            self.assertFalse(sess.committed)
            self.assertTrue(sess.rolled_back)
            self.assertTrue(any("FOR UPDATE" in c[0] for c in sess.calls))

    def test_pr_code_generation_uses_advisory_lock_inside_tx(self):
        def responder(sql, params):
            if "MAX(CAST(SUBSTRING(code FROM 13)" in sql:
                return [{"max_seq": 7}]
            if "INSERT INTO purchase_requests (" in sql:
                return [{"id": 501}]
            if "INSERT INTO purchase_request_lines (" in sql:
                return [{"id": 901}]
            return []

        sess = _RecordingSession(responder)

        @contextmanager
        def fake_db():
            yield sess
            sess.committed = True

        with patch.object(pr_mod, "get_db", fake_db), patch.object(
            pr_mod, "get_current_settings_version", return_value=1
        ):
            out = pr_mod._insert_pr_and_lines(
                built_lines=[
                    {
                        "product_id": 1,
                        "location_id": 1,
                        "supplier_id": 1,
                        "quote_id": 1,
                        "option_type": "FASTEST",
                        "qty": 50,
                        "unit_price": 2.0,
                        "needed_by_date": "2016-05-25",
                        "is_recommended": True,
                        "is_selected": True,
                        "score": 88.5,
                        "confidence": 0.9,
                        "reason": "Test",
                        "forecast_run_id": 1,
                        "alert_id": None,
                    }
                ],
                total_val=100.0,
                currency="USD",
                final_summary="Test summary",
                agent_note=None,
                stockout_date_estimate="2016-05-24",
                run_id=None,
                actor_id=3,
                audit_today=dt.date(2026, 12, 20),
            )
            self.assertTrue(sess.committed)
            self.assertEqual(out["code"], "PR-20261220-0008")
            self.assertIn("pg_advisory_xact_lock", sess.calls[0][0])


if __name__ == "__main__":
    unittest.main()

import datetime as dt
import os
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from fastapi import HTTPException

from backend.agent.tools.supplier_options import score_supplier_quotes
from backend.core import database as db_mod
from backend.routers import auth as auth_mod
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

    def execute(self, sql_clause, params=None):
        sql_str = str(sql_clause)
        self.calls.append((sql_str, params))
        return _FakeResult(self.responder(sql_str, params) or [])


class TestPhase2(unittest.TestCase):
    def test_approve_blocks_self_approval_sod(self):
        req = {
            "id": 10,
            "code": "PR-10",
            "status": "PENDING_APPROVAL",
            "created_by": 5,
            "submitted_by": 6,
            "business_date": "2026-12-20",
        }

        def responder(sql, params):
            return []

        @contextmanager
        def fake_db():
            yield _RecordingSession(responder)

        with patch.object(req_mod, "get_db", fake_db), patch.object(
            req_mod, "_lock_request_or_404", return_value=req
        ):
            with self.assertRaises(HTTPException) as ctx1:
                req_mod.approve_request(10, req_mod.ApproveRequest(reason="ok"), current_user={"id": 5, "role": "MANAGER"})
            self.assertEqual(ctx1.exception.status_code, 403)

            with self.assertRaises(HTTPException) as ctx2:
                req_mod.approve_request(10, req_mod.ApproveRequest(reason="ok"), current_user={"id": 6, "role": "MANAGER"})
            self.assertEqual(ctx2.exception.status_code, 403)

    def test_approve_override_reason_for_invalid_forecast(self):
        req = {
            "id": 11,
            "code": "PR-11",
            "status": "PENDING_APPROVAL",
            "created_by": 1,
            "submitted_by": 1,
            "forecast_valid": False,
            "business_date": "2026-12-20",
        }

        def responder(sql, params):
            return []

        session = _RecordingSession(responder)

        @contextmanager
        def fake_db():
            yield session

        with patch.object(req_mod, "get_db", fake_db), patch.object(
            req_mod, "_lock_request_or_404", return_value=req
        ), patch.object(req_mod, "_build_snapshot", return_value="{}"), patch.object(
            req_mod, "_sync_linked_alerts_in_tx"
        ):
            with self.assertRaises(HTTPException) as ctx:
                req_mod.approve_request(11, req_mod.ApproveRequest(reason="ok"), current_user={"id": 2, "role": "MANAGER"})
            self.assertEqual(ctx.exception.status_code, 422)

            res = req_mod.approve_request(
                11,
                req_mod.ApproveRequest(override_reason="Khẩn cấp thiếu hàng"),
                current_user={"id": 2, "role": "MANAGER"},
            )
            self.assertEqual(res["status"], "APPROVED")

    def test_edit_line_and_cancel_request(self):
        req = {"id": 12, "code": "PR-12", "status": "DRAFT", "created_by": 1}

        def responder(sql, params):
            if "FROM purchase_request_lines" in sql:
                return [{"id": 99, "request_id": 12, "qty": 10, "unit_price": 5.0, "supplier_id": 1, "quote_id": 2}]
            return []

        session = _RecordingSession(responder)

        @contextmanager
        def fake_db():
            yield session

        with patch.object(req_mod, "get_db", fake_db), patch.object(
            req_mod, "_lock_request_or_404", return_value=req
        ), patch.object(req_mod, "_build_snapshot", return_value="{}"):
            edited = req_mod.edit_request_line(
                12,
                99,
                req_mod.EditLineRequest(qty=20, supplier_id=3, reason="Cập nhật số lượng và NCC"),
                current_user={"id": 1, "role": "PURCHASER"},
            )
            self.assertEqual(edited["qty"], 20.0)
            self.assertEqual(edited["supplier_id"], 3)
            self.assertEqual(edited["line_total"], 100.0)

        synced = []
        with patch.object(req_mod, "get_db", fake_db), patch.object(
            req_mod, "_lock_request_or_404", return_value=req
        ), patch.object(req_mod, "_build_snapshot", return_value="{}"), patch.object(
            req_mod, "_sync_linked_alerts_in_tx", side_effect=lambda s, rid, st: synced.append((rid, st))
        ):
            cancelled = req_mod.cancel_request(
                12,
                req_mod.ReasonRequiredRequest(reason="Không còn nhu cầu"),
                current_user={"id": 1, "role": "PURCHASER"},
            )
            self.assertEqual(cancelled["status"], "CANCELLED")
            self.assertEqual(synced, [(12, "OPEN")])

    def test_supplier_scoring_relative_price_defect_rate_and_currency(self):
        quotes = [
            {
                "supplier_id": 1,
                "applicable_unit_price": 10.0,
                "lead_time_days": 5,
                "on_time_rate": 0.9,
                "defect_rate": 0.1,
                "currency": "USD",
                "contract_currency": "USD",
            },
            {
                "supplier_id": 2,
                "applicable_unit_price": 10.01,
                "lead_time_days": 5,
                "on_time_rate": 0.9,
                "defect_rate": 0.0,
                "currency": "VND",
                "contract_currency": "USD",
            },
        ]
        scored = score_supplier_quotes(quotes, weights={"price": 0.4, "lead_time": 0.3, "reliability": 0.3})
        # Relative price ratio avoids 40-point cliff for 0.01 difference
        self.assertAlmostEqual(scored[0]["composite_score"], 94.3, places=1)
        self.assertAlmostEqual(scored[1]["composite_score"], 97.0, places=1)
        self.assertFalse(scored[0].get("currency_mismatch", False))
        self.assertTrue(scored[1].get("currency_mismatch", False))

    def test_admin_user_management(self):
        with self.assertRaises(HTTPException) as ctx:
            auth_mod.update_user_status(
                1,
                auth_mod.UserStatusUpdate(is_active=False),
                current_user={"id": 1, "role": "ADMIN"},
            )
        self.assertEqual(ctx.exception.status_code, 400)

        with patch.object(
            auth_mod,
            "execute_sql",
            return_value=[{"id": 2, "email": "u2@test.com", "full_name": "U2", "role": "MANAGER", "is_active": True}],
        ):
            res = auth_mod.update_user_role(
                2,
                auth_mod.UserRoleUpdate(role="manager"),
                current_user={"id": 1, "role": "ADMIN"},
            )
            self.assertEqual(res["role"], "MANAGER")

    def test_agent_database_url_env(self):
        with patch.dict(os.environ, {"AGENT_DATABASE_URL": "postgresql://agent_svc:secret@localhost:5432/procurement"}):
            self.assertEqual(
                db_mod.get_agent_database_url(),
                "postgresql://agent_svc:secret@localhost:5432/procurement",
            )


if __name__ == "__main__":
    unittest.main()

import datetime as dt
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from fastapi import HTTPException

from backend.core import procure_to_pay as p2p_mod
from backend.routers import purchase_orders as po_mod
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


class TestPhase3ProcureToPay(unittest.TestCase):
    def test_approve_pr_auto_generates_po_and_updates_on_order(self):
        req = {
            "id": 50,
            "code": "PR-20160522-0050",
            "status": "PENDING_APPROVAL",
            "created_by_user": 1,
            "business_date": "2016-05-22",
            "currency": "USD",
            "total_value": 500.0,
        }

        def responder(sql, params):
            if "FROM purchase_request_lines" in sql and "SELECT id, product_id" in sql:
                return [
                    {
                        "id": 201,
                        "product_id": 10,
                        "location_id": 2,
                        "supplier_id": 7,
                        "quote_id": 31,
                        "option_type": "BALANCED",
                        "qty": 100,
                        "unit_price": 5.0,
                        "needed_by_date": dt.date(2016, 5, 29),
                        "expected_delivery_date": "2016-05-28",
                        "is_selected": True,
                        "is_recommended": True,
                    }
                ]
            if "INSERT INTO purchase_orders (" in sql:
                return [{"id": 701}]
            return []

        sess = _RecordingSession(responder)

        @contextmanager
        def fake_db():
            yield sess
            sess.committed = True

        with patch.object(req_mod, "get_db", fake_db), patch.object(
            req_mod, "_lock_request_or_404", return_value=req
        ), patch.object(req_mod, "_build_snapshot", return_value="{}"):
            res = req_mod.approve_request(
                50,
                req_mod.ApproveRequest(reason="Duyệt đặt hàng"),
                current_user={"id": 2, "role": "MANAGER"},
            )

        self.assertEqual(res["status"], "APPROVED")
        self.assertEqual(res["po_number"], "PO-20160522-0001")
        self.assertEqual(len(res["purchase_orders"]), 1)
        self.assertTrue(any("INSERT INTO purchase_orders" in c[0] for c in sess.calls))
        self.assertTrue(any("INSERT INTO purchase_order_lines" in c[0] for c in sess.calls))
        self.assertTrue(any("inventory_levels.on_order +" in c[0] for c in sess.calls))
        self.assertTrue(any("SET status = 'RESOLVED'" in c[0] for c in sess.calls))

    def test_receive_grn_partial_then_full_updates_inventory_and_supplier_eval(self):
        po_state = {
            "id": 701,
            "po_number": "PO-20160522-0001",
            "supplier_id": 7,
            "status": "SENT",
            "order_date": dt.date(2016, 5, 22),
            "expected_date": dt.date(2016, 5, 28),
            "currency": "USD",
        }
        line_state = {
            "id": 901,
            "po_id": 701,
            "product_id": 10,
            "location_id": 2,
            "ordered_qty": 100,
            "received_good_qty": 0,
            "received_damaged_qty": 0,
            "unit_price": 5.0,
        }

        def responder(sql, params):
            if "FROM purchase_orders WHERE id" in sql and "FOR UPDATE" in sql:
                return [dict(po_state)]
            if "FROM purchase_order_lines WHERE po_id" in sql:
                return [dict(line_state)]
            if "INSERT INTO goods_receipts" in sql:
                return [{"id": 301}]
            if "FROM suppliers WHERE id" in sql:
                return [{"id": 7, "lead_time_days": 6}]
            if "FROM supplier_evaluations" in sql:
                return [{"on_time_rate": 0.9, "defect_rate": 0.01, "avg_lead_time": 6.0, "price_index": 1.0, "period_end": dt.date(2016, 5, 1)}]
            if "COUNT(*)::int AS total_orders" in sql:
                return [{"total_orders": 1, "on_time_orders": 1, "avg_lead_days": 5.0}]
            if "SUM(pol.received_good_qty)" in sql:
                return [{"total_good": 95, "total_damaged": 5}]
            if "INSERT INTO supplier_evaluations" in sql:
                return [{"id": 401}]
            return []

        sess = _RecordingSession(responder)

        @contextmanager
        def fake_db():
            yield sess

        # 1. Partial receive: 58 good + 2 damaged = 60 / 100 -> PARTIAL
        with patch.object(po_mod, "get_db", fake_db), patch.object(
            po_mod, "_sync_alert_pair_safe"
        ), patch.object(
            p2p_mod, "get_scoring_weights", return_value={"price": 0.4, "lead_time": 0.3, "reliability": 0.3}
        ):
            r1 = po_mod.receive_purchase_order(
                701,
                po_mod.ReceiveGoodsRequest(
                    received_date="2016-05-27",
                    notes="Đợt 1",
                    lines=[po_mod.ReceiveLineInput(po_line_id=901, good_qty=58, damaged_qty=2)],
                ),
                current_user={"id": 3, "role": "PURCHASER"},
            )
        self.assertEqual(r1["status"], "PARTIAL")
        self.assertEqual(r1["total_good_qty"], 58)
        self.assertEqual(r1["total_damaged_qty"], 2)
        self.assertAlmostEqual(r1["supplier_evaluation"]["defect_rate"], 0.05, places=4)
        self.assertAlmostEqual(r1["supplier_evaluation"]["on_time_rate"], 1.0, places=4)
        self.assertTrue(any("inventory_levels.on_hand +" in c[0] for c in sess.calls))
        self.assertTrue(any("INSERT INTO supplier_evaluations" in c[0] for c in sess.calls))

        # 2. Over-receive guard: remaining is 40, trying to receive 50 -> 422
        line_state["received_good_qty"] = 58
        line_state["received_damaged_qty"] = 2
        po_state["status"] = "PARTIAL"
        with patch.object(po_mod, "get_db", fake_db), patch.object(po_mod, "_sync_alert_pair_safe"):
            with self.assertRaises(HTTPException) as ctx:
                po_mod.receive_purchase_order(
                    701,
                    po_mod.ReceiveGoodsRequest(
                        received_date="2016-05-28",
                        lines=[po_mod.ReceiveLineInput(po_line_id=901, good_qty=50, damaged_qty=0)],
                    ),
                    current_user={"id": 3, "role": "PURCHASER"},
                )
            self.assertEqual(ctx.exception.status_code, 422)

        # 3. Final receive: 37 good + 3 damaged = 40 / 40 -> RECEIVED
        with patch.object(po_mod, "get_db", fake_db), patch.object(
            po_mod, "_sync_alert_pair_safe"
        ), patch.object(
            p2p_mod, "get_scoring_weights", return_value={"price": 0.4, "lead_time": 0.3, "reliability": 0.3}
        ):
            r2 = po_mod.receive_purchase_order(
                701,
                po_mod.ReceiveGoodsRequest(
                    received_date="2016-05-28",
                    lines=[po_mod.ReceiveLineInput(po_line_id=901, good_qty=37, damaged_qty=3)],
                ),
                current_user={"id": 3, "role": "PURCHASER"},
            )
        self.assertEqual(r2["status"], "RECEIVED")

    def test_close_partial_po_releases_remaining_on_order(self):
        def responder(sql, params):
            if "FROM purchase_orders WHERE id" in sql:
                return [{"id": 702, "po_number": "PO-20160522-0002", "status": "PARTIAL"}]
            if "GREATEST(0, ordered_qty" in sql:
                return [{"product_id": 10, "location_id": 2, "rem_qty": 25}]
            return []

        sess = _RecordingSession(responder)

        @contextmanager
        def fake_db():
            yield sess

        with patch.object(po_mod, "get_db", fake_db), patch.object(po_mod, "_sync_alert_pair_safe"):
            with self.assertRaises(HTTPException) as ctx:
                po_mod.close_purchase_order(702, po_mod.PoActionNotes(), current_user={"id": 2, "role": "MANAGER"})
            self.assertEqual(ctx.exception.status_code, 422)

            res = po_mod.close_purchase_order(
                702,
                po_mod.PoActionNotes(notes="NCC hết hàng phần còn lại"),
                current_user={"id": 2, "role": "MANAGER"},
            )
        self.assertEqual(res["status"], "CLOSED")
        self.assertTrue(any("on_order = GREATEST(0, on_order - %(rem)s)" in c[0] for c in sess.calls))

    def test_export_po_csv_and_html(self):
        fake_po = {
            "id": 701,
            "po_number": "PO-20160522-0001",
            "supplier_code": "SUP_01",
            "supplier_name": "NCC Thực Phẩm A",
            "payment_terms_days": 30,
            "request_code": "PR-20160522-0050",
            "order_date": "2016-05-22",
            "expected_date": "2016-05-28",
            "status": "SENT",
            "currency": "USD",
            "total_value": 500.0,
            "notes": "Giao giờ hành chính",
            "lines": [
                {
                    "sku_code": "FOODS_3_795",
                    "product_name": "Bánh quy",
                    "store_code": "CA_1",
                    "ordered_qty": 100,
                    "unit": "pcs",
                    "unit_price": 5.0,
                    "line_total": 500.0,
                    "expected_date": "2016-05-28",
                }
            ],
            "receipts": [],
        }
        with patch.object(po_mod, "_load_po_detail_data", return_value=fake_po):
            csv_resp = po_mod.export_purchase_order(701, format="csv", current_user={"id": 1, "role": "PURCHASER"})
            csv_text = csv_resp.body.decode("utf-8-sig")
            self.assertIn("PO-20160522-0001", csv_text)
            self.assertIn("FOODS_3_795", csv_text)
            self.assertIn("500.00", csv_text)

            html_resp = po_mod.export_purchase_order(701, format="html", current_user={"id": 1, "role": "PURCHASER"})
            html_text = html_resp.body.decode("utf-8")
            self.assertIn("ĐƠN ĐẶT MUA HÀNG", html_text)
            self.assertIn("PO-20160522-0001", html_text)
            self.assertIn("FOODS_3_795", html_text)

    def test_multi_sku_consolidation_hits_moq_and_volume_discount(self):
        items = [
            {
                "product_id": 1,
                "location_id": 1,
                "qty": 60,
                "base_unit_price": 10.0,
                "quote_moq": 100,
                "price_breaks": [{"min_qty": 120, "unit_price": 9.0}],
            },
            {
                "product_id": 2,
                "location_id": 1,
                "qty": 70,
                "base_unit_price": 20.0,
                "quote_moq": 100,
                "price_breaks": [{"min_qty": 120, "unit_price": 18.0}],
            },
        ]
        with patch.object(p2p_mod, "_resolve_supplier_contract_volume_terms", return_value=("HD-01", 100, [])):
            priced = p2p_mod.price_consolidated_supplier_items(
                session=None,
                supplier_id=7,
                supplier_moq=100,
                items=items,
                as_of=dt.date(2016, 5, 22),
            )
        # Combined qty = 130 >= 100 (MOQ met) and >= 120 (10% price break unlocked on both SKUs!)
        self.assertTrue(priced["moq_met"])
        self.assertEqual(priced["combined_qty"], 130)
        self.assertEqual(priced["consolidated_total"], 1800.0)  # 60*9 + 70*18
        self.assertGreater(priced["savings_amount"], 0)
        self.assertEqual(priced["unlocked_discount_pct"], 10.0)

    def test_consolidate_created_pos_merges_same_supplier_and_blocks_mixed(self):
        def responder_mixed(sql, params):
            if "FROM purchase_orders WHERE id = ANY" in sql:
                return [
                    {"id": 1, "po_number": "PO-1", "supplier_id": 7, "status": "CREATED", "total_value": 600.0, "currency": "USD"},
                    {"id": 2, "po_number": "PO-2", "supplier_id": 8, "status": "CREATED", "total_value": 400.0, "currency": "USD"},
                ]
            return []

        @contextmanager
        def fake_db_mixed():
            yield _RecordingSession(responder_mixed)

        with patch.object(po_mod, "get_db", fake_db_mixed):
            with self.assertRaises(HTTPException) as ctx:
                po_mod.consolidate_purchase_orders(
                    po_mod.ConsolidatePOsRequest(po_ids=[1, 2]),
                    current_user={"id": 2, "role": "MANAGER"},
                )
            self.assertEqual(ctx.exception.status_code, 422)

        def responder_ok(sql, params):
            if "FROM purchase_orders WHERE id = ANY" in sql:
                return [
                    {"id": 1, "po_number": "PO-1", "supplier_id": 7, "status": "CREATED", "total_value": 600.0, "currency": "USD", "order_date": dt.date(2016, 5, 22), "expected_date": dt.date(2016, 5, 28)},
                    {"id": 2, "po_number": "PO-2", "supplier_id": 7, "status": "CREATED", "total_value": 1400.0, "currency": "USD", "order_date": dt.date(2016, 5, 22), "expected_date": dt.date(2016, 5, 29)},
                ]
            if "FROM suppliers WHERE id" in sql:
                return [{"id": 7, "code": "SUP_7", "name": "NCC 7", "moq": 100, "lead_time_days": 6}]
            if "FROM purchase_order_lines pol" in sql:
                return [
                    {"id": 11, "po_id": 1, "product_id": 1, "location_id": 1, "quote_id": 101, "ordered_qty": 60, "unit_price": 10.0, "base_unit_price": 10.0, "quote_moq": 100, "expected_date": dt.date(2016, 5, 28)},
                    {"id": 12, "po_id": 2, "product_id": 2, "location_id": 1, "quote_id": 102, "ordered_qty": 70, "unit_price": 20.0, "base_unit_price": 20.0, "quote_moq": 100, "expected_date": dt.date(2016, 5, 29)},
                ]
            if "FROM quote_price_breaks" in sql:
                return [
                    {"quote_id": 101, "min_qty": 120, "unit_price": 9.0},
                    {"quote_id": 102, "min_qty": 120, "unit_price": 18.0},
                ]
            if "INSERT INTO purchase_orders" in sql:
                return [{"id": 99}]
            return []

        sess_ok = _RecordingSession(responder_ok)

        @contextmanager
        def fake_db_ok():
            yield sess_ok

        with patch.object(po_mod, "get_db", fake_db_ok), patch.object(
            p2p_mod, "_resolve_supplier_contract_volume_terms", return_value=(None, None, [])
        ):
            out = po_mod.consolidate_purchase_orders(
                po_mod.ConsolidatePOsRequest(po_ids=[1, 2]),
                current_user={"id": 2, "role": "MANAGER"},
            )
        self.assertEqual(out["id"], 99)
        self.assertEqual(out["line_count"], 2)
        self.assertEqual(out["combined_qty"], 130)
        self.assertEqual(out["total_value"], 1800.0)
        self.assertEqual(out["savings_amount"], 200.0)
        self.assertTrue(any("SET status = 'CANCELLED'" in c[0] for c in sess_ok.calls))


if __name__ == "__main__":
    unittest.main()

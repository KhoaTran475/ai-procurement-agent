import sys
import types
import unittest
from unittest.mock import MagicMock, patch

for _opt_mod, _attrs in (
    ("pandas", {"DataFrame": object, "isna": lambda v: v is None}),
    ("openai", {"OpenAI": object, "APITimeoutError": TimeoutError}),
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

import json
import backend.core.config as config
from backend.agent import orchestrator as orch
from backend.core import embeddings as emb


class TestOllamaSpeedOptimizations(unittest.TestCase):
    def test_resolve_ollama_base_url_avoids_windows_ipv6_delay(self):
        self.assertEqual(
            orch._resolve_ollama_base_url("http://localhost:11434/v1"),
            "http://127.0.0.1:11434/v1",
        )
        self.assertEqual(
            orch._resolve_ollama_base_url("http://host.docker.internal:11434/v1"),
            "http://host.docker.internal:11434/v1",
        )

    def test_select_tools_for_intent_cuts_tool_schema_payload(self):
        mgr_tools = orch.get_tools_for_role("MANAGER")
        viewer_tools = orch.get_tools_for_role("VIEWER")
        full_chars = len(json.dumps(mgr_tools, ensure_ascii=False))

        # 1. Hỏi hợp đồng không có SKU -> chỉ còn 1 công cụ search_contract_clauses
        c_tools = orch.select_tools_for_intent(
            mgr_tools,
            audit_intent=False,
            contract_intent=True,
            sku_present=False,
            has_pr_intent=False,
            has_supplier_intent=False,
            has_forecast_intent=False,
            prompt_text="Phạt giao trễ của NCC giao nhanh (FOODS) là bao nhiêu?",
        )
        self.assertEqual([t["function"]["name"] for t in c_tools], ["search_contract_clauses"])
        self.assertLess(len(json.dumps(c_tools, ensure_ascii=False)), full_chars * 0.25)

        # 2. Hỏi kiểm toán -> chỉ còn 3 công cụ đọc kiểm toán
        a_tools = orch.select_tools_for_intent(
            mgr_tools,
            audit_intent=True,
            contract_intent=False,
            sku_present=False,
            has_pr_intent=False,
            has_supplier_intent=False,
            has_forecast_intent=False,
            prompt_text="Có bao nhiêu phiếu đã duyệt có cảnh báo hợp đồng?",
        )
        self.assertEqual(
            {t["function"]["name"] for t in a_tools},
            {"query_purchase_requests", "get_purchase_request_audit", "get_supplier_compliance"},
        )

        # 3. Hỏi thuần dự báo -> chỉ còn get_forecasts_summary
        f_tools = orch.select_tools_for_intent(
            mgr_tools,
            audit_intent=False,
            contract_intent=False,
            sku_present=True,
            has_pr_intent=False,
            has_supplier_intent=False,
            has_forecast_intent=True,
            prompt_text="Tuần sau FOODS_3_795 ở CA_1 bán bao nhiêu?",
        )
        self.assertEqual([t["function"]["name"] for t in f_tools], ["get_forecasts_summary"])

        # 4. Hỏi tồn kho/lập phiếu -> bỏ 4 công cụ hợp đồng & kiểm toán; VIEWER vẫn không có create_purchase_request
        pr_tools_mgr = orch.select_tools_for_intent(
            mgr_tools,
            audit_intent=False,
            contract_intent=False,
            sku_present=True,
            has_pr_intent=True,
            has_supplier_intent=False,
            has_forecast_intent=False,
            prompt_text="Kiểm tra tồn kho và lập phiếu FOODS_3_795 tại CA_1",
        )
        mgr_names = {t["function"]["name"] for t in pr_tools_mgr}
        self.assertIn("create_purchase_request", mgr_names)
        self.assertNotIn("query_purchase_requests", mgr_names)
        self.assertNotIn("search_contract_clauses", mgr_names)
        self.assertLess(len(json.dumps(pr_tools_mgr, ensure_ascii=False)), full_chars * 0.6)

        pr_tools_viewer = orch.select_tools_for_intent(
            viewer_tools,
            audit_intent=False,
            contract_intent=False,
            sku_present=True,
            has_pr_intent=False,
            has_supplier_intent=False,
            has_forecast_intent=False,
            prompt_text="Kiểm tra tồn kho FOODS_3_795 ở CA_1",
        )
        self.assertNotIn("create_purchase_request", {t["function"]["name"] for t in pr_tools_viewer})

    def test_prune_system_prompt_preserves_safety_and_cuts_irrelevant_sections(self):
        raw = orch._load_system_prompt()
        pruned_contract = orch.prune_system_prompt_for_intent(
            raw,
            audit_intent=False,
            contract_intent=True,
            sku_present=False,
            prompt_text="Điều khoản phạt giao trễ của NCC giao nhanh (FOODS)?",
        )
        self.assertIn("## Phần 1", pruned_contract)
        self.assertIn("## Phần 6", pruned_contract)
        self.assertNotIn("## Phần 2", pruned_contract)
        self.assertNotIn("## Phần 7", pruned_contract)
        self.assertLess(len(pruned_contract), len(raw) * 0.55)

        pruned_proc = orch.prune_system_prompt_for_intent(
            raw,
            audit_intent=False,
            contract_intent=False,
            sku_present=True,
            prompt_text="Kiểm tra tồn kho và lập phiếu FOODS_3_795 tại CA_1",
        )
        self.assertIn("## Phần 1", pruned_proc)
        self.assertIn("## Phần 2", pruned_proc)
        self.assertNotIn("## Phần 6", pruned_proc)
        self.assertNotIn("## Phần 7", pruned_proc)

    def test_embeddings_sends_keep_alive_to_release_vram(self):
        fake_resp = MagicMock()
        fake_resp.raise_for_status.return_value = None
        fake_resp.json.return_value = {"embeddings": [[0.0] * emb.EMBED_DIM]}
        fake_client = MagicMock()
        fake_client.post.return_value = fake_resp

        with patch.object(emb, "_get_http_client", return_value=fake_client):
            vecs = emb.embed_texts(["điều khoản thanh toán"])
            self.assertEqual(len(vecs), 1)
            sent_json = fake_client.post.call_args.kwargs["json"]
            self.assertEqual(sent_json["keep_alive"], config.EMBED_KEEP_ALIVE)


if __name__ == "__main__":
    unittest.main()

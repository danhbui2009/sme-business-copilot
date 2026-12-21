import json
import threading
import unittest
from datetime import date
from urllib.request import Request, urlopen
from unittest.mock import patch

from studio import business_engine as engine, product_app
from studio.advanced_rag import AdvancedKnowledgeIndex, RetrievalContext
from studio.explanation_contract import ExplanationContractError, parse_and_validate_explanation
from studio.rag_demo import ADVANCED_ROOT, DATABASE


class _GroundedModel:
    calls = 0
    prompt = ""

    def __init__(self, model_id):
        self.model_id = model_id
        self.last_metrics = {"test_double": True}

    def generate(self, prompt, timeout, *, num_predict=128, response_schema=None):
        type(self).calls += 1
        type(self).prompt = prompt
        return json.dumps({
            "explanation": "Overdue follow-up opportunity status uses last interaction and stage intervals for open records.",
            "referenced_fact_ids": ["FACT2"],
            "referenced_evidence_ids": ["E1"],
        })


class GroundingSelectionTests(unittest.TestCase):
    def setUp(self):
        # Offline-only integration of the historical model-double contract.
        # Production defaults remain deterministic-first and generation-disabled.
        self.experimental_patch = patch.object(product_app, "EXPERIMENTAL_GENERATION_ENABLED", True)
        self.experimental_patch.start()
        _GroundedModel.calls = 0
        _GroundedModel.prompt = ""

    def tearDown(self):
        self.experimental_patch.stop()

    def _citations(self):
        config, _ = engine.load_configuration("b2b-consulting", date(2026, 12, 10))
        return engine._check_knowledge_conflict("b2b-consulting", date(2026, 12, 10), config)["citations"]

    def test_policy_claim_selects_approved_stage_interval_not_top_generic_summary(self):
        citations = self._citations()
        summary = next(c for c in citations if c["document_type"] != "policy")
        policy = next(c for c in citations if c["document_type"] == "policy")
        selected, support = engine._select_grounding_evidence(
            [summary, policy], workspace_id="b2b-consulting", as_of="2026-12-10",
            overdue_records=[{"opportunity_id": "DEAL-Q", "stage": "qualified", "interval_days": 2}],
            intervals={"Qualified": 2}, relevant_terms={"overdue"})
        self.assertNotEqual(selected[0]["document_id"], summary["document_id"])
        self.assertIn("Qualified opportunities: follow up every 2 calendar days", selected[0]["excerpt"])
        self.assertEqual(support, {"FACT2": {"qualified"}})

    def test_actual_serialized_request_contains_policy_excerpt_and_claim_mapping(self):
        with patch("studio.ai_harness.OllamaLocalAdapter", _GroundedModel):
            result = engine.business_query(
                "b2b-consulting", "Which follow-ups are overdue, and what evidence explains why?",
                as_of="2026-12-10", route="INTEGRATED", kpi_id="functional.overdue_follow_up_count",
                model_mode="ollama", model_name="qwen2.5:1.5b-instruct")
        packet = json.loads(_GroundedModel.prompt.rsplit("\n", 1)[-1])
        self.assertEqual(_GroundedModel.calls, 1)
        self.assertEqual(result["model_explanation_status"], "CURRENT_PASS")
        self.assertEqual(packet["evidence"][0]["document_version"], 2)
        self.assertEqual(packet["evidence"][0]["approval_status"], "APPROVED")
        self.assertIn("Qualified opportunities: follow up every 2 calendar days", packet["evidence"][0]["excerpt"])
        self.assertEqual(packet["facts"][1]["applicable_stage_intervals"], {"qualified": 2})
        self.assertEqual(result["model_evidence_aliases"][0]["document_id"], packet["evidence"][0]["document_id"])

    def test_policy_conflict_prevents_model_dispatch(self):
        conflict = {"status": "CONFLICT", "discrepancies": [{"stage": "Qualified"}], "citations": [],
                    "model_inference": "NOT_INVOKED"}
        with patch.object(engine, "_check_knowledge_conflict", return_value=conflict), \
             patch("studio.ai_harness.OllamaLocalAdapter", _GroundedModel):
            result = engine.business_query(
                "b2b-consulting", "Which follow-ups are overdue, and what evidence explains why?",
                as_of="2026-12-10", route="INTEGRATED", kpi_id="functional.overdue_follow_up_count",
                model_mode="ollama", model_name="qwen2.5:1.5b-instruct")
        self.assertEqual(result["status"], "POLICY_CONFIGURATION_CONFLICT")
        self.assertEqual(_GroundedModel.calls, 0)
        self.assertEqual(result["model_inference"], "NOT_LLM_DETERMINISTIC")

    def test_application_does_not_label_model_double_as_genuine(self):
        from studio import product_app
        ready = threading.Event()
        holder = {}
        def serve():
            product_app.serve("127.0.0.1", 0, server_ready=lambda server: (holder.update(server=server), ready.set()))
        _GroundedModel.calls = 0
        with patch("studio.ai_harness.OllamaLocalAdapter", _GroundedModel):
            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            self.assertTrue(ready.wait(10))
            server = holder["server"]
            port = server.server_port
            payload = {"workspace": "b2b-consulting", "route": "integrated", "effective_date": "2026-12-10",
                       "question": "Which follow-ups are overdue, and what evidence explains why?",
                       "model_mode": "ollama", "retrieval_mode": "lexical"}
            request = Request(f"http://127.0.0.1:{port}/api/query", data=json.dumps(payload).encode(),
                              headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"},
                              method="POST")
            try:
                with urlopen(request, timeout=30) as response:
                    body = json.loads(response.read().decode("utf-8"))
                    self.assertEqual(response.status, 200)
            finally:
                server.shutdown()
                thread.join(10)
        self.assertEqual(_GroundedModel.calls, 1)
        self.assertEqual(body["response_type"], "OFFLINE_MODEL_DOUBLE_VALIDATION")
        self.assertFalse(body["genuine_inference"])

    def test_irrelevant_existing_citation_is_rejected_as_unsupported(self):
        raw = json.dumps({"explanation": "Overdue follow-up opportunity status uses last interaction and stage intervals for open records.",
                          "referenced_fact_ids": ["FACT2"], "referenced_evidence_ids": ["E1"]})
        with self.assertRaisesRegex(ExplanationContractError, "citation_does_not_support_referenced_claim"):
            parse_and_validate_explanation(raw, allowed_fact_ids={"FACT2"}, allowed_evidence_ids={"E1"},
                specific_terms={"overdue", "follow"}, required_terms={"overdue", "opportunit", "last", "interact", "stage", "interval"},
                evidence_support={"E1": {"FACT1"}}, required_fact_ids={"FACT2"})

    def test_invalid_policy_metadata_or_interval_fails_closed(self):
        citation = next(c for c in self._citations() if c["document_type"] == "policy")
        variants = [
            {**citation, "document_version": 1},
            {**citation, "effective_from": "2027-01-01", "lifecycle_status": "FUTURE"},
            {**citation, "lifecycle_status": "SUPERSEDED"},
            {**citation, "approval_status": "DRAFT"},
            {**citation, "workspace_id": "insurance"},
            {**citation, "excerpt": "Qualified opportunities follow up every 9 calendar days."},
        ]
        for bad in variants:
            with self.subTest(metadata=bad):
                selected, _ = engine._select_grounding_evidence(
                    [bad], workspace_id="b2b-consulting", as_of="2026-12-10",
                    overdue_records=[{"stage": "Qualified"}], intervals={"Qualified": 2}, relevant_terms=set())
                self.assertEqual(selected, [])

    def test_missing_policy_prevents_dispatch_before_reservation(self):
        config, _ = engine.load_configuration("b2b-consulting", date(2026, 12, 10))
        knowledge = engine._check_knowledge_conflict("b2b-consulting", date(2026, 12, 10), config)
        knowledge["citations"] = [c for c in knowledge["citations"] if c["document_type"] != "policy"]
        with patch.object(engine, "_check_knowledge_conflict", return_value=knowledge), \
             patch("studio.ai_harness.OllamaLocalAdapter", _GroundedModel):
            result = engine.business_query(
                "b2b-consulting", "Which follow-ups are overdue, and what evidence explains why?",
                as_of="2026-12-10", route="INTEGRATED", kpi_id="functional.overdue_follow_up_count",
                model_mode="ollama", model_name="qwen2.5:1.5b-instruct")
        self.assertEqual(result["status"], "INSUFFICIENT_EVIDENCE")
        self.assertEqual(result["model_inference"], "NOT_INVOKED")
        self.assertEqual(_GroundedModel.calls, 0)

    def test_changed_interval_uses_current_configured_value(self):
        citations = self._citations()
        policy = next(c for c in citations if c["document_type"] == "policy")
        changed_policy = {**policy, "excerpt": policy["excerpt"].replace(
            "Qualified opportunities: follow up every 2 calendar days",
            "Qualified opportunities: follow up every 4 calendar days")}
        selected, _ = engine._select_grounding_evidence(
            [changed_policy], workspace_id="b2b-consulting", as_of="2026-12-10",
            overdue_records=[{"stage": "Qualified"}], intervals={"Qualified": 4}, relevant_terms=set())
        self.assertEqual(len(selected), 1)
        self.assertIn("Qualified opportunities: follow up every 4 calendar days", selected[0]["excerpt"])

    def test_insurance_policy_and_hospitality_sop_metadata_remain_scoped(self):
        from studio.industry_packs import IndustryPackRegistry, PACK_ROOT
        from studio.product_app import _knowledge_evidence
        registry = IndustryPackRegistry(PACK_ROOT)
        insurance = _knowledge_evidence(registry.get_pack("insurance-sales-operations"),
                                        "follow up interval proposal", "2026-12-10", top_k=5)
        self.assertTrue(any(x["metadata"]["workspace_id"] == "insurance" and
                            x["metadata"]["approval_status"] == "APPROVED" and
                            "Proposal" in x["excerpt"] and "3 calendar days" in x["excerpt"] for x in insurance))
        hospitality = _knowledge_evidence(registry.get_pack("hospitality-operations"),
                                          "daily reporting occupancy procedure", "2026-12-10", top_k=5)
        self.assertTrue(any(x["metadata"]["workspace_id"] == "lotus-boutique-homestay" and
                            x["metadata"]["approval_status"] == "APPROVED" and
                            "daily reporting" in x["metadata"]["title"].casefold() and "room nights" in x["excerpt"].casefold()
                            for x in hospitality))


if __name__ == "__main__":
    unittest.main()

import csv
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from studio import business_engine as engine


ROOT = Path(__file__).resolve().parents[1]
GOLDEN = json.loads((ROOT / "projects/sme-business-copilot/evaluation/hr003/golden-v1.0.json").read_text(encoding="utf-8"))
AS_OF = "2026-12-10"


class BusinessEngineTests(unittest.TestCase):
    def test_frozen_kpi_golden_values(self):
        for kpi_id, expected in GOLDEN["expected_kpis"].items():
            workspace = expected.get("workspace_id", GOLDEN["workspace_id"])
            actual = engine.calculate_kpi(workspace, kpi_id, as_of=AS_OF,
                period_start="2026-01-01", period_end="2026-12-31")
            self.assertEqual(actual["status"], "CURRENT_PASS", kpi_id)
            self.assertEqual(actual["value_decimal"], expected["value"], kpi_id)
            self.assertEqual(actual["unit"], expected["unit"], kpi_id)
            self.assertEqual(actual["workspace_id"], workspace)
            self.assertFalse(actual["calculation_trace"]["arbitrary_code_executed"])

    def test_kpi_inventory_is_scoped_and_industry_limited(self):
        b2b = engine.list_kpis("b2b-consulting", AS_OF)
        insurance = engine.list_kpis("insurance", AS_OF)
        self.assertEqual(len(b2b), 10)
        self.assertEqual(len(insurance), 12)
        self.assertNotIn("industry.insurance_ape", {x["kpi_id"] for x in b2b})
        self.assertIn("industry.insurance_ape", {x["kpi_id"] for x in insurance})
        with self.assertRaises(PermissionError):
            engine.calculate_kpi("b2b-consulting", "industry.insurance_ape", as_of=AS_OF)

    def test_two_source_schemas_map_to_same_canonical_grain(self):
        b2b, bp = engine.load_dataset("b2b-consulting")
        insurance, ip = engine.load_dataset("insurance")
        self.assertEqual(bp["sensitivity"], "SYNTHETIC_ONLY")
        self.assertEqual(ip["sensitivity"], "SYNTHETIC_ONLY")
        for dataset in (b2b, insurance):
            self.assertEqual({"customer", "lead", "opportunity", "interaction", "order", "transaction", "target"}.issubset(dataset), True)
            self.assertEqual(len(dataset["lead"]), 100)
            self.assertEqual(len(dataset["opportunity"]), 5)
            self.assertEqual(len(dataset["interaction"]), 3)
        self.assertNotEqual(bp["sources"][0]["mapping_id"], ip["sources"][0]["mapping_id"])
        self.assertEqual(b2b["opportunity"][0]["amount"], insurance["opportunity"][0]["amount"])

    def test_approved_configuration_hierarchy_and_workspace_policies(self):
        b2b, _ = engine.load_configuration("b2b-consulting", AS_OF)
        insurance, _ = engine.load_configuration("insurance", AS_OF)
        self.assertEqual(b2b["values"]["follow_up_days_by_stage"], {"qualified": 2, "proposal": 7, "negotiation": 7})
        self.assertEqual(insurance["values"]["follow_up_days_by_stage"], {"qualified": 5, "proposal": 3, "negotiation": 4})
        self.assertEqual([x["level"] for x in b2b["provenance"]], ["PLATFORM", "INDUSTRY", "COMPANY", "WORKFLOW"])
        self.assertFalse(b2b["governance"]["external_enabled"])

    def test_effective_approved_override_changes_result_without_engine_change(self):
        override = engine.FIXTURE_ROOT / "b2b-consulting" / "configuration-override-v1.1.json"
        historical, _ = engine.load_configuration("b2b-consulting", "2025-06-01", config_path=override)
        current, _ = engine.load_configuration("b2b-consulting", AS_OF, config_path=override)
        self.assertEqual(historical["version"], "1.0.0")
        self.assertEqual(historical["values"]["follow_up_days_by_stage"]["qualified"], 2)
        self.assertEqual(current["version"], "1.1.0")
        self.assertEqual(current["values"]["follow_up_days_by_stage"]["qualified"], 4)
        actual = engine.calculate_kpi("b2b-consulting", "functional.overdue_follow_up_count", as_of=AS_OF, config_path=override)
        self.assertEqual(actual["value_decimal"], "0.000000")
        self.assertEqual(actual["configuration_version"], "1.1.0")

    def test_draft_configuration_is_ignored(self):
        config = json.loads((engine.FIXTURE_ROOT / "b2b-consulting/configuration-override-v1.1.json").read_text(encoding="utf-8"))
        for version in config["configuration_versions"]:
            if version["version"] == "1.1.0":
                version["approval_status"] = "DRAFT"
        resolved = engine.validate_configuration(config, "b2b-consulting")
        with tempfile.TemporaryDirectory(dir=engine.FIXTURE_ROOT / "b2b-consulting") as tmp:
            path = Path(tmp) / "draft-config.json"
            path.write_text(json.dumps(resolved), encoding="utf-8")
            active, _ = engine.load_configuration("b2b-consulting", AS_OF, config_path=path)
        self.assertEqual(active["version"], "1.0.0")
        self.assertEqual(active["values"]["follow_up_days_by_stage"]["qualified"], 2)

    def test_equal_specificity_conflicts_and_governance_overrides_fail_closed(self):
        config = json.loads((engine.FIXTURE_ROOT / "b2b-consulting/configuration.json").read_text(encoding="utf-8"))
        version = config["configuration_versions"][0]
        version["layers"].append({"config_id": "workflow-conflict", "level": "WORKFLOW", "approval_status": "APPROVED",
            "effective_from": "2025-01-01", "effective_to": None, "values": {"follow_up_days_by_stage": {"qualified": 9}}})
        with tempfile.TemporaryDirectory(dir=engine.FIXTURE_ROOT / "b2b-consulting") as tmp:
            path = Path(tmp) / "same-level-conflict.json"; path.write_text(json.dumps(config), encoding="utf-8")
            with self.assertRaisesRegex(engine.ConfigurationError, "conflicting equally specific"):
                engine.load_configuration("b2b-consulting", AS_OF, config_path=path)
        config = json.loads((engine.FIXTURE_ROOT / "b2b-consulting/configuration.json").read_text(encoding="utf-8"))
        config["configuration_versions"][0]["layers"][0]["values"]["external_enabled"] = True
        with self.assertRaises(PermissionError):
            engine.validate_configuration(config, "b2b-consulting")
        config = json.loads((engine.FIXTURE_ROOT / "b2b-consulting/configuration.json").read_text(encoding="utf-8"))
        config["configuration_versions"][0]["layers"][0]["values"]["shell"] = "exec('whoami')"
        with self.assertRaises(engine.ConfigurationError):
            engine.validate_configuration(config, "b2b-consulting")

    def test_cross_workspace_config_path_and_unknown_workspace_are_denied(self):
        insurance_config = engine.FIXTURE_ROOT / "insurance/configuration.json"
        with self.assertRaises(PermissionError):
            engine.load_configuration("b2b-consulting", AS_OF, config_path=insurance_config)
        with self.assertRaises(PermissionError):
            engine.load_dataset("outside-workspace")
        with self.assertRaises(PermissionError):
            engine.business_query("b2b-consulting", "Show insurance revenue", as_of=AS_OF,
                                  route="DATA_ONLY", config_path=insurance_config)

    def test_read_only_rules_cover_all_five_supported_types(self):
        b2b_rules = {x["rule_id"]: x for x in engine.list_rules("b2b-consulting", AS_OF)}
        self.assertEqual(len(b2b_rules), 5)
        interval = engine.evaluate_rule("b2b-consulting", "sales.follow_up_interval_by_stage", as_of=AS_OF, stage="qualified")
        self.assertEqual(interval["result"], {"stage": "qualified", "interval_days": 2, "unit": "calendar days"})
        insurance = engine.evaluate_rule("insurance", "sales.follow_up_interval_by_stage", as_of=AS_OF, stage="qualified")
        self.assertEqual(insurance["result"]["interval_days"], 5)
        overdue = engine.evaluate_rule("b2b-consulting", "sales.overdue_follow_up_detection", as_of=AS_OF)
        self.assertEqual(overdue["result"]["overdue_count"], 1)
        stage_ok = engine.evaluate_rule("b2b-consulting", "sales.stage_eligibility", as_of=AS_OF, stage="won")
        self.assertTrue(stage_ok["result"]["eligible"])
        ineligible = engine.evaluate_rule("b2b-consulting", "sales.stage_eligibility", as_of=AS_OF, stage="unknown")
        self.assertFalse(ineligible["result"]["eligible"])
        threshold = engine.evaluate_rule("b2b-consulting", "finance.gross_margin_threshold", as_of=AS_OF)
        self.assertTrue(threshold["result"]["passed"])
        missing = engine.evaluate_rule("b2b-consulting", "sales.missing_required_information", as_of=AS_OF)
        self.assertEqual(missing["result"]["missing_records"], [
            {"opportunity_id": "DEAL-L", "fields": ["decision_maker"]}
        ])

    def test_knowledge_data_integrated_routes_and_policy_configuration_conflict(self):
        know = engine.business_query("b2b-consulting", "What does the follow-up policy say?", as_of=AS_OF, route="KNOWLEDGE_ONLY")
        self.assertEqual(know["route"], "KNOWLEDGE_ONLY"); self.assertTrue(know["knowledge_evidence"])
        data = engine.business_query("b2b-consulting", "What is the open pipeline value?", as_of=AS_OF, route="DATA_ONLY")
        self.assertEqual(data["business_data"]["value_decimal"], "150000.000000"); self.assertEqual(data["knowledge_evidence"], [])
        integrated = engine.business_query("insurance", "Summarize open pipeline and follow-up policy", as_of=AS_OF, route="INTEGRATED")
        self.assertEqual(integrated["status"], "CURRENT_PASS"); self.assertTrue(integrated["business_data"]); self.assertTrue(integrated["knowledge_evidence"])
        override = engine.FIXTURE_ROOT / "b2b-consulting" / "configuration-override-v1.1.json"
        conflict = engine.business_query("b2b-consulting", "Summarize open pipeline and follow-up policy", as_of=AS_OF, route="INTEGRATED", config_path=override)
        self.assertEqual(conflict["status"], "POLICY_CONFIGURATION_CONFLICT")
        self.assertIn("silently selected", conflict["answer"])
        self.assertEqual(conflict["business_data"]["value_decimal"], "150000.000000")

    def test_explanation_layer_is_optional_and_cannot_replace_deterministic_values(self):
        from studio.ai_harness import OllamaLocalAdapter
        class LocalModelStub:
            model_id = "qwen2.5:1.5b-instruct"
            last_metrics = {"total_duration": 1}
            def __init__(self, name):
                self.model_id = name
            def generate(self, prompt, timeout, *, num_predict=128, response_schema=None):
                self.num_predict = num_predict
                self.prompt = prompt
                return json.dumps({"explanation": "Open pipeline sums eligible opportunity amounts within configured open stages.",
                                   "referenced_fact_ids": ["FACT1"], "referenced_evidence_ids": ["E1"]})
        observed=[]
        with patch("studio.ai_harness.OllamaLocalAdapter", LocalModelStub):
            output = engine.business_query("b2b-consulting", "Summarize open pipeline and follow-up policy", as_of=AS_OF,
                route="INTEGRATED", model_mode="ollama", model_name="qwen2.5:1.5b-instruct", attempt_observer=observed.append)
        self.assertEqual(output["model_inference"], "REAL_LOCAL_LLM")
        self.assertEqual(output["business_data"]["value_decimal"], "150000.000000")
        self.assertIn("150000.000000", output["answer"])
        self.assertEqual(output["model_explanation_status"], "CURRENT_PASS")
        self.assertEqual([x["phase"] for x in observed], ["ATTEMPT_STARTED", "RAW_RESPONSE", "VALIDATION"])
        self.assertTrue(observed[0]["prompt_sha256"])
        self.assertEqual(observed[-1]["validation"], "CURRENT_PASS")
        with patch("studio.ai_harness.OllamaLocalAdapter", LocalModelStub):
            conflict = engine.business_query("b2b-consulting", "Summarize open pipeline and follow-up policy", as_of=AS_OF,
                route="INTEGRATED", config_path=engine.FIXTURE_ROOT / "b2b-consulting/configuration-override-v1.1.json",
                model_mode="ollama", model_name="qwen2.5:1.5b-instruct")
        self.assertEqual(conflict["status"], "POLICY_CONFIGURATION_CONFLICT")
        self.assertNotIn("model_explanation", conflict)

    def test_mixed_currency_duplicate_ids_and_invalid_dates_refuse_execution(self):
        source_root = engine.FIXTURE_ROOT / "b2b-consulting"
        with tempfile.TemporaryDirectory() as tmp:
            fixture_root = Path(tmp) / "hr003"
            root = fixture_root / "b2b-consulting"
            shutil.copytree(source_root, root)
            data = root / "data/opportunities-source.csv"
            with data.open(encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            rows[0]["currency"] = "EUR"
            with data.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=rows[0].keys()); writer.writeheader(); writer.writerows(rows)
            with patch.object(engine, "FIXTURE_ROOT", fixture_root):
                with self.assertRaisesRegex(engine.DataValidationError, "mixed currencies"):
                    engine.load_dataset("b2b-consulting")
            shutil.copytree(source_root, root, dirs_exist_ok=True)
            data = root / "data/opportunities-source.csv"
            with data.open(encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            rows[1]["deal_ref"] = rows[0]["deal_ref"]
            with data.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=rows[0].keys()); writer.writeheader(); writer.writerows(rows)
            with patch.object(engine, "FIXTURE_ROOT", fixture_root):
                with self.assertRaisesRegex(engine.DataValidationError, "duplicate canonical ID"):
                    engine.load_dataset("b2b-consulting")
            shutil.copytree(source_root, root, dirs_exist_ok=True)
            data = root / "data/opportunities-source.csv"
            with data.open(encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            rows[0]["opened_on"] = "not-a-date"
            with data.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=rows[0].keys()); writer.writeheader(); writer.writerows(rows)
            with patch.object(engine, "FIXTURE_ROOT", fixture_root):
                with self.assertRaisesRegex(engine.DataValidationError, "invalid date field"):
                    engine.load_dataset("b2b-consulting")

    def test_unsupported_actions_and_untrusted_prompts_are_refused(self):
        with self.assertRaises(PermissionError):
            engine.business_query("b2b-consulting", "Email customers and change the policy", as_of=AS_OF)
        with self.assertRaises(engine.ConfigurationError):
            engine._validate_kpi_definition({"kpi_id": "unsafe", "display_name": "unsafe", "category": "UNIVERSAL", "domain": "x",
                "version": "1.0.0", "entity": "x", "operation": "PYTHON", "unit": "x", "calculation_mode": "DETERMINISTIC",
                "approval_status": "APPROVED", "effective_from": "2025-01-01", "null_handling": "ERROR", "zero_denominator": "ERROR"})


if __name__ == "__main__":
    unittest.main()

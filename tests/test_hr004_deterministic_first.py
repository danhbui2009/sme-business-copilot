import http.client
import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from studio import product_app


class DeterministicFirstApplicationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        parent = product_app.PROJECT / "state" / "hr004"
        parent.mkdir(parents=True, exist_ok=True)
        cls.temp = tempfile.TemporaryDirectory(prefix="deterministic-first-r1-", dir=parent)
        cls.state = Path(cls.temp.name)
        cls.patches = [
            patch.object(product_app, "STATE", cls.state),
            patch.object(product_app, "AUDIT", cls.state / "audit.jsonl"),
            patch.object(product_app, "KNOWLEDGE_DB", cls.state / "knowledge.sqlite3"),
            patch.object(product_app, "EXPERIMENTAL_GENERATION_ENABLED", False),
        ]
        for item in cls.patches:
            item.start()
        cls.ready = threading.Event()
        cls.server_box = []

        def ready(server):
            cls.server_box.append(server)
            cls.ready.set()

        cls.thread = threading.Thread(
            target=product_app.serve,
            kwargs={"host": "127.0.0.1", "port": 0, "model_mode": "deterministic", "server_ready": ready},
            daemon=True,
        )
        cls.thread.start()
        if not cls.ready.wait(10):
            raise RuntimeError("deterministic-first test server did not start")
        cls.server = cls.server_box[0]
        cls.port = cls.server.server_port
        cls.origin = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join(timeout=5)
        for item in reversed(cls.patches):
            item.stop()
        cls.temp.cleanup()

    def request(self, method, path, payload=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        headers = {"Host": f"127.0.0.1:{self.port}", "Origin": self.origin}
        body = None
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers.update({"Content-Type": "application/json", "Content-Length": str(len(body))})
        conn.request(method, path, body, headers)
        response = conn.getresponse()
        raw = response.read()
        status = response.status
        conn.close()
        content_type = response.getheader("Content-Type", "")
        if "application/json" in content_type:
            return status, json.loads(raw)
        return status, raw.decode("utf-8")

    def test_application_and_health_identify_deterministic_first_mode(self):
        status, health = self.request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["execution_mode"], "DETERMINISTIC_FIRST")
        self.assertFalse(health["experimental_generation_enabled"])
        self.assertFalse(health["external_enabled"])
        self.assertEqual(health["retrieval_modes"]["lexical"], "runtime-independent")
        status, html = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("Experimental generation disabled", html)
        self.assertIn('option value="ollama" disabled', html)

    def test_three_synthetic_workspaces_support_all_query_routes_without_generation(self):
        generation = patch.object(product_app.OllamaLocalAdapter, "generate", side_effect=AssertionError("generation must remain disabled"))
        pack_cases = [
            ("b2b-consulting", "2026-12-10", "What is the overdue follow-up count and applicable policy?", "overdue"),
            ("insurance", "2026-12-10", "What are the insurance APE and persistency rate?", "APE"),
            ("lotus-boutique-homestay", "2026-01-30", "What are occupancy, ADR and RevPAR?", "RevPAR"),
        ]
        with generation as mocked:
            for workspace, effective_date, data_question, marker in pack_cases:
                status, state = self.request("GET", f"/api/state?workspace={workspace}&as_of={effective_date}")
                self.assertEqual(status, 200, workspace)
                self.assertEqual(state["workspace"], workspace)
                status, config = self.request("GET", f"/api/config?workspace={workspace}")
                self.assertEqual(status, 200, workspace)
                self.assertEqual(config["workspace"], workspace)
                status, data_answer = self.request("POST", "/api/query", {
                    "workspace": workspace, "route": "data-only", "question": data_question,
                    "effective_date": effective_date, "retrieval_mode": "lexical", "model_mode": "deterministic",
                })
                self.assertEqual(status, 200, workspace)
                self.assertEqual(data_answer["execution_mode"], "DETERMINISTIC_FIRST")
                self.assertFalse(data_answer["genuine_inference"])
                self.assertFalse(data_answer["model_invoked"])
                self.assertIn(marker.lower(), data_answer["answer"].lower())

                knowledge_question = {
                    "b2b-consulting": "What is the Qualified follow-up interval?",
                    "insurance": "What is the Qualified follow-up policy?",
                    "lotus-boutique-homestay": "What does the Daily Reporting SOP require?",
                }[workspace]
                status, knowledge = self.request("POST", "/api/query", {
                    "workspace": workspace, "route": "knowledge-only", "question": knowledge_question,
                    "effective_date": effective_date, "retrieval_mode": "lexical", "model_mode": "deterministic",
                })
                self.assertEqual(status, 200, workspace)
                self.assertEqual(knowledge["response_type"], "GROUNDED_KNOWLEDGE")
                self.assertEqual(knowledge["execution_mode"], "DETERMINISTIC_FIRST")
                self.assertFalse(knowledge["genuine_inference"])
                self.assertTrue(knowledge["citations"], workspace)
                self.assertTrue(all(c["workspace_id"] == workspace for c in knowledge["citations"]))

                integrated_question = {
                    "b2b-consulting": "Explain the overdue follow-up result and policy.",
                    "insurance": "Explain the APE result with the applicable policy evidence.",
                    "lotus-boutique-homestay": "Explain occupancy and the Daily Reporting SOP.",
                }[workspace]
                status, integrated = self.request("POST", "/api/query", {
                    "workspace": workspace, "route": "integrated", "question": integrated_question,
                    "effective_date": effective_date, "retrieval_mode": "lexical", "model_mode": "deterministic",
                })
                self.assertEqual(status, 200, workspace)
                self.assertEqual(integrated["execution_mode"], "DETERMINISTIC_FIRST")
                self.assertFalse(integrated["genuine_inference"])
                self.assertFalse(integrated["model_invoked"])
                self.assertEqual(integrated["workspace"], workspace)
                self.assertTrue(integrated["answer"], workspace)
            self.assertEqual(mocked.call_count, 0)

    def test_experimental_generation_is_denied_before_any_dispatch(self):
        generation = patch.object(product_app.OllamaLocalAdapter, "generate", side_effect=AssertionError("must not dispatch"))
        with generation as mocked:
            status, result = self.request("POST", "/api/query", {
                "workspace": "b2b-consulting", "route": "integrated",
                "question": "Explain overdue follow-up policy", "effective_date": "2026-12-10",
                "retrieval_mode": "lexical", "model_mode": "ollama",
            })
        self.assertEqual(status, 403)
        self.assertEqual(result["status"], "EXPERIMENTAL_GENERATION_DISABLED")
        self.assertEqual(result["execution_mode"], "DETERMINISTIC_FIRST")
        self.assertFalse(result["model_invoked"])
        self.assertFalse(result["genuine_inference"])
        self.assertFalse(result["external_enabled"])
        self.assertEqual(mocked.call_count, 0)


if __name__ == "__main__":
    unittest.main()

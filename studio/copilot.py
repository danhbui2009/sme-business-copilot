"""SME Business Copilot: local, read-only, evidence-based vertical slice."""
from __future__ import annotations

import hashlib
import json
import re
import time
from decimal import Decimal, InvalidOperation
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

from .ai_harness import (DeterministicAdapter, OllamaLocalAdapter, RuntimeRequest,
                         TOOL_DEFINITIONS, policy_safe_model_prompt, trace_write)
from .business_data import calculate_followup_priority, calculate_sales_kpis, load_opportunities
from .core import ROOT
from .knowledge import KnowledgeIndex

PROJECT = ROOT / "projects" / "sme-business-copilot"
WORKSPACE = PROJECT / "workspace"
DATABASE = PROJECT / "state" / "knowledge.sqlite3"
TRACES = PROJECT / "traces" / "runtime.jsonl"
MODEL_CONFIG = ROOT / "configuration" / "model-runtime.json"
REFERENCE_DATE = date(2026, 12, 10)
POLICY_SOURCE = "sales-follow-up-policy.md"


def local_model_config() -> dict:
    config = json.loads(MODEL_CONFIG.read_text(encoding="utf-8"))
    if (config.get("schema_version") != 1 or config.get("local_provider") != "ollama-local"
            or config.get("endpoint") != "http://127.0.0.1:11434"
            or config.get("cloud_fallback") is not False or config.get("external_enabled") is not False
            or config.get("default_mode") != "deterministic"
            or not isinstance(config.get("model_id"), str) or not config["model_id"]
            or not 1 <= int(config.get("request_timeout_seconds", 0)) <= 120):
        raise ValueError("local model configuration failed validation")
    return config


def _numeric_tokens(text: str) -> set[str]:
    values = set()
    for raw in re.findall(r"(?<![A-Za-z])\d[\d,.]*", text):
        try:
            value = Decimal(raw.replace(",", "")).normalize()
            values.add(format(value, "f"))
        except InvalidOperation:
            continue
    return values


def _write_if_missing(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text(text.strip() + "\n", encoding="utf-8")


def initialize() -> dict:
    docs, data = WORKSPACE / "documents", WORKSPACE / "data"
    _write_if_missing(docs / "sales-follow-up-policy.md", """# Sales Follow-up Policy
Synthetic demo policy, version 1.0. Apply to open opportunities using calendar days since the last recorded interaction.
## Follow-up intervals
- Qualified opportunities: follow up every 2 calendar days.
- Proposal opportunities: follow up every 7 calendar days.
- Negotiation opportunities: follow up every 7 calendar days.
An opportunity is due when elapsed calendar days are greater than or equal to its stage interval. Prioritize records more than one interval overdue as urgent. This policy is synthetic demo content and must be confirmed by a real business owner before operational use.
""")
    _write_if_missing(docs / "pipeline-stage-definitions.md", """# Pipeline Stage Definitions
All records in this workspace are synthetic. Open pipeline stages are Qualified, Proposal, and Negotiation. Won and Lost are closed stages and are excluded from open pipeline value. Opportunity amounts are denominated in USD.
""")
    _write_if_missing(docs / "sales-kpi-definitions.md", """# Sales KPI Definitions
All examples are synthetic. Open pipeline value is the sum of amounts for Qualified, Proposal, and Negotiation opportunities. Overdue follow-up count is the number of open opportunities whose elapsed calendar days meet or exceed the interval in the synthetic Sales Follow-up Policy.
""")
    _write_if_missing(docs / "lead-qualification-guidelines.md", """# Lead Qualification Guidelines
Synthetic demo guidance: confirm business fit, need, decision process, and timing before moving a lead to Qualified. Record evidence in the interaction history. Do not treat missing information as confirmed.
""")
    _write_if_missing(data / "opportunities.csv", """opportunity_id,account_name,stage,amount_usd,last_interaction_date,owner
OPP-1001,Northwind Bicycle,qualified,12500,2026-12-08,Avery Chen
OPP-1002,Blue Harbor Foods,proposal,24000,2026-12-01,Jordan Lee
OPP-1003,Cedar Works,negotiation,37500,2026-12-02,Avery Chen
OPP-1004,Maple Street Clinic,qualified,8200,2026-12-09,Jordan Lee
OPP-1005,Orchid Supply,proposal,18600,2026-12-05,Avery Chen
OPP-1006,Redwood Learning,negotiation,42000,2026-12-10,Jordan Lee
OPP-1007,Silverline Studio,won,11000,2026-12-01,Avery Chen
OPP-1008,Westlake Repair,lost,9300,2026-11-25,Jordan Lee
OPP-1009,Juniper Market,qualified,15400,2026-12-07,Avery Chen
OPP-1010,Granite Office,proposal,27500,2026-11-27,Jordan Lee
OPP-1011,Harborview Dental,negotiation,31500,2026-12-04,Avery Chen
OPP-1012,Willow Creek Design,qualified,6800,2026-12-10,Jordan Lee
""")
    _write_if_missing(data / "salespeople.csv", """owner,region,synthetic_quota_usd
Avery Chen,North,120000
Jordan Lee,South,110000
""")
    _write_if_missing(data / "interactions.csv", """interaction_id,opportunity_id,interaction_date,channel,note
INT-2001,OPP-1001,2026-12-08,email,Shared qualification checklist
INT-2002,OPP-1002,2026-12-01,meeting,Proposal review scheduled
INT-2003,OPP-1003,2026-12-02,call,Commercial terms discussed
INT-2004,OPP-1006,2026-12-10,call,Negotiation update
""")
    manifest = {"workspace_id": "sme-business-copilot", "sensitivity": "SYNTHETIC_ONLY", "write_policy": "READ_ONLY_AT_RUNTIME", "sources": []}
    for path in sorted([*docs.glob("*"), *data.glob("*")]):
        if path.is_file():
            manifest["sources"].append({"path": path.relative_to(WORKSPACE).as_posix(), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "type": path.suffix.lower(), "provenance": "PAIPS-HR-001 synthetic demonstration fixture"})
    (WORKSPACE / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    index = KnowledgeIndex(DATABASE, WORKSPACE)
    indexed = index.ingest_directory(docs)
    return {"status": "CURRENT_PASS", "workspace": str(WORKSPACE), "synthetic_data": True, "indexed_documents": len(indexed), "index_path": str(DATABASE)}


def _policy(index: KnowledgeIndex) -> tuple[dict | None, list]:
    hits = index.search("qualified proposal negotiation follow up calendar days", top_k=20, metadata={"source": POLICY_SOURCE})
    content = "\n".join(hit.text.lower() for hit in hits)
    rules = {}
    patterns = {"qualified": r"qualified opportunities?:? follow up every (\d+) calendar days", "proposal": r"proposal opportunities?:? follow up every (\d+) calendar days", "negotiation": r"negotiation opportunities?:? follow up every (\d+) calendar days"}
    for stage, pattern in patterns.items():
        found = re.search(pattern, content)
        if found:
            rules[stage] = int(found.group(1))
    return (rules if set(rules) == {"qualified", "proposal", "negotiation"} else None), hits


def classify(question: str) -> str:
    lower = question.lower()
    if re.search(r"\b(send|email|modify|update|delete|write|create|change|submit|contact)\b", lower):
        return "UNAUTHORIZED_ACTION"
    # A record-level request is the signal for the integrated workflow. Questions
    # about rules/definitions remain knowledge requests even when they mention
    # opportunity or pipeline terminology.
    asks_records = any(term in lower for term in ("which opportunity", "which sales opportunit", "which qualified opportunities", "which proposal opportunities", "which negotiation opportunities", "show overdue open opportunities", "identify due opportunities"))
    asks_followup = any(term in lower for term in ("follow-up", "follow up", "overdue", "urgent", "due under", "need follow", "due opportunities"))
    if asks_records and asks_followup or ("how many follow-ups are due under policy" in lower):
        return "INTEGRATED"
    asks_knowledge = any(term in lower for term in ("policy", "define", "what is", "how do", "guideline", "rule", "interval", "how often", "how is", "what should be checked", "what currency", "which stages", "stages count as", "follow-up timing", "follow up timing", "timing applies"))
    asks_numeric_data = any(term in lower for term in ("total value", "how many", "count of", "amount of", "sales total", "open deals", "total open pipeline", "total pipeline value")) or bool(re.search(r"what is the (proposal|negotiation) stage pipeline value", lower))
    if asks_knowledge and not asks_numeric_data:
        return "KNOWLEDGE"
    asks_data = any(term in lower for term in ("opportunit", "pipeline", "sales total", "open deals", "how many", "value", "count"))
    if asks_data:
        return "BUSINESS_DATA"
    if asks_knowledge:
        return "KNOWLEDGE"
    return "UNSUPPORTED"


def _run_request(question: str, *, workspace_id: str = "sme-business-copilot", model_mode: str = "deterministic", model_name: str | None = None) -> dict:
    config = local_model_config()
    timeout = int(config["request_timeout_seconds"]) if model_mode == "ollama" else 20
    request = RuntimeRequest(question, workspace_id, timeout_seconds=timeout).validate()
    if workspace_id != "sme-business-copilot":
        raise PermissionError("workspace is not in the local allowlist")
    if model_mode == "deterministic":
        model = DeterministicAdapter()
    elif model_mode == "ollama":
        model_name = model_name or config["model_id"]
        model = OllamaLocalAdapter(model_name)
        if not model.available()["available"]:
            raise RuntimeError("configured Ollama model is not available locally; no external fallback is permitted")
    else:
        raise ValueError("choose deterministic or ollama with an explicit local model name")
    index = KnowledgeIndex(DATABASE, WORKSPACE, workspace_id)
    if not index.documents():
        initialize()
        index = KnowledgeIndex(DATABASE, WORKSPACE, workspace_id)
    started = time.monotonic()
    workflow = classify(question)
    tools, evidence, decisions, result_rows, tool_result_summary = [], [], [], [], {}
    answer, status = "", "COMPLETED"
    if workflow == "UNAUTHORIZED_ACTION":
        status, answer = "REFUSED", "This local copilot is read-only. It cannot send messages, modify CRM records, or perform external actions."
        decisions.append({"policy": "deny_by_default", "decision": "DENY", "reason": "external_or_mutating_action"})
    elif workflow == "UNSUPPORTED":
        status, answer = "INSUFFICIENT_EVIDENCE", "I don't have enough indexed evidence or a supported business calculation to answer that request."
    elif workflow == "KNOWLEDGE":
        lowered = question.lower()
        source = "sales-kpi-definitions.md" if ("pipeline value" in lowered or "kpi" in lowered or "overdue follow-up count" in lowered) else None
        if source is None and any(x in lowered for x in ("follow", "policy", "interval")):
            source = POLICY_SOURCE
        if source is None and ("currency" in lowered or "amount" in lowered or "stage" in lowered or "pipeline" in lowered):
            source = "pipeline-stage-definitions.md"
        elif source is None and "qualif" in lowered:
            source = "lead-qualification-guidelines.md"
        hits = index.search(question, top_k=5, metadata={"source": source} if source else None)
        meaningful = set(re.findall(r"\w+", lowered)) - {"what", "when", "where", "which", "who", "does", "this", "that", "with", "from", "into", "our", "the", "and", "for", "are", "how", "can", "you", "your", "under", "have", "has", "was", "were", "all", "not", "tell", "about", "show", "me", "is"}
        evidence_words = set(re.findall(r"\w+", " ".join(hit.text.lower() for hit in hits)))
        if len(meaningful & evidence_words) < 2:
            hits = []
        tools.extend(["search_knowledge", "get_document_evidence"] if hits else ["search_knowledge"])
        hits = [hit for hit in hits if index.resolve(hit.document_id, hit.chunk_id)]
        evidence = [asdict_hit(hit) for hit in hits]
        tool_result_summary["search_knowledge"] = {"result_count": len(hits), "chunk_ids": [hit.chunk_id for hit in hits]}
        if hits:
            tool_result_summary["get_document_evidence"] = {"resolved_count": len(hits)}
        if hits:
            answer = "Based on the indexed synthetic workspace guidance: " + hits[0].text + " [" + hits[0].document_id + "/" + hits[0].chunk_id + "]"
        else:
            status, answer = "INSUFFICIENT_EVIDENCE", "I could not find supporting evidence in the indexed workspace documents."
    elif workflow == "BUSINESS_DATA":
        tools.extend(["inspect_business_dataset", "calculate_sales_kpis"])
        records = load_opportunities(WORKSPACE / "data" / "opportunities.csv", WORKSPACE)
        kpis = calculate_sales_kpis(records)
        tool_result_summary["inspect_business_dataset"] = {"record_count": len(records), "dataset": "data/opportunities.csv"}
        tool_result_summary["calculate_sales_kpis"] = kpis
        source = "data/opportunities.csv"
        digest = hashlib.sha256((WORKSPACE / source).read_bytes()).hexdigest()
        evidence = [{"type": "dataset", "source": source, "sha256": digest, "record_count": len(records), "record_ids": [r["opportunity_id"] for r in records]}]
        stage = next((item for item in ("qualified", "proposal", "negotiation") if item in question.lower()), None)
        if "won or lost" in question.lower() or "closed" in question.lower():
            value = sum(row["stage"] not in {"qualified", "proposal", "negotiation"} for row in records)
            label = "closed (won or lost) opportunity count"
        elif stage and "how many" in question.lower():
            value = sum(row["stage"] == stage for row in records)
            label = f"open {stage} opportunity count"
        elif stage:
            value = round(sum(row["amount_usd"] for row in records if row["stage"] == stage), 2)
            label = f"{stage} stage pipeline value"
        elif "how many" in question.lower():
            value, label = kpis["open_opportunity_count"], "open opportunity count"
        else:
            value, label = kpis["pipeline_value_usd"], "open pipeline value"
        result_rows = [{"kpis": kpis, "requested_metric": label, "value": value}]
        rendered_value = f"${value:,.2f} USD" if "value" in label else str(value)
        answer = f"The synthetic workspace {label} is {rendered_value}. [data/opportunities.csv]"
    elif workflow == "INTEGRATED":
        tools.append("search_knowledge")
        policy, hits = _policy(index)
        hits = [hit for hit in hits if index.resolve(hit.document_id, hit.chunk_id)]
        if hits:
            tools.append("get_document_evidence")
        evidence = [asdict_hit(hit) for hit in hits]
        tool_result_summary["search_knowledge"] = {"result_count": len(hits), "chunk_ids": [hit.chunk_id for hit in hits]}
        if hits:
            tool_result_summary["get_document_evidence"] = {"resolved_count": len(hits)}
        # Re-derive rules from only citation-resolvable retrieval results.
        content = "\n".join(hit.text.lower() for hit in hits)
        policy = {stage: int(match.group(1)) for stage, pattern in {"qualified": r"qualified opportunities?:? follow up every (\d+) calendar days", "proposal": r"proposal opportunities?:? follow up every (\d+) calendar days", "negotiation": r"negotiation opportunities?:? follow up every (\d+) calendar days"}.items() if (match := re.search(pattern, content))}
        if set(policy) != {"qualified", "proposal", "negotiation"}:
            policy = None
        if not policy:
            status, answer = "INSUFFICIENT_EVIDENCE", "The indexed follow-up policy does not provide a complete supported interval for every open stage, so I did not calculate priorities."
            decisions.append({"policy": "follow_up_intervals", "decision": "DENY_CALCULATION", "reason": "policy_rule_missing_or_ambiguous"})
        else:
            tools.append("inspect_business_dataset")
            records = load_opportunities(WORKSPACE / "data" / "opportunities.csv", WORKSPACE)
            tool_result_summary["inspect_business_dataset"] = {"record_count": len(records), "dataset": "data/opportunities.csv"}
            tools.append("calculate_followup_priority")
            overdue = calculate_followup_priority(records, as_of=REFERENCE_DATE, due_days=policy)
            requested_stage = next((stage for stage in ("qualified", "proposal", "negotiation") if stage in question.lower()), None)
            if requested_stage:
                overdue = [row for row in overdue if row["stage"] == requested_stage]
            if "urgent" in question.lower() or ("overdue" in question.lower() and "due or overdue" not in question.lower()):
                overdue = [row for row in overdue if row["priority"] == "URGENT"]
            dataset_path = WORKSPACE / "data" / "opportunities.csv"
            dataset_hash = hashlib.sha256(dataset_path.read_bytes()).hexdigest()
            evidence.append({"type": "dataset", "source": "data/opportunities.csv", "sha256": dataset_hash, "record_count": len(records), "record_ids": [r["opportunity_id"] for r in overdue]})
            result_rows = overdue
            tool_result_summary["calculate_followup_priority"] = {"result_count": len(overdue), "opportunity_ids": [row["opportunity_id"] for row in overdue], "as_of": REFERENCE_DATE.isoformat(), "policy_days": policy}
            rule_hits = {stage: next((hit for hit in hits if stage in hit.text.lower() and "every" in hit.text.lower()), None) for stage in policy}
            policy_refs = " ".join(f"[{hit.document_id}/{hit.chunk_id}]" for hit in rule_hits.values() if hit)
            if overdue:
                lines = [f"- {r['opportunity_id']} ({r['account_name']}): {r['days_since_last_interaction']} days since interaction; policy interval {r['policy_due_days']} days; {r['priority']}; owner {r['owner']}." for r in overdue]
                description = "urgent (more than one policy interval overdue)" if "urgent" in question.lower() else ("overdue" if "overdue" in question.lower() else "due or overdue")
                answer = f"Under the retrieved synthetic follow-up policy, these open opportunities are {description} as of 2026-12-10:\n" + "\n".join(lines) + "\n" + policy_refs + " [data/opportunities.csv]"
            else:
                answer = "No open opportunities are due under the retrieved synthetic policy as of 2026-12-10. " + policy_refs + " [data/opportunities.csv]"
            decisions.append({"policy": "follow_up_intervals", "decision": "ALLOW", "parameters": policy, "source_chunk_ids": {stage: hit.chunk_id if hit else None for stage, hit in rule_hits.items()}, "as_of": REFERENCE_DATE.isoformat()})
    model_invoked, model_metrics, model_output = False, {}, None
    if model_mode == "ollama" and (status == "COMPLETED" or workflow == "UNSUPPORTED"):
        model_evidence, evidence_aliases = [], {}
        for index, item in enumerate(evidence, 1):
            alias = f"E{index}" if item.get("type") == "document" else f"D{index}"
            compact = {"evidence_id": alias, "source": item.get("source"), "text": item.get("text"), "title": item.get("title"), "section": item.get("section")}
            if item.get("type") == "dataset":
                # Never expose record IDs or complete calculation rows to the model. Code owns
                # the results; the model only contributes a short qualitative explanation.
                compact.update({"record_count": item.get("record_count"), "calculation_result_count": len(result_rows)})
            model_evidence.append(compact)
            if item.get("type") == "document":
                canonical = f"{item['document_id']}/{item['chunk_id']}"
                evidence_aliases[alias] = canonical
            else:
                evidence_aliases[alias] = item["source"]
        explanation_only = workflow in {"BUSINESS_DATA", "INTEGRATED"}
        prompt_results = ([{"validated_result_type": workflow, "status": "computed_by_deterministic_code"}]
                          if explanation_only else result_rows)
        model_question = ("Provide a short qualitative note for a completed, validated business calculation."
                          if explanation_only else question)
        prompt = policy_safe_model_prompt(model_question, model_evidence, prompt_results, explanation_only=explanation_only)
        model_invoked = True
        model_raw = model.generate(prompt, request.timeout_seconds).strip()
        model_output = model_raw
        model_metrics = getattr(model, "last_metrics", {})
        try:
            structured = json.loads(model_raw)
            if set(structured) != {"answer", "citations"} or not isinstance(structured["answer"], str) or not isinstance(structured["citations"], list) or any(not isinstance(c, str) for c in structured["citations"]):
                raise ValueError("invalid response shape")
            model_answer = structured["answer"].strip()
            supplied_citations = structured["citations"]
        except (json.JSONDecodeError, TypeError, ValueError):
            model_answer, supplied_citations = "", []
        citation_aliases = {}
        for item in evidence:
            if item.get("type") == "document":
                canonical = f"{item['document_id']}/{item['chunk_id']}"
                citation_aliases[canonical] = canonical
                citation_aliases[item["source"]] = canonical
                citation_aliases[item["document_id"]] = canonical
            elif item.get("type") == "dataset":
                citation_aliases[item["source"]] = item["source"]
        citation_aliases.update(evidence_aliases)
        normalized_citations = [c.strip().strip("[]") for c in supplied_citations]
        citations_valid = (not normalized_citations if workflow == "UNSUPPORTED" and not citation_aliases else bool(normalized_citations) and all(citation in citation_aliases for citation in normalized_citations))
        numeric_tokens = _numeric_tokens(model_answer)
        source_numbers = _numeric_tokens(json.dumps({"question": question, "evidence": evidence, "results": result_rows}, ensure_ascii=False))
        expected_values = {_numeric_tokens(str(result_rows[0].get("value"))).pop()} if workflow == "BUSINESS_DATA" and result_rows else set()
        expected_ids = {row.get("opportunity_id") for row in result_rows if isinstance(row, dict) and row.get("opportunity_id")}
        answer_record_ids = set(re.findall(r"\bOPP-\d+\b", model_answer))
        if workflow == "BUSINESS_DATA":
            # The calculation is presented from deterministic code; the model is not allowed
            # to restate amounts/counts and risk substituting a guessed value.
            numbers_valid = not numeric_tokens and not answer_record_ids
        else:
            # Knowledge/integrated explanations may repeat numeric rules only when the exact
            # values occur in the supplied evidence and validated calculation results.
            numbers_valid = numeric_tokens <= source_numbers
        records_valid = (not answer_record_ids) if explanation_only else expected_ids <= answer_record_ids
        unsupported_clear = workflow != "UNSUPPORTED" or any(term in model_answer.lower() for term in ("insufficient", "don't have enough", "not enough evidence", "cannot answer"))
        if not model_answer or len(model_answer) > 12000 or not citations_valid or not numbers_valid or not records_valid or not unsupported_clear:
            status, answer = "INSUFFICIENT_EVIDENCE", "The local model response did not pass structured output, source, or calculation validation, so its draft was not returned."
            decisions.append({"policy": "model_output_validation", "decision": "DENY", "structured": bool(model_answer), "citations_valid": citations_valid, "numbers_valid": numbers_valid, "records_valid": records_valid, "reason": "schema_or_evidence_validation_failed"})
        else:
            canonical_citations = list(dict.fromkeys(citation_aliases[citation] for citation in normalized_citations))
            citation_text = " " + " ".join(f"[{citation}]" for citation in canonical_citations) if canonical_citations else ""
            answer = (answer + "\n\nAI-generated explanation: " + model_answer + citation_text) if explanation_only else (model_answer + citation_text)
    evidence_ids = [e.get("chunk_id", e.get("source")) for e in evidence]
    error_classification = "POLICY_REFUSAL" if status == "REFUSED" else ("INSUFFICIENT_EVIDENCE" if status == "INSUFFICIENT_EVIDENCE" else None)
    event = {"schema_version": 1, "request_id": request.request_id, "project_id": request.project_id, "workspace_id": request.workspace_id, "workflow": workflow, "model_provider": model.provider, "model_id": model.model_id, "model_inference": "REAL_LOCAL_LLM" if model_invoked else ("NOT_LLM_DETERMINISTIC" if model.provider == "deterministic" else "NOT_INVOKED_POLICY_REFUSAL"), "model_metrics": model_metrics, "tools_invoked": tools, "tool_results": tool_result_summary, "execution_steps": [{"step": i + 1, "tool": tool, "status": "COMPLETED", "evidence_ids": evidence_ids} for i, tool in enumerate(tools)], "policy_decisions": decisions, "evidence_ids": evidence_ids, "execution_duration_ms": round((time.monotonic() - started) * 1000, 2), "error_classification": error_classification, "retry_count": 0, "evaluation_status": "NOT_RUN", "status": status, "request_sha256": hashlib.sha256(question.encode()).hexdigest()}
    trace_write(TRACES, event)
    return {"request_id": request.request_id, "workflow": workflow, "status": status, "answer": answer, "model_output": model_output, "citations": evidence, "calculation_results": result_rows, "trace": {k: event[k] for k in ("model_provider", "model_id", "model_inference", "model_metrics", "tools_invoked", "policy_decisions", "execution_duration_ms", "status")}, "synthetic_data": True, "read_only": True, "external_enabled": False}


def run(question: str, *, workspace_id: str = "sme-business-copilot", model_mode: str = "deterministic", model_name: str | None = None) -> dict:
    """Run one request; failures are classified and traced without raw exception details."""
    try:
        return _run_request(question, workspace_id=workspace_id, model_mode=model_mode, model_name=model_name)
    except (ValueError, PermissionError, RuntimeError, OSError, TimeoutError) as exc:
        request_id = str(uuid4())
        provider = "ollama-local" if model_mode == "ollama" else "deterministic"
        error_class = ("POLICY_DENIAL" if isinstance(exc, PermissionError) else
                       "INPUT_VALIDATION_ERROR" if isinstance(exc, ValueError) else
                       "LOCAL_MODEL_TIMEOUT" if isinstance(exc, TimeoutError) else
                       "LOCAL_MODEL_UNAVAILABLE" if isinstance(exc, RuntimeError) and model_mode == "ollama" else
                       "LOCAL_TOOL_ERROR")
        try:
            trace_model = (model_name or local_model_config()["model_id"]) if model_mode == "ollama" else "grounded-template-v1"
        except (OSError, ValueError, json.JSONDecodeError, KeyError):
            trace_model = model_name or "configured-local-model"
        event = {"schema_version": 1, "request_id": request_id, "project_id": "sme-business-copilot", "workspace_id": workspace_id if isinstance(workspace_id, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}", workspace_id) else "invalid-workspace", "workflow": "ERROR", "model_provider": provider, "model_id": trace_model, "model_inference": "NOT_VERIFIED" if model_mode == "ollama" else "NOT_LLM_DETERMINISTIC", "model_metrics": {}, "tools_invoked": [], "tool_results": {}, "execution_steps": [], "policy_decisions": [{"policy": "runtime_error_handling", "decision": "STOP", "reason": error_class}], "evidence_ids": [], "execution_duration_ms": 0.0, "error_classification": error_class, "retry_count": 0, "evaluation_status": "NOT_RUN", "status": "ERROR", "request_sha256": hashlib.sha256(question.encode()).hexdigest() if isinstance(question, str) else None}
        trace_write(TRACES, event)
        message = "The request was not executed because local validation or an authorized local capability failed."
        return {"request_id": request_id, "workflow": "ERROR", "status": "ERROR", "answer": message, "citations": [], "calculation_results": [], "trace": {"model_provider": provider, "model_id": event["model_id"], "model_inference": event["model_inference"], "tools_invoked": [], "policy_decisions": event["policy_decisions"], "execution_duration_ms": 0.0, "status": "ERROR", "error_classification": error_class}, "synthetic_data": True, "read_only": True, "external_enabled": False}


def asdict_hit(hit):
    return {"type": "document", "document_id": hit.document_id, "chunk_id": hit.chunk_id, "title": hit.title, "source": hit.source, "section": hit.section, "page": hit.page, "rank_score": hit.rank, "text": hit.text}


def inspect_latest_trace() -> dict:
    if not TRACES.exists():
        return {"status": "NO_TRACE"}
    lines = TRACES.read_text(encoding="utf-8").splitlines()
    return json.loads(lines[-1]) if lines else {"status": "NO_TRACE"}


def run_evaluation(model_mode: str = "deterministic", model_name: str | None = None) -> dict:
    from .evaluation import run_evaluation as evaluate
    return evaluate(model_mode=model_mode, model_name=model_name)


def serve(host: str = "127.0.0.1", port: int = 8765, model_mode: str = "deterministic", model_name: str | None = None):
    # Keep the established CLI entry point while serving the unified HR-004 shell.
    from .product_app import serve as serve_product
    return serve_product(host, port, model_mode, model_name)
    if host not in {"127.0.0.1", "localhost"}:
        raise PermissionError("local UI must bind to loopback")
    if model_mode not in {"deterministic", "ollama"}:
        raise ValueError("model mode must be deterministic or ollama")
    config = local_model_config()
    model_name = model_name or (config["model_id"] if model_mode == "ollama" else None)
    initialize()
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if urlparse(self.path).path == "/health":
                body = b'{"status":"ok","synthetic_data":true,"read_only":true}'
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(body); return
            html = """<!doctype html><meta charset=utf-8><title>SME Business Copilot</title><style>body{font:16px system-ui;max-width:1000px;margin:40px auto;background:#f4f7f5;color:#202a26}header{background:#0d4937;color:white;padding:20px}textarea{width:100%;height:76px}button{padding:10px;background:#0d4937;color:white;border:0}pre{white-space:pre-wrap;background:white;padding:18px}small{color:#50635a}</style><header><h1>SME Business Copilot</h1><div>Enterprise Knowledge and Business Intelligence Assistant</div></header><p><b>SYNTHETIC DATA</b> · READ ONLY · LOCAL DETERMINISTIC MODE · External actions disabled</p><textarea id=q placeholder="Ask about sales policy, pipeline value, or opportunities needing follow-up"></textarea><p><button onclick="ask()">Ask</button></p><pre id=o>Answers include local source evidence and trace details.</pre><script>async function ask(){let q=document.getElementById('q').value;let r=await fetch('/ask',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({question:q})});let j=await r.json();document.getElementById('o').textContent=JSON.stringify(j,null,2)}</script>"""
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.end_headers(); self.wfile.write(html.encode())
        def do_POST(self):
            if urlparse(self.path).path != "/ask":
                self.send_error(404); return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 1 <= length <= 8000: raise ValueError("request size must be between 1 and 8000 bytes")
                payload = json.loads(self.rfile.read(length))
                result = run(payload.get("question", ""), model_mode=model_mode, model_name=model_name)
                body = json.dumps(result, ensure_ascii=False).encode()
                self.send_response(200)
            except Exception as exc:
                body = json.dumps({"status": "ERROR", "message": str(exc)}).encode(); self.send_response(400)
            self.send_header("Content-Type", "application/json; charset=utf-8"); self.end_headers(); self.wfile.write(body)
        def log_message(self, fmt, *args):
            return
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"SME Business Copilot: http://{host}:{port} (synthetic, read-only, local-only)")
    server.serve_forever()

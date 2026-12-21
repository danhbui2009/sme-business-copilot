from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "projects" / "registry.json"
TYPES = {"DATA_DASHBOARD", "PYTHON_AUTOMATION", "SME_PROCESS_SOLUTION", "CRM_APPLICATION", "WEB_APPLICATION", "AWS_CLOUD_PORTFOLIO", "AI_EVALUATION_TOOL", "PORTFOLIO_PACKAGING", "SAAS_PRODUCT"}
# Project readiness also includes accepted product-specific lifecycle labels
# already present in the canonical video-project state; evidence statuses remain
# the separate verification vocabulary used by workflow/evidence contracts.
STATUSES = {"CURRENT_PASS", "HISTORICAL_PASS", "NOT_VERIFIED", "FAIL", "DEFERRED", "NOT_APPLICABLE", "READY_FOR_OWNER_RECORDING", "PENDING_OWNER_ACCEPTANCE"}

def now(): return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

def load_json(path: Path, default):
    try: return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError: return default

def atomic_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, indent=2, ensure_ascii=False); f.write("\n")
        os.replace(name, path)
    except OSError as exc:
        raise OSError(f"could not atomically write {path.name}: {exc}") from exc
    finally:
        if os.path.exists(name): os.unlink(name)

def safe_project_dir(project_id: str) -> Path:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}", project_id): raise ValueError("project_id must be a lowercase slug (2-63 chars)")
    path = (ROOT / "projects" / project_id).resolve()
    if not path.is_relative_to((ROOT / "projects").resolve()): raise ValueError("project path escapes Studio")
    return path

def register(record):
    required = ["project_id", "project_name", "project_type", "business_problem", "repository_path"]
    missing = [k for k in required if not str(record.get(k, "")).strip()]
    if missing: raise ValueError("missing required fields: " + ", ".join(missing))
    safe_project_dir(record["project_id"])
    if record["project_type"] not in TYPES: raise ValueError("unsupported project_type: " + record["project_type"])
    for field in ["technical_status", "production_status", "portfolio_status", "commercial_status"]:
        if field in record and record[field] not in STATUSES: raise ValueError(f"invalid {field}: {record[field]}")
    stages={f"L{i:02d}_{name}" for i,name in enumerate(["MARKET_INTELLIGENCE","OPPORTUNITY_SELECTION","PRODUCT_DEFINITION","SOLUTION_ARCHITECTURE","IMPLEMENTATION","QUALITY_ASSURANCE","PRODUCTION_READINESS","PORTFOLIO_PACKAGING","COMMERCIALIZATION","CLIENT_DELIVERY"],1)}
    if record.get("lifecycle_stage", "L08_PORTFOLIO_PACKAGING") not in stages: raise ValueError("invalid lifecycle_stage")
    if not Path(record["repository_path"]).exists(): raise ValueError("repository_path does not exist")
    records = list_projects()
    if any(p["project_id"] == record["project_id"] for p in records): raise ValueError("duplicate project_id: " + record["project_id"])
    entry = {"project_id": record["project_id"], "project_name": record["project_name"], "project_type": record["project_type"], "business_problem": record["business_problem"], "target_customer": record.get("target_customer", ""), "repository_path": str(Path(record["repository_path"]).resolve()), "execution_mode": record.get("execution_mode", ""), "lifecycle_stage": record.get("lifecycle_stage", "L08_PORTFOLIO_PACKAGING"), "technical_status": record.get("technical_status", "NOT_VERIFIED"), "production_status": record.get("production_status", "NOT_VERIFIED"), "portfolio_status": record.get("portfolio_status", "NOT_VERIFIED"), "commercial_status": record.get("commercial_status", "NOT_VERIFIED"), "authorization_status": record.get("authorization_status", "EXTERNAL_DISABLED"), "evidence_references": record.get("evidence_references", []), "known_issues": record.get("known_issues", []), "created_at": now(), "updated_at": now()}
    records.append(entry); atomic_json(REGISTRY, {"schema_version": 1, "projects": records})
    return entry

def list_projects():
    data=load_json(REGISTRY, {"schema_version": 1, "projects": []})
    if not isinstance(data,dict) or data.get("schema_version") != 1 or not isinstance(data.get("projects"),list):
        raise ValueError("registry must be a schema_version 1 object with a projects array")
    seen=set()
    required={"project_id","project_name","project_type","business_problem","repository_path","technical_status","production_status","portfolio_status","commercial_status","authorization_status"}
    for record in data["projects"]:
        if not isinstance(record,dict) or not required.issubset(record): raise ValueError("registry contains an invalid project record")
        safe_project_dir(record["project_id"])
        if record["project_id"] in seen: raise ValueError("registry contains duplicate project_id: "+record["project_id"])
        seen.add(record["project_id"])
        if record["project_type"] not in TYPES: raise ValueError("registry contains unsupported project_type")
        for field in ["technical_status","production_status","portfolio_status","commercial_status"]:
            if record[field] not in STATUSES: raise ValueError("registry contains invalid "+field)
    return data["projects"]

def get_project(project_id):
    for p in list_projects():
        if p["project_id"] == project_id: return p
    raise ValueError("project not found: " + project_id)

def update_project(project_id, updates):
    records=list_projects()
    for index, record in enumerate(records):
        if record["project_id"] != project_id: continue
        before={k:v for k,v in record.items() if k != "updated_at"}
        for key,value in updates.items():
            if key == "project_id" or key == "created_at": raise ValueError(f"cannot update immutable field: {key}")
            if key.endswith("_status") and key != "authorization_status" and value not in STATUSES: raise ValueError(f"invalid {key}: {value}")
            record[key]=value
        after={k:v for k,v in record.items() if k != "updated_at"}
        if before == after: return record, False
        record["updated_at"]=now()
        records[index]=record
        atomic_json(REGISTRY,{"schema_version":1,"projects":records})
        return record, True
    raise ValueError("project not found: "+project_id)

def route(project_type: str, risk="normal"):
    if project_type not in TYPES: raise ValueError("unsupported project_type: " + project_type)
    if project_type in {"AWS_CLOUD_PORTFOLIO", "SAAS_PRODUCT"} or risk.lower() in {"high", "sensitive", "public"}: mode = "COMPLEX"
    elif project_type in {"SME_PROCESS_SOLUTION", "CRM_APPLICATION", "WEB_APPLICATION", "AI_EVALUATION_TOOL"}: mode = "STANDARD"
    else: mode = "FAST_TRACK"
    frameworks = {"FAST_TRACK": ["Studio", "Superpowers (selected verification guidance; fallback only)"], "STANDARD": ["Studio", "BMad (selected planning guidance; fallback only)", "Agency Agents (curated role catalog)", "Superpowers (selected verification guidance; fallback only)"], "COMPLEX": ["Studio", "BMad (architecture planning; fallback only)", "Agency Agents (curated roles)", "Superpowers (verification guidance; fallback only)"]}[mode]
    roles = {"FAST_TRACK": ["engineering_orchestrator", "qa_engineer"], "STANDARD": ["product_manager", "business_analyst", "software_architect", "backend_developer", "qa_engineer", "portfolio_producer", "service_packaging_specialist"], "COMPLEX": ["product_manager", "product_architect", "software_architect", "cloud_architect", "security_reviewer", "production_readiness_reviewer", "cloud_cost_analyst", "qa_engineer"]}[mode]
    gates = ["scope_and_acceptance", "core_workflow", "privacy_and_secrets", "evidence_integrity"]
    if mode in {"STANDARD", "COMPLEX"}: gates += ["installation_reproducibility", "production_readiness"]
    if mode == "COMPLEX": gates += ["security_review", "cost_review", "rollback_and_recovery"]
    return {"project_type": project_type, "execution_mode": mode, "frameworks": frameworks, "agent_roles": roles, "required_stages": ["product_definition", "architecture", "implementation", "quality_assurance", "production_readiness", "portfolio_packaging", "commercialization"], "quality_gates": gates, "expected_deliverables": ["product-brief.md", "master-execution-prompt.md", "quality-evidence.json", "production-readiness.md", "portfolio-case-study.md", "commercial-readiness.md"], "excluded_optional_processes": ["paid API orchestration", "automatic marketplace scraping", "external publication", "unneeded multi-agent dispatch"], "authorization_constraints": {"external_enabled": False, "deployment_authorized": False, "marketplace_actions_authorized": False, "global_codex_changes_authorized": False}}

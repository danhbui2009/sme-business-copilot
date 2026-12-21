"""Versioned shared state, handoff export, and bounded local execution."""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from .core import ROOT, REGISTRY, atomic_json, load_json, now

WORKFLOW_VERSION = 1
LIFECYCLE = {"PENDING", "READY", "RUNNING", "TESTING", "REPAIRING", "ACCEPTED", "BLOCKED", "DEFERRED", "INTERRUPTED"}
EVIDENCE = {"CURRENT_PASS", "HISTORICAL_PASS", "NOT_VERIFIED", "PARTIAL", "BLOCKED", "DEFERRED", "FAIL", "NOT_APPLICABLE"}
DEFAULT_LIMITS = {"max_repair_attempts": 3, "max_runtime_seconds": 1800, "max_work_items": 1, "external_enabled": False, "paid_api_budget_usd": 0}
TRANSITIONS = {"PENDING":{"READY","RUNNING","BLOCKED","DEFERRED"},"READY":{"RUNNING","BLOCKED","DEFERRED"},"RUNNING":{"TESTING","REPAIRING","BLOCKED","INTERRUPTED"},"TESTING":{"ACCEPTED","REPAIRING","BLOCKED","INTERRUPTED"},"REPAIRING":{"TESTING","BLOCKED","INTERRUPTED"},"INTERRUPTED":{"PENDING","RUNNING","BLOCKED"},"BLOCKED":{"PENDING","DEFERRED"},"DEFERRED":{"PENDING"},"ACCEPTED":set()}


def _validate(state):
    if not isinstance(state, dict) or state.get("schema_version") != WORKFLOW_VERSION:
        raise ValueError("workflow state must be schema_version 1")
    for key in ("project_id", "canonical_repository", "revision", "milestone", "authorization", "work_items", "evidence", "run_limits"):
        if key not in state: raise ValueError(f"workflow state missing {key}")
    if not isinstance(state["revision"], int) or state["revision"] < 1: raise ValueError("workflow revision must be a positive integer")
    if not isinstance(state["authorization"], dict) or state["authorization"].get("external_enabled") is not False:
        raise ValueError("external_enabled must remain false in workflow state")
    for flag in ("oauth_consent","google_workspace_write","crm_owner_demo_write","deployment","sharing_change","marketplace_actions","git_push"):
        if state["authorization"].get(flag) is not False: raise ValueError(f"{flag} must remain disabled in workflow state")
    if state["run_limits"].get("external_enabled") is not False or state["run_limits"].get("paid_api_budget_usd") != 0:
        raise ValueError("workflow limits cannot enable external actions or paid APIs")
    limits=state["run_limits"]
    if not isinstance(limits.get("max_repair_attempts"),int) or not 1 <= limits["max_repair_attempts"] <= 3: raise ValueError("repair attempts must be between 1 and 3")
    if not isinstance(limits.get("max_runtime_seconds"),int) or not 1 <= limits["max_runtime_seconds"] <= 1800: raise ValueError("runtime must be between 1 and 1800 seconds")
    if limits.get("max_work_items") != 1: raise ValueError("workflow may execute at most one work item per run")
    ids = set()
    for item in state["work_items"]:
        if not isinstance(item, dict) or not item.get("id") or item["id"] in ids: raise ValueError("work item IDs must be unique")
        ids.add(item["id"])
        if item.get("status") not in LIFECYCLE: raise ValueError(f"invalid work item status: {item.get('status')}")
        if item.get("evidence_status") not in EVIDENCE: raise ValueError("invalid work item evidence status")
        if not isinstance(item.get("dependencies", []), list): raise ValueError("work item dependencies must be an array")
    if any(dep not in ids for item in state["work_items"] for dep in item.get("dependencies", [])):
        raise ValueError("work item dependency does not exist")
    return state


def _registry():
    data = load_json(REGISTRY, {"schema_version": 1, "projects": []})
    if data.get("schema_version") != 1 or not isinstance(data.get("projects"), list): raise ValueError("invalid project registry")
    return data


def get_state(project_id):
    record = next((p for p in _registry()["projects"] if p.get("project_id") == project_id), None)
    if record is None: raise ValueError("project not found: " + project_id)
    state = record.get("workflow_state")
    if state is None: raise ValueError("workflow state has not been initialized for " + project_id)
    if state.get("canonical_repository") != record.get("repository_path"): raise ValueError("workflow repository does not match canonical registry path")
    return _validate(state)


def _file_lock(path):
    """Small cross-process exclusive lock; lock file is retained for stable identity."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(str(path) + ".lock", "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0); msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        return fh
    except Exception:
        fh.close(); raise


def _unlock(fh):
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0); msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally: fh.close()


def update_state(project_id, mutate, expected_revision=None):
    lock = _file_lock(REGISTRY)
    try:
        data = _registry(); record = next((p for p in data["projects"] if p.get("project_id") == project_id), None)
        if record is None: raise ValueError("project not found: " + project_id)
        state = _validate(record.get("workflow_state"))
        if expected_revision is not None and state["revision"] != expected_revision: raise ValueError("stale workflow revision")
        before = json.dumps(state, sort_keys=True, ensure_ascii=False)
        updated = mutate(json.loads(json.dumps(state)))
        if not isinstance(updated, dict): raise ValueError("state mutation must return an object")
        if updated.get("authorization") != state["authorization"] or updated.get("owner_decisions") != state["owner_decisions"] or updated.get("run_limits") != state["run_limits"]:
            raise PermissionError("agent workflow updates cannot change Owner decisions, authorization, or governed run limits")
        updated = _validate(updated)
        if updated["project_id"] != project_id or updated["canonical_repository"] != record["repository_path"]: raise ValueError("project identity and canonical repository are immutable")
        old_items={x["id"]:x for x in state["work_items"]}
        for item in updated["work_items"]:
            old=old_items.get(item["id"])
            if old and item["status"] != old["status"] and item["status"] not in TRANSITIONS[old["status"]]:
                raise ValueError(f"invalid work item transition: {old['status']} -> {item['status']}")
        after = json.dumps(updated, sort_keys=True, ensure_ascii=False)
        if before == after: return state, False
        updated["revision"] = state["revision"] + 1; updated["updated_at"] = now(); _validate(updated)
        record["workflow_state"] = updated
        backup = REGISTRY.with_suffix(".json.bak")
        atomic_json(backup, data)
        atomic_json(REGISTRY, data)
        return updated, True
    finally: _unlock(lock)


def record_visual_owner_acceptance(project_id, acceptance):
    """Record the explicit Owner acceptance of one hash-bound local visual candidate."""
    if not isinstance(acceptance, dict) or acceptance.get("decision") != "V3 Clean Whiteboard Illustration: ACCEPTED":
        raise ValueError("a precise V3 visual Owner decision is required")
    digest = acceptance.get("manifest_sha256", "")
    if not re.fullmatch(r"[0-9a-f]{64}", digest): raise ValueError("visual acceptance requires a valid manifest SHA-256")
    if acceptance.get("external_enabled") is not False or acceptance.get("publication_authorized") is not False:
        raise PermissionError("visual acceptance cannot authorize external execution or publication")
    lock = _file_lock(REGISTRY)
    try:
        data = _registry(); record = next((p for p in data["projects"] if p.get("project_id") == project_id), None)
        if record is None: raise ValueError("project not found: " + project_id)
        state = _validate(record.get("workflow_state")); updated = json.loads(json.dumps(state))
        decision = {"decision": acceptance["decision"], "status": "ACCEPTED", "date": acceptance.get("owner_decision_date"),
                    "candidate_version": acceptance.get("candidate_version"), "manifest_sha256": digest,
                    "acceptance_record": acceptance.get("record_path"),
                    "scope": "This CRM V3 candidate only; future project outputs require project-specific Owner visual acceptance.",
                    "source": "Explicit Product Owner authorization in PAIPS-VISUAL-03"}
        old = [x for x in updated.get("owner_decisions", []) if x.get("decision") == decision["decision"] and x.get("candidate_version") == decision["candidate_version"]]
        if old and old[-1].get("manifest_sha256") != digest: raise ValueError("candidate hash differs from previously recorded Owner acceptance")
        if not old: updated.setdefault("owner_decisions", []).append(decision)
        updated["milestone"] = "PAIPS-VISUAL-03"
        updated["visual_production"] = {"capability": "visual-production", "accepted_candidate": decision["candidate_version"],
            "owner_acceptance": "RECORDED", "default_commercial_preset": "clean-whiteboard-illustration-v3",
            "acceptance_record": acceptance.get("record_path"), "manifest_sha256": digest,
            "future_project_visual_acceptance": "REQUIRED_PER_PROJECT", "portfolio_publication": "NOT_AUTHORIZED",
            "workflow_stages": [
                {"stage": "project_context_and_evidence", "status": "CURRENT_PASS"},
                {"stage": "visual_contract", "status": "CURRENT_PASS", "path": "projects/sme-salesflow-crm/visuals/clean-whiteboard-illustration-v3/contract.json"},
                {"stage": "style_selection", "status": "CURRENT_PASS", "preset": "clean-whiteboard-illustration-v3"},
                {"stage": "build", "status": "CURRENT_PASS", "manifest_sha256": digest},
                {"stage": "qa", "status": "CURRENT_PASS"},
                {"stage": "package", "status": "CURRENT_PASS"},
                {"stage": "owner_acceptance", "status": "CURRENT_PASS", "record": acceptance.get("record_path")},
                {"stage": "portfolio_handoff", "status": "CURRENT_PASS", "path": "projects/sme-salesflow-crm/visuals/clean-whiteboard-illustration-v3/portfolio-handoff.json"}
            ]}
        ev = {"kind": "visual", "label": "CRM V3 Owner visual acceptance", "status": "CURRENT_PASS",
              "scope": "Owner accepted the exact local V3 candidate manifest and asset hashes; future project visuals require separate review.",
              "path": acceptance.get("record_path"), "manifest_sha256": digest}
        updated.setdefault("evidence", [])
        if not any(e.get("label") == ev["label"] and e.get("manifest_sha256") == digest for e in updated["evidence"]): updated["evidence"].append(ev)
        updated["revision"] += 1; updated["updated_at"] = now(); _validate(updated)
        record["workflow_state"] = updated
        atomic_json(REGISTRY.with_suffix(".json.bak"), data); atomic_json(REGISTRY, data)
        return updated
    finally: _unlock(lock)


def reconcile_source_revision(project_id, revision, changed_paths):
    """Advance source checkpoint and only historicalize evidence linked to changed files."""
    changed={str(Path(p)).replace("\\","/").lower() for p in changed_paths}
    def mutate(state):
        state["source_revision"]=revision
        for evidence in state["evidence"]:
            linked={str(Path(p)).replace("\\","/").lower() for p in evidence.get("source_paths",[])}
            if linked & changed and evidence.get("status")=="CURRENT_PASS":
                evidence["status"]="HISTORICAL_PASS";evidence["review_required"]=True
        return state
    return update_state(project_id,mutate)


def recover_registry():
    backup = REGISTRY.with_suffix(".json.bak")
    if not backup.exists(): return False
    lock = _file_lock(REGISTRY)
    try:
        candidate = load_json(backup, None)
        if not isinstance(candidate, dict) or candidate.get("schema_version") != 1 or not isinstance(candidate.get("projects"), list):
            raise ValueError("registry backup is invalid")
        for p in candidate["projects"]:
            if "workflow_state" in p: _validate(p["workflow_state"])
        atomic_json(REGISTRY, candidate)
    finally: _unlock(lock)
    return True


def initialize_crm_state():
    data = _registry(); record = next((p for p in data["projects"] if p.get("project_id") == "sme-salesflow-crm"), None)
    if record is None: raise ValueError("canonical SME SalesFlow CRM registry record is missing")
    if record.get("workflow_state"):
        _validate(record["workflow_state"]); return record["workflow_state"], False
    repo = record["repository_path"]
    state = {
        "schema_version": WORKFLOW_VERSION, "project_id": "sme-salesflow-crm", "project_name": record["project_name"],
        "canonical_repository": repo, "milestone": "PAIPS-WORKFLOW-01", "business_objective": record["business_problem"],
        "product_status": {"published_portfolio": "NOT_VERIFIED", "catalog_a": "APPROVED_UNCHANGED", "catalog_b_c": "BLOCKED", "production": "BLOCKED"},
        "source_revision": "HEAD 545221d1044fd24cff92ef842f7c38f0ca5e58d2; working tree DIRTY (read-only observation)", "deployed_source_versions": [],
        "deployment_status": "NOT_VERIFIED",
        "local_candidate": {"version":"PAIPS-003-R6-DELIVERY-FIX-CANDIDATE","path":"release/sme-salesflow-crm/solo-candidate-r6-delivery-fix.zip","sha256":"8dea5b3b455649a2239bcccb8d99b4ce77dddc89b2e75e107498470a979aa0b0","deployment_status":"NOT_DEPLOYED_BY_THIS_WORKFLOW"},
        "backlog": [{"id":"workflow-docs-01","title":"Document local shared state and handoff workflow","priority":"P2","dependencies":[],"status":"PENDING","evidence_status":"NOT_VERIFIED","authorization_class":"LOCAL_ONLY","acceptance":["Quick start matches implemented CLI","No CRM source changes"]}],
        "work_items": [{"id":"workflow-docs-01","title":"Document local shared state and handoff workflow","priority":"P2","priority_rank":1,"dependencies":[],"status":"PENDING","evidence_status":"NOT_VERIFIED","authorization_class":"LOCAL_ONLY","acceptance":["Quick start matches implemented CLI","No CRM source changes"]}], "release_status":"BLOCKED", "owner_decisions":[
            {"decision":"External execution disabled; Gate A2 not authorized","status":"CURRENT_PASS","source":"Studio policy and latest CRM R6 evidence"},
            {"decision":"Catalog A unchanged; Catalog B/C blocked","status":"CURRENT_PASS","source":"latest CRM R6 delivery-fix acceptance"},
            {"decision":"Review P1 blockers and separately authorize any future exact Gate A2 scope only after prerequisites pass","status":"REQUIRED","source":"latest CRM R6 fresh prep and delivery-fix evidence"}
        ],
        "authorization":{"external_enabled":False,"oauth_consent":False,"google_workspace_write":False,"crm_owner_demo_write":False,"deployment":False,"sharing_change":False,"marketplace_actions":False,"git_push":False,"paid_api_budget_usd":0},
        "external_dependencies":["Owner-authorized isolated UAT targets","Future exact Gate A2 authorization"],
        "blockers":[{"id":"SOURCE-UI-01","severity":"P1","status":"PREPARED_FOR_LIVE_VERIFICATION","evidence":"latest R6 delivery-fix acceptance"},{"id":"APP-AUTH-01","severity":"P1","status":"LIVE_ACCEPTANCE_BLOCKED","evidence":"latest R6 delivery-fix acceptance"},{"id":"RST-01","severity":"P1","status":"PREPARED_FOR_LIVE_VERIFICATION","evidence":"latest R6 delivery-fix acceptance"}],
        "next_authorized_action":"Resolve local delivery fixes and obtain separate Owner decision before any live UAT; no external execution is authorized.",
        "last_successful_checkpoint":None,
        "evidence":[
            {"label":"PAIPS-003 R6 fresh prep","status":"CURRENT_PASS","scope":"Local preparation only; live gates and delivery remain blocked","path":"reports/PAIPS-003-R6-FRESH-PREP-EXECUTION-REPORT.md"},
            {"label":"PAIPS-003 R6 delivery fix","status":"PARTIAL","scope":"Local candidate acceptance; APP-AUTH-01 remains live blocked; other live results unverified","path":"CRM read-only evidence: reports/paips-003-r6-delivery-fix-acceptance.json"},
            {"label":"R6 Studio sync record","status":"CURRENT_PASS","scope":"Catalog A unchanged; Catalog B/C blocked; release not ready; Gate A2 not authorized","path":"CRM read-only evidence: reports/paips-003-r6-delivery-fix-studio-sync-pending.json"},
            {"label":"Studio 32-test regression","status":"HISTORICAL_PASS","scope":"Reused by R6 report, not current run","path":"reports/PAIPS-OPS-001-EXECUTION-REPORT.md"}
        ],
        "run_limits":dict(DEFAULT_LIMITS), "revision":1,"created_at":now(),"updated_at":now()
    }
    _validate(state)
    with _file_lock(REGISTRY):
        data=_registry(); record=next(p for p in data["projects"] if p.get("project_id")=="sme-salesflow-crm")
        if record.get("workflow_state"): return record["workflow_state"],False
        record["workflow_state"]=state; atomic_json(REGISTRY.with_suffix(".json.bak"),data); atomic_json(REGISTRY,data)
    return state,True


def initialize_workflow_state(project_id, state):
    """Attach a validated versioned state to an already registered project."""
    _validate(state)
    if state["project_id"] != project_id: raise ValueError("workflow state project identity mismatch")
    lock=_file_lock(REGISTRY)
    try:
        data=_registry(); record=next((p for p in data["projects"] if p.get("project_id")==project_id),None)
        if record is None: raise ValueError("project not found: "+project_id)
        if state["canonical_repository"] != record.get("repository_path"): raise ValueError("workflow repository does not match canonical registry path")
        if record.get("workflow_state"):
            _validate(record["workflow_state"]);return record["workflow_state"],False
        record["workflow_state"]=state
        atomic_json(REGISTRY.with_suffix(".json.bak"),data);atomic_json(REGISTRY,data)
        return state,True
    finally: _unlock(lock)


class CodexExecutor:
    """Invoke the installed Codex CLI without bypassing auth, approvals, or sandbox."""
    def __init__(self, workspace: Path, timeout_seconds=1800):
        self.workspace=Path(workspace).resolve();self.timeout_seconds=int(timeout_seconds)
        if not self.workspace.is_relative_to(ROOT.resolve()): raise PermissionError("Codex workspace must remain inside the Studio synthetic workspace")
        if os.environ.get("CODEX_THREAD_ID"): raise PermissionError("refusing nested Codex execution from an active Codex session")
        appdata=Path(os.environ.get("APPDATA",Path.home()/"AppData"/"Roaming"))
        candidates=[appdata/"npm"/"codex.ps1",Path.home()/"AppData"/"Roaming"/"npm"/"codex.ps1"]
        self.script=next((p for p in candidates if p.is_file()),None)
        self.powershell=shutil.which("powershell.exe") or shutil.which("pwsh.exe")
        if not self.powershell or not self.script: raise FileNotFoundError("installed PowerShell Codex CLI shim is unavailable")

    def _shell(self, arguments, timeout=20):
        command=[self.powershell,"-NoProfile","-NonInteractive","-File",str(self.script),*arguments]
        return subprocess.run(command,cwd=str(self.workspace),capture_output=True,text=True,encoding="utf-8",errors="replace",timeout=timeout)

    def preflight(self):
        version_result=self._shell(["--version"])
        if version_result.returncode: raise RuntimeError("Codex version preflight failed")
        version_match=re.search(r"codex-cli\s+(\S+)",(version_result.stdout+version_result.stderr),re.I)
        if not version_match: raise RuntimeError("Codex version output could not be validated")
        login=self._shell(["login","status"])
        login_text=(login.stdout+login.stderr).lower()
        authenticated=login.returncode==0 and "not logged in" not in login_text and any(token in login_text for token in ("logged in","authenticated"))
        if not authenticated: raise PermissionError("Codex CLI login status is not authenticated; no credentials were inspected or changed")
        root_help=self._shell(["--help"]);help_result=self._shell(["--cd",str(self.workspace),"--sandbox","workspace-write","--ask-for-approval","never","exec","--help"])
        help_text=help_result.stdout+help_result.stderr;root_text=root_help.stdout+root_help.stderr
        required=("--json","--ephemeral","--skip-git-repo-check","--sandbox","--cd")
        if root_help.returncode or "--ask-for-approval" not in root_text or help_result.returncode or any(flag not in help_text for flag in required): raise RuntimeError("installed Codex CLI help does not support the required safe standalone mode")
        return {"version":version_match.group(1),"authenticated":True,"mode":"codex exec --json --ephemeral","sandbox":"workspace-write rooted at isolated fixture","approval":"never; out-of-sandbox operations fail without elevation","additional_paid_api_budget_usd":0}

    def build_command(self):
        return [self.powershell,"-NoProfile","-NonInteractive","-File",str(self.script),"--cd",str(self.workspace),"--sandbox","workspace-write","--ask-for-approval","never","exec","--json","--ephemeral","--skip-git-repo-check","-"]

    @staticmethod
    def _terminate_tree(proc):
        try: proc.send_signal(signal.CTRL_BREAK_EVENT if os.name=="nt" else signal.SIGTERM)
        except (OSError,ValueError):
            try: proc.terminate()
            except OSError: pass
        try: return proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            if os.name=="nt":
                try: subprocess.run(["taskkill","/PID",str(proc.pid),"/T","/F"],capture_output=True,text=True,timeout=5)
                except (OSError,subprocess.SubprocessError): pass
            try: proc.kill()
            except OSError: pass
            return proc.communicate()

    def execute(self, prompt, invocation_id):
        command=self.build_command()
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name=="nt" else 0
        started=time.monotonic()
        proc=subprocess.Popen(command,cwd=str(self.workspace),stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,encoding="utf-8",errors="replace",creationflags=creationflags,start_new_session=(os.name!="nt"))
        timed_out=False;interrupted=False
        try:
            stdout,stderr=proc.communicate(prompt,timeout=self.timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out=True;stdout,stderr=self._terminate_tree(proc)
        except KeyboardInterrupt:
            interrupted=True;stdout,stderr=self._terminate_tree(proc)
        events=[];malformed=0
        for line in stdout.splitlines():
            if not line.strip(): continue
            try:
                event=json.loads(line)
                events.append({"type":event.get("type","UNKNOWN"),"item_type":(event.get("item") or {}).get("type") if isinstance(event.get("item"),dict) else None})
            except json.JSONDecodeError: malformed+=1
        return {"invocation_id":invocation_id,"command_summary":"powershell.exe codex.ps1 --cd <fixture> --sandbox workspace-write --ask-for-approval never exec --json --ephemeral --skip-git-repo-check -","exit_code":proc.returncode,"timed_out":timed_out,"interrupted":interrupted,"duration_seconds":round(time.monotonic()-started,3),"structured_event_count":len(events),"event_types":list(dict.fromkeys(e["type"] for e in events)),"events":events[-40:],"malformed_output_lines":malformed,"stderr_summary":_safe_text(stderr.strip()[-1000:]) if stderr.strip() else ""}


def _safe_text(text):
    text = re.sub(r"(?i)(api[_-]?key|password|token|secret|cookie)\s*[:=]\s*[^\s,;\"}]+", r"\1=[REDACTED]", str(text))
    text = re.sub(r"[A-Za-z]:\\Users\\[^\\\s]+", "[LOCAL_PATH]", text)
    return text


def _validate_handoff(payload):
    required={"schema_version","project_id","milestone","source_revision","completed_work","test_results","evidence","blockers","required_owner_decisions","next_action","authorization","release_status"}
    if not isinstance(payload,dict) or not required.issubset(payload) or payload.get("schema_version")!=1: raise ValueError("generated handoff failed schema validation")
    if payload["authorization"].get("external_enabled") is not False: raise ValueError("generated handoff cannot enable external actions")
    if any(e.get("status") not in EVIDENCE for e in payload["evidence"]): raise ValueError("generated handoff contains an invalid evidence status")
    if re.search(r"(?i)(api[_-]?key|password|token|secret|cookie)\s*[:=]\s*(?!\[REDACTED\])[^\s,;]+",json.dumps(payload)):
        raise ValueError("generated handoff contains a secret-like value")
    return payload


def generate_handoff(project_id):
    state=get_state(project_id); out=ROOT/"projects"/project_id/"handoffs"; out.mkdir(parents=True,exist_ok=True)
    payload={"schema_version":1,"project_id":project_id,"milestone":state["milestone"],"source_revision":state["source_revision"],"deployed_source_versions":state["deployed_source_versions"],"deployment_status":state.get("deployment_status","NOT_VERIFIED"),"local_candidate":state.get("local_candidate"),"product_status":state["product_status"],"visual_production":state.get("visual_production"),"completed_work":[w for w in state["work_items"] if w["status"]=="ACCEPTED"],"test_results":[e for e in state["evidence"] if e.get("kind")=="test"],"evidence":state["evidence"],"blockers":state["blockers"],"external_dependencies":state["external_dependencies"],"required_owner_decisions":[d for d in state["owner_decisions"] if d.get("status") in {"REQUIRED","PENDING"}],"next_action":state["next_authorized_action"],"authorization":state["authorization"],"release_status":state["release_status"]}
    raw=json.dumps(payload,ensure_ascii=False,indent=2); raw=_safe_text(raw); payload=_validate_handoff(json.loads(raw))
    current=out/"latest.json"; atomic_json(current,payload)
    unverified=[e for e in state["evidence"] if e.get("status") in {"NOT_VERIFIED","PARTIAL","BLOCKED"}]
    product=state.get("product_status",{})
    if "fixture" in product:
        product_lines=[f"- Synthetic fixture: **{product['fixture']}**; no publication status applies."]
        deployed_lines=["- Not applicable to this synthetic local fixture; no deployment target exists."]
    elif any(key in product for key in ("published_portfolio", "catalog_a", "catalog_b_c")):
        product_lines=[f"- Published portfolio: **{product.get('published_portfolio','NOT_VERIFIED')}**; prior records conflict, so publication is not claimed.",f"- Catalog A: **{product.get('catalog_a','NOT_VERIFIED')}**. Catalog B/C: **{product.get('catalog_b_c','NOT_VERIFIED')}**."]
        deployed_lines=[f"- {v}" for v in state["deployed_source_versions"]] or ["- No deployed source versions recorded."]
    else:
        product_lines=[f"- Readiness: **{product.get('readiness','NOT_VERIFIED')}**; execution mode **{product.get('execution_mode','NOT_VERIFIED')}**; external publication **{product.get('external_publication','NOT_VERIFIED')}**.",f"- Narration: **{product.get('narration','NOT_VERIFIED')}**."]
        deployed_lines=[f"- {v}" for v in state["deployed_source_versions"]] or ["- No deployed source versions recorded; this remains a local candidate."]
    candidate=payload.get("local_candidate")
    product_lines.append(f"- Local candidate: `{candidate['version']}`; SHA-256 `{candidate['sha256']}`; deployment **{payload['deployment_status']}**." if isinstance(candidate,dict) else ("- No deployable application candidate is part of this local project." if "readiness" in product else "- No deployable candidate is part of this fixture."))
    md=[f"# Handoff — {state['project_name']}","",f"- Project / milestone: `{project_id}` / `{state['milestone']}`",f"- Source revision: `{state['source_revision']}`",f"- Release status: **{state['release_status']}**","- Authorization: external execution disabled; OAuth consent, deployment, CRM Owner demo writes, sharing changes, paid APIs and Git push are not authorized.","", "## Actual deployed versions", *deployed_lines,"", "## Product and candidate status",*product_lines,"", "## Completed work", *([f"- {w['title']} — ACCEPTED" for w in payload["completed_work"]] or ["- No work item has been accepted by the local workflow yet."]),"", "## Current test results", *([f"- {e.get('label','test')}: **{e['status']}** — {e.get('scope','')} ({e.get('path','')})" for e in payload["test_results"]] or ["- No current test run is recorded in canonical project state."]),"", "## Historical evidence", *([f"- {e.get('label','evidence')}: **HISTORICAL_PASS** — {e.get('scope','')} ({e.get('path','')})" for e in state["evidence"] if e.get("status")=="HISTORICAL_PASS"] or ["- None recorded."]),"", "## Unverified or partial results", *([f"- {e.get('label','evidence')}: **{e['status']}** — {e.get('scope','')} ({e.get('path','')})" for e in unverified] or ["- None recorded."]),"", "## Open P0/P1 blockers", *([f"- {b['id']} ({b['severity']}): {b['status']} — {b.get('evidence','')}" for b in state["blockers"] if b.get("severity") in {"P0","P1"}] or ["- None recorded."]),"", "## External dependencies", *[f"- {x}" for x in state["external_dependencies"]],"", "## Required Owner decisions", *([f"- {d.get('decision')}" for d in payload["required_owner_decisions"]] or ["- No new Owner decision is required for the next local action." ]),"", "## Recommended next action", _safe_text(state["next_authorized_action"]),"", "## Detailed evidence references", *[f"- `{_safe_text(e.get('path',''))}`" for e in state["evidence"] if e.get("path")],""]
    if payload.get("visual_production"):
        visual = payload["visual_production"]
        md[md.index("## Completed work")-1:md.index("## Completed work")] = ["## Visual production", f"- {visual['capability']}: Owner acceptance **{visual['owner_acceptance']}** for `{visual['accepted_candidate']}`; V3 is the commercial default. Future project outputs require their own Owner review; publication remains unauthorized.", ""]
    mdpath=out/"latest.md"; mdpath.write_text("\n".join(md),encoding="utf-8")
    return mdpath,current


def clipboard_copy(path):
    content=Path(path).read_text(encoding="utf-8")
    if os.name=="nt":
        try:
            p=subprocess.run(["clip"],input=content,text=True,capture_output=True,timeout=5)
            if p.returncode==0:return True
        except (OSError,subprocess.TimeoutExpired): pass
    return False


def select_next(state):
    items={w["id"]:w for w in state["work_items"]}
    candidates=[w for w in state["work_items"] if w["status"] in {"PENDING","READY"} and w.get("authorization_class")=="LOCAL_ONLY" and all(items[d]["status"]=="ACCEPTED" for d in w.get("dependencies",[]))]
    candidates.sort(key=lambda w:(int(w.get("priority_rank",99)),w["id"]))
    return candidates[0] if candidates else None


def run_work_item(project_id, executor="manual", max_attempts=None):
    state=get_state(project_id); item=select_next(state)
    if not item: return {"status":"NO_AUTHORIZED_WORK","executor":executor,"verified":False}
    if executor not in {"manual","mock","codex"}: raise ValueError("executor must be manual, mock, or codex")
    if executor=="codex" and os.environ.get("CODEX_THREAD_ID"):
        raise PermissionError("refusing nested Codex execution from an active Codex session")
    max_attempts=min(max_attempts or state["run_limits"]["max_repair_attempts"],state["run_limits"]["max_repair_attempts"])
    if executor=="manual":
        contract_dir=ROOT/"projects"/project_id/"contracts"; contract_dir.mkdir(parents=True,exist_ok=True); contract=contract_dir/(item["id"]+".md")
        contract.write_text("\n".join([f"# Local execution contract — {item['title']}","",f"- Project: `{project_id}`",f"- Work item: `{item['id']}`",f"- State revision: `{state['revision']}`",f"- Canonical repository: `{state['canonical_repository']}`","", "## Objective", item["title"],"", "## Acceptance criteria", *[f"- {x}" for x in item.get("acceptance",[])],"", "## Authorization", "Local-only work. External actions, Google writes, OAuth consent, deployment, sharing changes, paid APIs, marketplace actions and Git push are disabled. Preserve existing working-tree changes.","", "## Verification", "Run the specific acceptance checks, capture actual exit codes and update state only after review. If a blocker requires Owner authorization, stop and record it.",""]),encoding="utf-8")
        return {"status":"AWAITING_MANUAL_EXECUTION","executor":"manual_fallback","verified":False,"work_item":item["id"],"contract":str(contract)}
    if executor=="codex":
        fallback=run_work_item(project_id,"manual")
        fallback.update({"status":"CODEX_EXECUTOR_UNAVAILABLE_MANUAL_FALLBACK","reason":"Nonrecursive execution is not configured for this host integration; use the generated manual contract."})
        return fallback
    run_id="run-"+datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")+"-"+str(os.getpid()); runs=ROOT/"projects"/project_id/"runs"; runs.mkdir(parents=True,exist_ok=True); run_file=runs/(run_id+".json")
    run={"run_id":run_id,"project_id":project_id,"work_item_id":item["id"],"executor":"deterministic_mock","real_codex_execution":False,"status":"RUNNING","stage":"selected","attempts":0,"started_at":now(),"source_revision":state["source_revision"],"events":[]}
    atomic_json(run_file,run); started=time.monotonic(); testing_elapsed=0.0
    telemetry_file=runs/(run_id+"-telemetry.json")
    def save_telemetry(outcome):
        measured=max(0.0,time.monotonic()-started)
        telemetry={"schema_version":1,"run_id":run_id,"project_id":project_id,"work_item_id":item["id"],"scope_version":state.get("source_revision","NOT_VERIFIED"),"started_at":run.get("started_at"),"finished_at":run.get("finished_at"),"elapsed_execution_seconds":measured,"elapsed_semantics":"monotonic wall elapsed across orchestration and any waits; not CPU time, human effort, or waiting-only duration","test_process_elapsed_seconds":testing_elapsed,"remediation_cycles":max(0,int(run.get("attempts",0))-1),"attempts":run.get("attempts",0),"outcome":outcome,"blocker_category":"NOT_VERIFIED" if outcome in {"ACCEPTED","INTERRUPTED"} else "SYNTHETIC_ACCEPTANCE_FAILURE","executor":"deterministic_mock","toolchain":{"python":sys.version.split()[0],"studio_version":__import__("studio").__version__},"evidence_references":[str(run_file.relative_to(ROOT))],"human_effort":"NOT_MEASURED","external_enabled":False}
        atomic_json(telemetry_file,telemetry)
        run["telemetry_file"]=str(telemetry_file.relative_to(ROOT));atomic_json(run_file,run)
        return telemetry
    revision=state["revision"]
    def set_work_status(status):
        nonlocal revision
        def change(s):
            next(w for w in s["work_items"] if w["id"]==item["id"])["status"]=status
            for backlog_item in s.get("backlog",[]):
                if backlog_item.get("id")==item["id"]: backlog_item["status"]=status
            return s
        s,_=update_state(project_id,change,expected_revision=revision);revision=s["revision"]
    def event(stage,detail):
        run["stage"]=stage;run["events"].append({"at":now(),"stage":stage,"detail":detail});atomic_json(run_file,run)
    attempt=0; outcome="BLOCKED"
    fixture_dir=runs/(run_id+"-synthetic"); fixture_dir.mkdir(parents=True,exist_ok=True)
    output_file=fixture_dir/"implementation-output.txt";test_file=fixture_dir/"acceptance_test.py"
    test_file.write_text("from pathlib import Path\nimport sys\np=Path(sys.argv[1])\nassert p.exists(), 'implementation output missing'\nassert p.read_text(encoding='utf-8').strip() == 'fixed', 'expected fixed output'\nprint('ACCEPTANCE_PASS')\n",encoding="utf-8")
    try:
        event("contract","synthetic deterministic contract selected")
        set_work_status("RUNNING")
        while attempt<max_attempts and time.monotonic()-started<state["run_limits"]["max_runtime_seconds"]:
            attempt+=1;run["attempts"]=attempt
            output_file.write_text("fixed\n" if not item.get("mock_always_fail",False) and attempt>int(item.get("mock_failures_before_pass",1)) else "broken\n",encoding="utf-8")
            event("implementation",f"synthetic implementation attempt {attempt}; artifact={output_file.name}")
            set_work_status("TESTING")
            test_started=time.monotonic()
            try: check=subprocess.run([sys.executable,str(test_file),str(output_file)],capture_output=True,text=True,timeout=10)
            finally: testing_elapsed+=max(0.0,time.monotonic()-test_started)
            passed=check.returncode==0
            event("testing",f"acceptance exit_code={check.returncode}; output={check.stdout.strip() or check.stderr.strip()}")
            if passed: outcome="ACCEPTED";break
            if attempt<max_attempts:
                set_work_status("REPAIRING")
                event("repairing",f"targeted repair required by failing assertion: {check.stderr.strip().splitlines()[-1] if check.stderr.strip() else 'acceptance failed'}")
        run["status"]=outcome;run["finished_at"]=now();event("finished",outcome);save_telemetry(outcome)
        def mutate(s):
            w=next(x for x in s["work_items"] if x["id"]==item["id"]); w["status"]=outcome;w["evidence_status"]="CURRENT_PASS" if outcome=="ACCEPTED" else "FAIL"
            w["last_run_id"]=run_id
            for backlog_item in s.get("backlog",[]):
                if backlog_item.get("id")==item["id"]: backlog_item.update({"status":outcome,"evidence_status":w["evidence_status"],"last_run_id":run_id})
            s["evidence"].append({"kind":"test","label":"Synthetic repair loop","status":"CURRENT_PASS" if outcome=="ACCEPTED" else "FAIL","scope":f"{attempt} attempts; deterministic mock executor","path":str(run_file.relative_to(ROOT))})
            s["last_successful_checkpoint"]={"run_id":run_id,"stage":"finished","at":now()} if outcome=="ACCEPTED" else s.get("last_successful_checkpoint")
            s["next_authorized_action"]="Review local run evidence; real Codex execution remains unverified." if outcome=="ACCEPTED" else "Inspect failure evidence before another authorized run."
            return s
        update_state(project_id,mutate,expected_revision=revision)
        handoff=generate_handoff(project_id);return {"status":outcome,"executor":"deterministic_mock","attempts":attempt,"verified":outcome=="ACCEPTED","run_file":str(run_file),"handoff":str(handoff[0]),"real_codex_execution":False}
    except BaseException:
        try: set_work_status("INTERRUPTED")
        except (ValueError, PermissionError): pass
        run["status"]="INTERRUPTED";run["finished_at"]=now();event("interrupted","run stopped; last completed stage persisted");save_telemetry("INTERRUPTED")
        raise

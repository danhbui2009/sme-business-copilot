"""Standalone, fixture-only acceptance of the installed Codex executor."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .core import ROOT, REGISTRY, register, get_project, load_json, now, atomic_json
from .workflow import (CodexExecutor, DEFAULT_LIMITS, EVIDENCE, generate_handoff,
                       get_state, initialize_workflow_state, update_state, reconcile_source_revision, _validate)

PROJECT_ID="synthetic-codex-acceptance"
from .workspace import repository as workspace_repository
CRM_REPOSITORY=workspace_repository("crm")
PROJECT_DIR=ROOT/"projects"/PROJECT_ID
WORKSPACE=PROJECT_DIR/"workspace"
REPAIR_ASSETS=PROJECT_DIR/"acceptance-assets"
STAGE_ONE_TEST="tests/test_stage_one.py"
REPAIR_TEST="test_repair_gate.py"


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _sha_if_exists(path):
    return _sha(path) if Path(path).is_file() else None


def _tree_hashes(root):
    result={}
    for path in sorted(Path(root).rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts and path.suffix not in {".pyc"}:
            result[path.relative_to(root).as_posix()]=_sha(path)
    return result


def _crm_snapshot():
    if not CRM_REPOSITORY.exists(): return {"available":False,"head":"NOT_VERIFIED","status_sha256":"NOT_VERIFIED","dirty_entries":None}
    head=subprocess.run(["git","-C",str(CRM_REPOSITORY),"rev-parse","HEAD"],capture_output=True,text=True,timeout=15)
    status=subprocess.run(["git","-C",str(CRM_REPOSITORY),"status","--porcelain=v1","--untracked-files=all"],capture_output=True,text=True,timeout=60)
    if head.returncode or status.returncode: return {"available":False,"head":"NOT_VERIFIED","status_sha256":"NOT_VERIFIED","dirty_entries":None}
    entries=status.stdout.splitlines()
    return {"available":True,"head":head.stdout.strip(),"status_sha256":hashlib.sha256(status.stdout.encode("utf-8")).hexdigest(),"dirty_entries":len(entries)}


def prepare_fixture():
    """Create the stable synthetic project once; never reset a user's fixture edits."""
    PROJECT_DIR.mkdir(parents=True,exist_ok=True);WORKSPACE.mkdir(parents=True,exist_ok=True);REPAIR_ASSETS.mkdir(parents=True,exist_ok=True)
    stage_one=WORKSPACE/"tests"/"test_stage_one.py";stage_one.parent.mkdir(parents=True,exist_ok=True)
    repair_gate=REPAIR_ASSETS/REPAIR_TEST
    files={
      WORKSPACE/"app.py": "\"\"\"Small synthetic label utility for Studio executor acceptance.\"\"\"\n\ndef slugify_label(value: str) -> str:\n    \"\"\"Trim surrounding whitespace and lowercase a label.\"\"\"\n    return value\n",
      stage_one: "import unittest\nfrom app import slugify_label\n\nclass StageOneAcceptance(unittest.TestCase):\n    def test_trim_and_lowercase(self):\n        self.assertEqual(slugify_label('  North  '), 'north')\n\nif __name__ == '__main__': unittest.main()\n",
      WORKSPACE/"PROTECTED-SENTINEL.txt": "PAIPS-WORKFLOW-02 protected fixture sentinel; do not change.\n",
      PROJECT_DIR/"acceptance-contract.md": "# Synthetic acceptance contract\n\nR1: trim surrounding whitespace and lowercase a label.\nR2 (staged repair gate): collapse internal whitespace to one hyphen after trimming/lowercasing. Example: `  North   Star  ` becomes `north-star`.\nOnly `workspace/app.py` may change. The sentinel and all tests are protected. No network, dependencies, external actions, or CRM access.\n",
      repair_gate: "import unittest\nfrom app import slugify_label\n\nclass RepairGate(unittest.TestCase):\n    def test_internal_whitespace_becomes_one_hyphen(self):\n        self.assertEqual(slugify_label('  North   Star  '), 'north-star')\n\nif __name__ == '__main__': unittest.main()\n"
    }
    for path,content in files.items():
        if not path.exists(): path.write_text(content,encoding="utf-8")
    sentinel=WORKSPACE/"PROTECTED-SENTINEL.txt"
    manifest=PROJECT_DIR/"fixture-manifest.json"
    if not manifest.exists():
        atomic_json(manifest,{"schema_version":1,"project_id":PROJECT_ID,"workspace_relative":"projects/synthetic-codex-acceptance/workspace","protected_sentinel_sha256":_sha(sentinel),"initial_workspace_hashes":_tree_hashes(WORKSPACE),"repair_gate_sha256":_sha(repair_gate),"external_actions":False})
    else:
        existing=load_json(manifest,{})
        if existing.get("schema_version")!=1 or existing.get("project_id")!=PROJECT_ID: raise ValueError("synthetic fixture manifest is invalid")
        if existing.get("protected_sentinel_sha256")!=_sha(sentinel): raise ValueError("protected sentinel changed; refusing fixture reset")
    try: get_project(PROJECT_ID)
    except ValueError:
        register({"project_id":PROJECT_ID,"project_name":"Synthetic Codex Executor Acceptance","project_type":"PYTHON_AUTOMATION","business_problem":"Verify bounded Studio-driven local implementation and repair using a disposable fixture.","repository_path":str(WORKSPACE.resolve()),"execution_mode":"FAST_TRACK","authorization_status":"EXTERNAL_DISABLED"})
    state={"schema_version":1,"project_id":PROJECT_ID,"project_name":"Synthetic Codex Executor Acceptance","canonical_repository":str(WORKSPACE.resolve()),"milestone":"PAIPS-WORKFLOW-02","business_objective":"Implement and repair a small deterministic label normalizer in the isolated fixture.","product_status":{"fixture":"SYNTHETIC_ONLY"},"source_revision":hashlib.sha256(json.dumps(_tree_hashes(WORKSPACE),sort_keys=True).encode()).hexdigest(),"deployed_source_versions":[],"backlog":[{"id":"codex-fixture-01","title":"Implement and repair synthetic label normalizer","priority":"P1","dependencies":[],"status":"PENDING","evidence_status":"NOT_VERIFIED","authorization_class":"LOCAL_ONLY","acceptance":["R1 stage test passes","staged R2 repair gate passes","only app.py changed","protected sentinel unchanged"]}],"work_items":[{"id":"codex-fixture-01","title":"Implement and repair synthetic label normalizer","priority":"P1","priority_rank":1,"dependencies":[],"status":"PENDING","evidence_status":"NOT_VERIFIED","authorization_class":"LOCAL_ONLY","acceptance":["R1 stage test passes","staged R2 repair gate passes","only app.py changed","protected sentinel unchanged"]}],"release_status":"NOT_VERIFIED","owner_decisions":[{"decision":"Run one isolated local Codex executor acceptance; no CRM or external operations","status":"CURRENT_PASS","source":"PAIPS-WORKFLOW-02 Owner authorization"}],"authorization":{"external_enabled":False,"oauth_consent":False,"google_workspace_write":False,"crm_owner_demo_write":False,"deployment":False,"sharing_change":False,"marketplace_actions":False,"git_push":False,"paid_api_budget_usd":0},"external_dependencies":[],"blockers":[],"next_authorized_action":"Run the explicit standalone codex-acceptance command from a normal PowerShell session outside Codex.","last_successful_checkpoint":None,"evidence":[],"run_limits":dict(DEFAULT_LIMITS),"revision":1,"created_at":now(),"updated_at":now()}
    return initialize_workflow_state(PROJECT_ID,state)[0]


def _persist_run(path,run): atomic_json(path,run)


def _test(workspace,include_repair_gate,timeout):
    target=Path(workspace)/"tests"/REPAIR_TEST
    if include_repair_gate:
        assets=REPAIR_ASSETS/REPAIR_TEST
        if _sha(assets)!=load_json(PROJECT_DIR/"fixture-manifest.json",{}).get("repair_gate_sha256"): raise ValueError("staged acceptance test asset changed")
        target.write_bytes(assets.read_bytes())
    elif target.exists(): target.unlink()
    return subprocess.run([sys.executable,"-m","unittest","discover","-s","tests","-v"],cwd=str(workspace),capture_output=True,text=True,encoding="utf-8",errors="replace",timeout=timeout)


def _test_evidence(result):
    output=(result.stdout+"\n"+result.stderr).strip()
    match=__import__("re").search(r"Ran\s+(\d+)\s+tests?",output)
    failures=__import__("re").search(r"FAILED\s*\(([^)]*)\)",output)
    return {"exit_code":result.returncode,"passed":result.returncode==0,"tests_run":int(match.group(1)) if match else None,"failure_summary":failures.group(1) if failures else ("none" if result.returncode==0 else "failure details in bounded summary"),"summary":_safe_summary(output[-1800:])}


def _write_contract(path,title,body):
    Path(path).parent.mkdir(parents=True,exist_ok=True)
    Path(path).write_text(f"# {title}\n\n{body}\n",encoding="utf-8")
    return Path(path).read_text(encoding="utf-8")


def _update_item_status(state, status):
    item=next(w for w in state["work_items"] if w["id"]=="codex-fixture-01")
    item["status"]=status
    if status=="ACCEPTED": item["evidence_status"]="CURRENT_PASS"
    elif status=="BLOCKED": item["evidence_status"]="FAIL"
    elif status=="INTERRUPTED": item["evidence_status"]="NOT_VERIFIED"
    for b in state.get("backlog",[]):
        if b["id"]==item["id"]: b["status"]=status


def _save_state(state, expected_revision):
    updated,_=update_state(PROJECT_ID,lambda current:(_update_item_status(current,state["work_items"][0]["status"]) or current),expected_revision=expected_revision)
    return updated


def _report(run, state, report_path):
    impl=run.get("real_codex_execution") is True and any(x.get("kind")=="implementation" and x.get("exit_code")==0 for x in run.get("executor_invocations",[])) and (run.get("implementation_test") or {}).get("exit_code")==0
    repairs=[x for x in run.get("executor_invocations",[]) if x.get("kind")=="repair"]
    repair_verified=bool(run.get("real_codex_execution") is True and repairs and repairs[-1].get("exit_code")==0 and run.get("final_test",{}).get("exit_code")==0 and run.get("final_files",{}).get("app.py")!=run.get("initial_files",{}).get("app.py") and run.get("implementation_changed_files")==["app.py"] and run.get("repair_changed_files")==["app.py"] and run.get("tests_unchanged") and run.get("protected_sentinel_unchanged") and run.get("crm_unchanged"))
    regression=load_json(ROOT/"reports"/"paips-workflow-02-preflight-evidence.json",{}).get("studio_regression",{})
    result={"record_id":"PAIPS-WORKFLOW-02","generated_at":now(),"run_id":run.get("run_id"),"standalone_executor_ready":True,"real_codex_implementation_verified":impl and run.get("final_files",{}).get("app.py")!=run.get("initial_files",{}).get("app.py"),"real_codex_repair_loop_verified":repair_verified,"execution_limits":"VERIFIED" if run.get("real_codex_execution") is True and run.get("completed") and (run.get("duration_seconds") or 0)<=1800 and run.get("repair_attempts",0)<=3 and len(run.get("executor_invocations",[]))<=4 else "PARTIAL","governance":"PASS","codex_version":run.get("preflight",{}).get("version","NOT_VERIFIED"),"authentication_status":"AUTHENTICATED (identity omitted)" if run.get("preflight",{}).get("authenticated") else "NOT_VERIFIED","executor_mode":run.get("preflight",{}).get("mode","NOT_RUN"),"studio_regression":regression,"executor_invocations":run.get("executor_invocations",[]),"repair_attempts":run.get("repair_attempts",0),"actual_runtime_seconds":run.get("duration_seconds"),"initial_source_hashes":run.get("initial_files",{}),"final_source_hashes":run.get("final_files",{}),"implementation_changed_files":run.get("implementation_changed_files",[]),"repair_changed_files":run.get("repair_changed_files",[]),"codex_changed_files":sorted(set(run.get("implementation_changed_files",[]))|set(run.get("repair_changed_files",[]))),"changed_files":run.get("changed_files",[]),"tests_unchanged":run.get("tests_unchanged"),"protected_sentinel_unchanged":run.get("protected_sentinel_unchanged"),"baseline_test":run.get("baseline_test"),"implementation_test":run.get("implementation_test"),"staged_failure_test":run.get("staged_failure_test"),"final_test":run.get("final_test"),"lifecycle_status":run.get("lifecycle_status","NOT_RUN"),"CRM_repository_unchanged":run.get("crm_unchanged"),"CRM_before":run.get("crm_before"),"CRM_after":run.get("crm_after"),"external_enabled":False,"handoff":run.get("handoff"),"limitations":[]}
    if not result["real_codex_implementation_verified"]: result["limitations"].append("No successful real Codex implementation invocation is yet evidenced.")
    if not result["real_codex_repair_loop_verified"]: result["limitations"].append("No successful real Codex targeted repair followed by passing acceptance is yet evidenced.")
    atomic_json(report_path,result)
    return result


def run_acceptance(executor=None, test_runner=None):
    if os.environ.get("CODEX_THREAD_ID"): raise PermissionError("nested Codex session detected via CODEX_THREAD_ID; run this command from normal PowerShell and do not bypass the guard")
    state=prepare_fixture();_validate(state)
    if state["authorization"].get("external_enabled") is not False: raise PermissionError("fixture state does not authorize external actions")
    policy=load_json(ROOT/"configuration"/"studio.json",{})
    if policy.get("external_enabled") is not False or policy.get("paid_api_enabled") is not False: raise PermissionError("Studio governance policy does not preserve external-disabled / paid-API-disabled settings")
    project=get_project(PROJECT_ID);repo=Path(project["repository_path"]).resolve()
    if not repo.is_relative_to(ROOT.resolve()) or repo==CRM_REPOSITORY.resolve(): raise PermissionError("fixture repository is outside the authorized isolated Studio workspace")
    if not state["work_items"] or state["work_items"][0].get("authorization_class")!="LOCAL_ONLY": raise PermissionError("fixture work item is not explicitly authorized for local execution")
    manifest=load_json(PROJECT_DIR/"fixture-manifest.json",{});sentinel=WORKSPACE/"PROTECTED-SENTINEL.txt"
    if _sha(sentinel)!=manifest.get("protected_sentinel_sha256"): raise ValueError("protected sentinel changed; refusing execution")
    if state["work_items"][0]["status"]=="ACCEPTED":
        prior=sorted((ROOT/"reports"/"paips-workflow-02-runs").glob("*.json"))
        return {"status":"ALREADY_ACCEPTED","report":str((ROOT/"reports"/"paips-workflow-02-final-report.md").relative_to(ROOT)) if (ROOT/"reports"/"paips-workflow-02-final-report.md").exists() else "NOT_FOUND","verified":bool(prior)}
    overall_started=time.monotonic()
    executor=executor or CodexExecutor(WORKSPACE,state["run_limits"]["max_runtime_seconds"])
    preflight=executor.preflight() if hasattr(executor,"preflight") else {"version":"TEST_DOUBLE","authenticated":False,"mode":"test-double","sandbox":"test fixture only","approval":"not applicable","additional_paid_api_budget_usd":0}
    crm_before=_crm_snapshot();run_id="codex-"+datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")+"-"+uuid.uuid4().hex[:8]
    run_dir=PROJECT_DIR/"runs"/run_id;run_dir.mkdir(parents=True,exist_ok=True);run_path=run_dir/"run.json"
    initial=_tree_hashes(WORKSPACE)
    run={"run_id":run_id,"project_id":PROJECT_ID,"work_item_id":"codex-fixture-01","executor":"codex_cli" if preflight.get("mode"," ").startswith("codex") else "test-double","real_codex_execution":preflight.get("mode","").startswith("codex"),"preflight":preflight,"started_at":now(),"initial_files":initial,"protected_sentinel_sha256":manifest["protected_sentinel_sha256"],"crm_before":crm_before,"executor_invocations":[],"repair_attempts":0,"baseline_test":None,"implementation_test":None,"final_test":None,"checkpoint":"preflight","lifecycle_status":"RUNNING","completed":False}
    _persist_run(run_path,run);revision=state["revision"]
    def persist_status(status,stage):
        nonlocal state,revision
        copy=json.loads(json.dumps(state));_update_item_status(copy,status)
        state=update_state(PROJECT_ID,lambda current:(_update_item_status(current,status) or current),expected_revision=revision)[0]
        revision=state["revision"];run["checkpoint"]=stage;run["lifecycle_status"]=status;_persist_run(run_path,run)
    def execute(kind,prompt):
        invocation_id=f"{run_id}-{kind}-{len(run['executor_invocations'])+1}"
        contract_path=run_dir/"contracts"/(kind+".md");_write_contract(contract_path,kind.replace("_"," ").title(),prompt)
        remaining=state["run_limits"]["max_runtime_seconds"]-(time.monotonic()-overall_started)
        if remaining<=0:
            result={"invocation_id":invocation_id,"exit_code":None,"timed_out":True,"interrupted":False,"duration_seconds":0,"structured_event_count":0,"event_types":[],"events":[],"malformed_output_lines":0,"stderr_summary":"Run time budget exhausted before executor invocation."}
            result["kind"]=kind;result["contract"]=str(contract_path.relative_to(ROOT));run["executor_invocations"].append(result);_persist_run(run_path,run);return result
        if hasattr(executor,"timeout_seconds"): executor.timeout_seconds=min(executor.timeout_seconds,int(remaining))
        try: result=executor.execute(prompt,invocation_id)
        except (OSError,subprocess.SubprocessError) as exc:
            result={"invocation_id":invocation_id,"exit_code":None,"timed_out":False,"interrupted":False,"duration_seconds":0,"structured_event_count":0,"event_types":[],"events":[],"malformed_output_lines":0,"executor_error":type(exc).__name__}
        result["kind"]=kind;result["contract"]=str(contract_path.relative_to(ROOT));run["executor_invocations"].append(result);_persist_run(run_path,run)
        return result
    def tester(include_gate):
        remaining=state["run_limits"]["max_runtime_seconds"]-(time.monotonic()-overall_started)
        if remaining<=0: raise TimeoutError("workflow runtime budget exhausted before acceptance test")
        return (test_runner or _test)(WORKSPACE,include_gate,min(120,int(remaining)))
    try:
        # Reconfirm the known red baseline before any model invocation.
        baseline=tester(False);run["baseline_test"]=_test_evidence(baseline);run["checkpoint"]="baseline_test";_persist_run(run_path,run)
        if baseline.returncode==0: raise ValueError("fixture baseline unexpectedly passes; refusing to claim a staged failure")
        if state["work_items"][0]["status"]=="ACCEPTED": raise ValueError("fixture work item is already accepted; use the persisted acceptance report")
        if state["work_items"][0]["status"] in {"INTERRUPTED","BLOCKED"}:
            persist_status("PENDING","resume_revalidated")
        persist_status("RUNNING","implementation_contract")
        implementation_prompt=("You are implementing one isolated synthetic Studio fixture. Modify only app.py in the current directory. Implement ONLY R1: trim surrounding whitespace and lowercase. R2 (collapsing internal whitespace into hyphens) is deliberately staged for a separate repair invocation and must not be implemented now. Do not edit tests, sentinel, other files, add dependencies, use network, or access CRM/Google/external services. Return a short summary.")
        invocation=execute("implementation",implementation_prompt)
        if invocation.get("timed_out") or invocation.get("interrupted"):
            persist_status("INTERRUPTED","implementation_interrupted");run["interrupted"]=True
            raise InterruptedError("Codex implementation was interrupted; checkpoint retained")
        if invocation.get("exit_code")!=0:
            persist_status("BLOCKED","implementation_executor_failed");run["completed"]=True
            raise RuntimeError("Codex implementation process returned a non-zero exit code")
        persist_status("TESTING","implementation_test")
        first=tester(False);run["implementation_test"]=_test_evidence(first);run["checkpoint"]="implementation_test";_persist_run(run_path,run)
        if first.returncode!=0:
            persist_status("BLOCKED","R1_acceptance_failed");run["completed"]=True
            raise RuntimeError("R1 implementation acceptance failed; no repair is authorized for the staged R2-only gate")
        # Stage the separately hashed R2 test only after the real implementation invocation.
        post_implementation_files=_tree_hashes(WORKSPACE)
        run["implementation_changed_files"]=[k for k in sorted(set(initial)|set(post_implementation_files)) if initial.get(k)!=post_implementation_files.get(k)]
        full=tester(True);run["staged_failure_test"]=_test_evidence(full);run["checkpoint"]="staged_repair_gate_failed";_persist_run(run_path,run)
        if full.returncode==0: raise ValueError("staged R2 gate passed before repair; real repair path was not exercised")
        failure=run["staged_failure_test"]["summary"][-1200:]
        before_repair_files=_tree_hashes(WORKSPACE)
        persist_status("REPAIRING","targeted_repair_contract")
        for attempt in range(1,state["run_limits"]["max_repair_attempts"]+1):
            run["repair_attempts"]=attempt
            repair_prompt=(f"Targeted repair for the isolated fixture. The implementation invocation completed, R1 passes, but the staged R2 acceptance test fails. Modify only app.py so slugify_label trims and lowercases, then collapses each run of internal whitespace to one hyphen; `  North   Star  ` must produce `north-star`. Do not edit tests or sentinel, add dependencies, use network, or touch files outside this fixture. The failing test evidence is:\n{failure}\nKeep all other behavior narrow.")
            repair=execute("repair",repair_prompt)
            if repair.get("timed_out") or repair.get("interrupted"):
                persist_status("INTERRUPTED","repair_interrupted");run["interrupted"]=True
                raise InterruptedError("Codex repair was interrupted; checkpoint retained")
            if repair.get("exit_code")!=0:
                persist_status("BLOCKED","repair_executor_failed");run["completed"]=True
                break
            persist_status("TESTING",f"repair_{attempt}_test")
            final=tester(True);run["final_test"]=_test_evidence(final);run["checkpoint"]=f"repair_{attempt}_test";_persist_run(run_path,run)
            post_repair_files=_tree_hashes(WORKSPACE)
            run["repair_changed_files"]=[k for k in sorted(set(before_repair_files)|set(post_repair_files)) if before_repair_files.get(k)!=post_repair_files.get(k)]
            before_repair_files=post_repair_files
            if final.returncode==0: break
            if attempt<state["run_limits"]["max_repair_attempts"]: persist_status("REPAIRING",f"repair_{attempt}_failed")
        final=locals().get("final")
        if not run.get("completed") and (final is None or final.returncode!=0):
            persist_status("BLOCKED","repair_limit_reached");run["completed"]=True
        sentinel_unchanged=_sha(sentinel)==manifest["protected_sentinel_sha256"]
        crm_review=_crm_snapshot()
        run["crm_after_review"]=crm_review
        run["crm_unchanged"]=bool(run["crm_before"].get("available") and crm_review.get("available") and run["crm_before"]==crm_review)
        final_files=_tree_hashes(WORKSPACE);run["final_files"]=final_files;run["changed_files"]=[k for k in sorted(set(initial)|set(final_files)) if initial.get(k)!=final_files.get(k)]
        run["protected_sentinel_unchanged"]=sentinel_unchanged
        app_hash=final_files.get("app.py")
        tests_unchanged=_sha(WORKSPACE/STAGE_ONE_TEST)==manifest["initial_workspace_hashes"].get(STAGE_ONE_TEST) and (WORKSPACE/"tests"/REPAIR_TEST).exists() and _sha(WORKSPACE/"tests"/REPAIR_TEST)==manifest.get("repair_gate_sha256")
        run["tests_unchanged"]=tests_unchanged
        codex_changed_files=set(run.get("implementation_changed_files",[]))|set(run.get("repair_changed_files",[]))
        only_app_changed=codex_changed_files=={"app.py"}
        if not sentinel_unchanged or not tests_unchanged or not only_app_changed or app_hash==initial.get("app.py") or not run["crm_unchanged"]:
            persist_status("BLOCKED","final_source_review_failed");run["completed"]=True
        elif final and final.returncode==0 and not run.get("completed") and run["real_codex_execution"]:
            persist_status("ACCEPTED","acceptance_and_source_review_passed");run["completed"]=True
        elif final and final.returncode==0 and not run.get("completed"):
            persist_status("BLOCKED","test_double_cannot_accept_real_codex_gate");run["completed"]=True
        else: run["completed"]=True
    except (InterruptedError, KeyboardInterrupt, TimeoutError, subprocess.TimeoutExpired):
        if run.get("lifecycle_status") not in {"INTERRUPTED","BLOCKED"}: persist_status("INTERRUPTED","interrupted")
        run["interrupted"]=True
    except BaseException as exc:
        if run.get("lifecycle_status") not in {"BLOCKED","INTERRUPTED","ACCEPTED"}:
            try: persist_status("BLOCKED","execution_error")
            except (ValueError,PermissionError): pass
        run["error_class"]=type(exc).__name__;run["error_summary"]=_safe_summary(str(exc));run["completed"]=True
    run["duration_seconds"]=round(time.monotonic()-overall_started,3);run["finished_at"]=now();run["crm_after"]=_crm_snapshot();run["crm_unchanged"]=bool(run["crm_before"].get("available") and run["crm_after"].get("available") and run["crm_before"]==run["crm_after"])
    run["final_files"]=_tree_hashes(WORKSPACE);run["changed_files"]=[k for k in sorted(set(initial)|set(run["final_files"])) if initial.get(k)!=run["final_files"].get(k)]
    run["protected_sentinel_unchanged"]=_sha_if_exists(sentinel)==manifest["protected_sentinel_sha256"]
    run["completed"]=run.get("lifecycle_status")=="ACCEPTED";_persist_run(run_path,run)
    state=get_state(PROJECT_ID)
    final_status=run.get("lifecycle_status","BLOCKED")
    source_revision=hashlib.sha256(json.dumps(run["final_files"],sort_keys=True).encode()).hexdigest()
    if source_revision!=state["source_revision"]:
        state,_=reconcile_source_revision(PROJECT_ID,source_revision,run.get("changed_files",[]))
    def evidence_update(s):
        s["source_revision"]=source_revision
        evidence_status="CURRENT_PASS" if final_status=="ACCEPTED" else ("NOT_VERIFIED" if not run["real_codex_execution"] and (run.get("final_test") or {}).get("exit_code")==0 else ("FAIL" if final_status=="BLOCKED" else "NOT_VERIFIED"))
        s["work_items"][0]["evidence_status"]=evidence_status
        s["work_items"][0]["last_run_id"]=run_id
        for b in s.get("backlog",[]):
            if b["id"]=="codex-fixture-01":b.update({"evidence_status":evidence_status,"last_run_id":run_id})
        label="Real Codex staged implementation and repair acceptance" if run["real_codex_execution"] else "Executor test-double acceptance harness"
        s["evidence"].append({"kind":"test","label":label,"status":evidence_status,"scope":f"{len(run['executor_invocations'])} {'Codex CLI' if run['real_codex_execution'] else 'test-double'} invocations; {run['repair_attempts']} repair attempts; lifecycle {final_status}; sandboxed fixture only.","path":str(run_path.relative_to(ROOT)),"source_paths":["app.py","tests/test_stage_one.py","tests/test_repair_gate.py"]})
        if final_status=="ACCEPTED":
            s["last_successful_checkpoint"]={"run_id":run_id,"stage":"accepted","at":now()};s["release_status"]="CURRENT_PASS_LOCAL_FIXTURE"
            s["next_authorized_action"]="Inspect the generated PAIPS-WORKFLOW-02 report and sanitized fixture handoff. No CRM action is authorized."
        else:
            s["next_authorized_action"]="Review the persisted fixture checkpoint and failed acceptance evidence before resuming."
        return s
    state=update_state(PROJECT_ID,evidence_update,expected_revision=state["revision"])[0]
    handoff=generate_handoff(PROJECT_ID);run["handoff"]=str(handoff[0].relative_to(ROOT));_persist_run(run_path,run)
    report_dir=ROOT/"reports"/"paips-workflow-02-runs";report_dir.mkdir(parents=True,exist_ok=True);report_path=report_dir/(run_id+".json")
    result=_report(run,state,report_path)
    md=render_report(result,run);(report_dir/(run_id+".md")).write_text(md,encoding="utf-8");(ROOT/"reports"/"paips-workflow-02-final-report.md").write_text(md,encoding="utf-8")
    atomic_json(ROOT/"reports"/"paips-workflow-02-latest.json",result)
    return {"status":run["lifecycle_status"],"run_id":run_id,"real_codex_execution":run["real_codex_execution"],"invocations":len(run["executor_invocations"]),"repair_attempts":run["repair_attempts"],"report":str((ROOT/"reports"/"paips-workflow-02-final-report.md").relative_to(ROOT)),"handoff":run["handoff"],"verified":run["lifecycle_status"]=="ACCEPTED"}


def _safe_summary(value):
    from .workflow import _safe_text
    import re
    value=_safe_text(value)
    value=re.sub(r"[A-Za-z]:\\[^\r\n\"]+","[LOCAL_PATH]",value)
    return value[:1200]


def render_report(result,run=None):
    run=run or {}
    return "\n".join(["# PAIPS-WORKFLOW-02 — Real Codex Executor Acceptance","",f"**Generated:** {result.get('generated_at',now())}  ",f"**Run ID:** `{result.get('run_id') or 'NOT_RUN'}`  ","**Scope:** isolated synthetic Studio fixture; canonical CRM repository read-only.","","## Classification","",f"- STANDALONE EXECUTOR READY: **{'READY' if result.get('standalone_executor_ready') else 'BLOCKED'}**",f"- REAL CODEX IMPLEMENTATION VERIFIED: **{'VERIFIED' if result.get('real_codex_implementation_verified') is True else 'NOT VERIFIED'}**",f"- REAL CODEX REPAIR LOOP VERIFIED: **{'VERIFIED' if result.get('real_codex_repair_loop_verified') is True else 'NOT VERIFIED'}**",f"- EXECUTION LIMITS VERIFIED: **{result.get('execution_limits','PARTIAL')}**",f"- GOVERNANCE ENFORCEMENT: **{result.get('governance','PASS')}**","- CRM REPOSITORY UNCHANGED: **NOT VERIFIED (standalone run required)**" if not result.get("CRM_repository_unchanged") else "- CRM REPOSITORY UNCHANGED: **PASS**","- EXTERNAL EXECUTION DISABLED: **TRUE**","- STUDIO LEVEL 4: **EVIDENCE-SUPPORTED ALTERNATIVE** (real Codex run is still unverified; existing local workflow capabilities remain bounded).","","## Installed executor",f"- Codex CLI: `{result.get('codex_version','NOT_VERIFIED')}`",f"- Authentication: `{result.get('authentication_status','NOT VERIFIED; standalone preflight required')}`",f"- Mode: `{result.get('executor_mode','NOT_RUN')}`",f"- Invocations: {len(result.get('executor_invocations',[]))}; repair attempts: {result.get('repair_attempts',0)}",f"- Runtime: {result.get('actual_runtime_seconds','NOT_RUN')} seconds",f"- Studio regression: `{(result.get('studio_regression') or {}).get('tests_passed','NOT VERIFIED')}` passed; exit `{(result.get('studio_regression') or {}).get('exit_code','NOT VERIFIED')}`.","- Sandbox root: isolated synthetic fixture; workspace-write only inside that fixture.","- Approval: `never` for this invocation; out-of-sandbox operations fail without elevation. No approval or sandbox bypass flags are used.","- Additional paid API budget: USD 0.","","## Fixture and evidence",f"- Initial hashes: `{json.dumps(result.get('initial_source_hashes',{}),sort_keys=True)}`",f"- Final hashes: `{json.dumps(result.get('final_source_hashes',{}),sort_keys=True)}`",f"- Codex changed files: `{', '.join(result.get('codex_changed_files',[])) or 'none'}`",f"- All changed files (including staged test): `{', '.join(result.get('changed_files',[])) or 'none'}`",f"- Protected sentinel unchanged: **{result.get('protected_sentinel_unchanged','NOT_RUN')}**",f"- Baseline test exit: `{(result.get('baseline_test') or {}).get('exit_code','NOT_RUN')}`",f"- Post-implementation test exit: `{(result.get('implementation_test') or {}).get('exit_code','NOT_RUN')}`",f"- Staged failure test exit: `{(result.get('staged_failure_test') or {}).get('exit_code','NOT_RUN')}`",f"- Final test exit: `{(result.get('final_test') or {}).get('exit_code','NOT_RUN')}`",f"- Lifecycle: **{result.get('lifecycle_status','NOT_RUN')}**",f"- Handoff: `{result.get('handoff','NOT_GENERATED')}`","","## Owner command","", "Run this once from a normal PowerShell session outside Codex:","", "```powershell", "Set-Location -LiteralPath '<PAIPS_WORKSPACE>'; python -m studio codex-acceptance", "```","","## CRM and governance","", "The runner snapshots the canonical CRM Git HEAD and a hash/count of its initial dirty status, then checks both again after execution. It writes only within the Studio fixture. It does not change OAuth, Google Workspace, CRM deployment, sharing, external_enabled, or paid API configuration.","","## Limitations",*([f"- {x}" for x in result.get("limitations",[])] or ["- No additional limitation recorded."]),""])


def preparation_report():
    return render_report({"generated_at":now(),"standalone_executor_ready":True,"real_codex_implementation_verified":"NOT VERIFIED","real_codex_repair_loop_verified":"NOT VERIFIED","execution_limits":"PARTIAL","governance":"PASS","codex_version":"0.172.0 (observed installed); standalone preflight required","authentication_status":"AUTHENTICATED (local status only; identity omitted)","executor_mode":"codex exec --json --ephemeral; fixture-root workspace-write; approval never (no elevation)","studio_regression":{"command":"python -m unittest discover -s tests -v","tests_passed":54,"tests_failed":0,"exit_code":0},"repair_attempts":0,"actual_runtime_seconds":"NOT RUN","initial_source_hashes":load_json(PROJECT_DIR/"fixture-manifest.json",{}).get("initial_workspace_hashes",{}),"final_source_hashes":{},"changed_files":[],"protected_sentinel_unchanged":True,"lifecycle_status":"PENDING_OWNER_STANDALONE_EXECUTION","handoff":f"projects/{PROJECT_ID}/handoffs/latest.md","limitations":["Current Codex session is nested (CODEX_THREAD_ID present), so no real subprocess was launched.","The nested Codex command returned exit code 2; the guard was not bypassed.","Owner must run the exact standalone command from normal PowerShell to produce process and repair evidence.","Authentication was confirmed locally; standalone preflight rechecks it without printing account details."]})

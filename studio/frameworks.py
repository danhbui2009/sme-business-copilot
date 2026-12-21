"""Pinned upstream verification and deterministic local fallback selection."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from .core import ROOT

LOCK=ROOT/"upstream"/"upstream-lock.json"
FALLBACK_FILES={
    "agency-agents":["agents/catalog.json"],
    "bmad-method":["workflows/lifecycle.md","skills/planning/SKILL.md"],
    "superpowers":["skills/implementation/SKILL.md","skills/verification/SKILL.md"]
}

def _git(path: Path, *args):
    result=subprocess.run(["git","-C",str(path),*args],capture_output=True,text=True)
    if result.returncode: return None, (result.stderr or result.stdout).strip()
    return result.stdout.strip(), None

def verified_source(integration):
    expected=integration.get("expected_commit")
    sources=(ROOT/"upstream"/"sources").resolve()
    path=(sources/integration["id"]).resolve()
    if not path.is_relative_to(sources): return False,{"status":"SOURCE_PATH_ESCAPE","source_path":str(path)}
    if not expected or not path.is_dir(): return False, {"status":"NOT_RETRIEVED","source_path":str(path)}
    actual,error=_git(path,"rev-parse","HEAD")
    if error: return False,{"status":"INVALID_SOURCE","source_path":str(path),"error":error}
    if actual.lower()!=expected.lower(): return False,{"status":"COMMIT_MISMATCH","expected_commit":expected,"actual_commit":actual,"source_path":str(path)}
    license_path=path/integration.get("license_file","LICENSE")
    if not license_path.is_file(): return False,{"status":"LICENSE_MISSING","actual_commit":actual,"source_path":str(path)}
    import hashlib
    digest=hashlib.sha256(license_path.read_bytes()).hexdigest()
    pinned_hash=integration.get("license_sha256")
    if pinned_hash and digest.lower()!=pinned_hash.lower(): return False,{"status":"LICENSE_HASH_MISMATCH","actual_commit":actual,"actual_license_sha256":digest,"source_path":str(path)}
    return True,{"status":"PINNED_SOURCE_VERIFIED","expected_commit":expected,"actual_commit":actual,"license_path":str(license_path),"license_sha256":digest,"source_path":str(path)}

def integration_status():
    data=json.loads(LOCK.read_text(encoding="utf-8"))
    statuses=[]
    for item in data.get("integrations",[]):
        ok,details=verified_source(item)
        fallback=load_fallback(item["id"])
        statuses.append({"id":item["id"],"repository_url":item.get("repository_url"),"expected_commit":item.get("expected_commit"),"actual_commit":details.get("actual_commit"),"license":item.get("license"),"license_file":item.get("license_file"),"license_sha256":details.get("license_sha256"),"retrieval_status":item.get("retrieval_status"),"source_verified":ok,"status":details["status"],"fallback":"LOCAL_FALLBACK_ACTIVE" if fallback else "FALLBACK_INVALID","fallback_verified":bool(fallback),"fallback_files":list(fallback),"native_codex":"NOT_VERIFIED","details":details})
    return statuses

def load_fallback(framework_id):
    paths=FALLBACK_FILES.get(framework_id)
    if not paths: raise ValueError("unknown framework: "+framework_id)
    result={}
    for relative in paths:
        path=(ROOT/relative).resolve()
        if not path.is_relative_to(ROOT.resolve()) or not path.is_file(): raise ValueError("local framework fallback is missing or outside Studio")
        result[relative]=path.read_text(encoding="utf-8")
    return result

def select_guidance(framework_id, relative_path):
    data=json.loads(LOCK.read_text(encoding="utf-8"))
    item=next((x for x in data.get("integrations",[]) if x["id"]==framework_id),None)
    if not item: raise ValueError("unknown framework: "+framework_id)
    if relative_path not in item.get("reviewed_assets",[]): raise ValueError("upstream file has not been reviewed and allowlisted")
    ok,details=verified_source(item)
    if not ok: raise ValueError("pinned upstream unavailable or invalid: "+details["status"])
    base=(ROOT/"upstream"/"sources"/framework_id).resolve()
    if not base.is_relative_to((ROOT/"upstream"/"sources").resolve()): raise ValueError("source path escapes upstream directory")
    target=(base/relative_path).resolve()
    if not target.is_relative_to(base) or not target.is_file(): raise ValueError("reviewed upstream path is invalid")
    return target.read_text(encoding="utf-8")

def assert_external_action_disabled(action):
    if not isinstance(action,str) or not action.strip(): raise ValueError("action name is required")
    policy=json.loads((ROOT/"configuration"/"studio.json").read_text(encoding="utf-8"))
    if policy.get("external_enabled") is not False: raise PermissionError("external action policy must remain disabled")
    raise PermissionError(f"external action disabled by PAIPS governance: {action}")

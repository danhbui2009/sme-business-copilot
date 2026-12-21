"""Portable, validated locations for the Studio and its linked repositories."""
from __future__ import annotations

import json
import os
from pathlib import Path

from .core import ROOT, REGISTRY, atomic_json, load_json

CONFIG = ROOT / "configuration" / "workspaces.json"
MARKERS = {
    "studio": ("pyproject.toml", "studio/__init__.py", "projects/registry.json"),
    "crm": ("portfolio/commercial-launch", "portfolio/screenshots"),
    "prod_portfolio": ("config/portfolio_schema.json", "scripts/pipeline_lib.py", "projects/sme-salesflow-crm/project_manifest.json"),
}
ENV = {"crm": "PAIPS_CRM_REPOSITORY", "prod_portfolio": "PAIPS_PROD_PORTFOLIO_REPOSITORY"}
DEFAULTS = {"crm": "../Upwork/CRM/sme-salesflow-crm", "prod_portfolio": "../Upwork/Prod_portfolio"}


def _config():
    data = load_json(CONFIG, {"schema_version": 1, "repositories": {k: v for k, v in DEFAULTS.items()}})
    if data.get("schema_version") != 1 or not isinstance(data.get("repositories"), dict):
        raise ValueError("configuration/workspaces.json must contain schema_version 1 and a repositories object")
    return data


def _resolve(kind: str, configured=None) -> Path:
    if kind == "studio":
        return ROOT.resolve()
    if kind not in ENV:
        raise ValueError("workspace kind must be studio, crm or prod_portfolio")
    raw = os.environ.get(ENV[kind]) or configured or _config()["repositories"].get(kind)
    if not raw:
        raise ValueError(f"No path configured for {kind}; use python -m studio workspace configure")
    p = Path(raw).expanduser()
    return (p if p.is_absolute() else ROOT / p).resolve()


def repository(kind: str) -> Path:
    """Return the currently configured repository path without assuming a machine root."""
    return _resolve(kind)


def reference(value: str | Path) -> Path:
    """Resolve @crm/... and @prod_portfolio/... references in active contracts."""
    raw = str(value)
    for prefix, kind in (("@crm", "crm"), ("@prod_portfolio", "prod_portfolio")):
        if raw == prefix:
            return repository(kind)
        if raw.startswith(prefix + "/") or raw.startswith(prefix + "\\"):
            return repository(kind).joinpath(*raw[len(prefix) + 1:].replace("\\", "/").split("/"))
    p = Path(raw).expanduser()
    return (p if p.is_absolute() else ROOT / p).resolve()


def _missing(root: Path, markers):
    return [marker for marker in markers if not (root / marker).exists()]


def diagnose() -> dict:
    config = _config()
    roots = {"studio": ROOT.resolve(), "crm": _resolve("crm", config["repositories"].get("crm")), "prod_portfolio": _resolve("prod_portfolio", config["repositories"].get("prod_portfolio"))}
    checks = {name: {"path": str(path), "exists": path.is_dir(), "missing_markers": _missing(path, MARKERS[name])} for name, path in roots.items()}
    try:
        registry = load_json(REGISTRY, {})
        crm_records = [x for x in registry.get("projects", []) if x.get("project_id") == "sme-salesflow-crm"]
        checks["registry"] = {"entry_count": len(crm_records), "path": crm_records[0].get("repository_path") if len(crm_records) == 1 else None,
                              "resolves": bool(len(crm_records) == 1 and Path(crm_records[0].get("repository_path", "")).resolve() == roots["crm"]),
                              "workflow_path_matches": bool(len(crm_records) == 1 and crm_records[0].get("workflow_state", {}).get("canonical_repository") == str(roots["crm"]))}
    except (OSError, ValueError, TypeError) as exc:
        checks["registry"] = {"error": str(exc)}
    checks["visual_contract"] = {"path": "projects/sme-salesflow-crm/visuals/clean-vector-sketch-v2/contract.json", "resolves": (ROOT / "projects/sme-salesflow-crm/visuals/clean-vector-sketch-v2/contract.json").is_file()}
    checks["visual_output"] = {"path": "projects/sme-salesflow-crm/visuals/clean-vector-sketch-v2", "resolves": (ROOT / "projects/sme-salesflow-crm/visuals/clean-vector-sketch-v2/asset-manifest.json").is_file()}
    ok = all(c.get("exists") and not c.get("missing_markers") for k, c in checks.items() if k in roots)
    ok = ok and checks.get("registry", {}).get("entry_count") == 1 and checks["registry"].get("resolves") and checks["registry"].get("workflow_path_matches") and checks["visual_contract"]["resolves"] and checks["visual_output"]["resolves"]
    return {"status": "CURRENT_PASS" if ok else "FAIL", "repository_root": str(ROOT.resolve()), "checks": checks, "external_enabled": False}


def configure(crm=None, prod_portfolio=None) -> dict:
    """Atomically set explicitly selected repository roots and repair the existing CRM registry record."""
    data = _config()
    def explicit(raw, kind):
        if raw is None: return _resolve(kind, data["repositories"].get(kind))
        path = Path(raw).expanduser()
        return (path if path.is_absolute() else ROOT / path).resolve()
    chosen = {"crm": explicit(crm, "crm"), "prod_portfolio": explicit(prod_portfolio, "prod_portfolio")}
    for name, path in chosen.items():
        missing = _missing(path, MARKERS[name])
        if missing:
            raise ValueError(f"Invalid {name} repository at {path}; missing required markers: {', '.join(missing)}")
    old_registry = load_json(REGISTRY, {})
    old_config = _config()
    config_backup = CONFIG.with_suffix(".json.bak")
    registry_backup = REGISTRY.with_suffix(".json.bak")
    config_written = False
    try:
        registry = load_json(REGISTRY, {})
        records = registry.get("projects", [])
        crm_records = [x for x in records if x.get("project_id") == "sme-salesflow-crm"]
        if len(crm_records) != 1:
            raise ValueError(f"Expected exactly one sme-salesflow-crm registry entry; found {len(crm_records)}")
        record = crm_records[0]
        record["repository_path"] = str(chosen["crm"])
        state = record.get("workflow_state")
        if isinstance(state, dict):
            state["canonical_repository"] = str(chosen["crm"])
            state["revision"] = int(state.get("revision", 0)) + 1
        data["repositories"] = {"crm": os.path.relpath(chosen["crm"], ROOT), "prod_portfolio": os.path.relpath(chosen["prod_portfolio"], ROOT)}
        data["schema_version"] = 1
        atomic_json(config_backup, old_config)
        atomic_json(registry_backup, old_registry)
        atomic_json(CONFIG, data)
        config_written = True
        atomic_json(REGISTRY, registry)
    except Exception:
        # The two active files cannot share a filesystem transaction; restore from
        # recovery snapshots if the second atomic replace fails.
        if config_written: atomic_json(CONFIG, load_json(config_backup, old_config))
        raise
    result = diagnose()
    if result["status"] != "CURRENT_PASS":
        raise ValueError("Workspace configuration was written but verification failed; inspect `python -m studio workspace diagnose`.")
    return result

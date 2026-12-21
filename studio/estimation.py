"""Evidence-labelled project estimation and execution analytics.

Durations use hours. PERT expected values are weighted planning estimates,
not statistical quantiles. Historical calibration is deliberately gated.
"""
from __future__ import annotations

import json
import math
import statistics
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .core import ROOT, atomic_json, load_json

BASE = ROOT / "projects" / "paips-ai-harness-rag" / "estimation"
EVIDENCE = ROOT / "projects" / "paips-ai-harness-rag" / "evidence" / "estimation-r1"
TASK_TYPES = {f"T{i}_{name}" for i, name in enumerate(("DIRECT_REUSE", "CONFIGURATION", "ADAPTATION", "NEW_DEVELOPMENT", "INTEGRATION", "EXPERIMENTAL_AI", "VERIFICATION", "PRODUCTIZATION", "EXTERNAL_DEPENDENCY"), 1)}
QUALITY = {"MEASURED", "DERIVED", "OWNER_ATTESTED", "ESTIMATED", "NOT_VERIFIED"}


def pert(optimistic, likely, pessimistic):
    try: vals = [float(optimistic), float(likely), float(pessimistic)]
    except (TypeError, ValueError) as exc: raise ValueError("PERT inputs must be finite numbers") from exc
    if any(not math.isfinite(v) for v in vals) or not (0 <= vals[0] <= vals[1] <= vals[2]):
        raise ValueError("PERT inputs must satisfy 0 <= optimistic <= likely <= pessimistic")
    return (vals[0] + 4 * vals[1] + vals[2]) / 6


def _validate_tasks(tasks):
    if not isinstance(tasks, list) or not tasks:
        raise ValueError("forecast requires a non-empty work_packages array")
    by_id = {}
    for t in tasks:
        if not isinstance(t, dict) or not t.get("id") or t["id"] in by_id:
            raise ValueError("work package IDs must be present and unique")
        if t.get("task_type") not in TASK_TYPES:
            raise ValueError(f"unsupported task_type for {t.get('id')}")
        if t.get("complexity") not in {"LOW", "MEDIUM", "HIGH"} or t.get("reuse_level") not in {"LOW", "MEDIUM", "HIGH"}:
            raise ValueError(f"complexity and reuse_level are required for {t['id']}")
        if not t.get("scope_version"):
            raise ValueError(f"scope_version is required for {t['id']}")
        for key in ("execution_hours", "owner_hours", "waiting_hours"):
            if key not in t:
                raise ValueError(f"{key} is required for {t['id']}")
            if key == "waiting_hours":
                if not isinstance(t[key], (int, float)) or not math.isfinite(t[key]) or t[key] < 0:
                    raise ValueError(f"{key} must be a finite non-negative number")
            else:
                spec = t[key]
                if not isinstance(spec, dict):
                    raise ValueError(f"{key} must contain optimistic, likely, pessimistic")
                pert(spec.get("optimistic"), spec.get("likely"), spec.get("pessimistic"))
        if t["task_type"] == "T6_EXPERIMENTAL_AI":
            exp = t.get("experiment")
            needed = ("feasibility_preflight", "time_budget_hours", "attempt_budget", "stop_condition", "fallback_strategy", "owner_decision_required")
            if not isinstance(exp, dict) or any(k not in exp for k in needed):
                raise ValueError(f"T6 task {t['id']} requires experiment controls: {', '.join(needed)}")
            if exp["time_budget_hours"] <= 0 or exp["attempt_budget"] < 1:
                raise ValueError("experimental budgets must be positive")
        by_id[t["id"]] = t
    for t in tasks:
        deps = t.get("dependencies", [])
        if not isinstance(deps, list) or any(not isinstance(d,str) for d in deps) or len(deps) != len(set(deps)) or t["id"] in deps:
            raise ValueError(f"invalid dependencies for {t['id']}")
        if any(d not in by_id for d in deps):
            raise ValueError(f"unknown dependency for {t['id']}")
    return by_id


def _topological(by_id):
    state, order = {}, []
    def visit(node):
        if state.get(node) == 1:
            raise ValueError("dependency graph contains a cycle")
        if state.get(node) == 2:
            return
        state[node] = 1
        for dep in by_id[node].get("dependencies", []):
            visit(dep)
        state[node] = 2
        order.append(node)
    for node in by_id:
        visit(node)
    return order


def _schedule(by_id, order, scenario):
    finish, path, active_path, wait_path = {}, {}, {}, {}
    for node in order:
        task = by_id[node]
        dep = max(task.get("dependencies", []), key=lambda d: finish[d], default=None)
        base = finish[dep] if dep else 0.0
        active = float(task["execution_hours"][scenario])
        waiting = float(task["waiting_hours"])
        finish[node] = base + active + waiting
        path[node] = (path[dep] if dep else []) + [node]
        active_path[node] = (active_path[dep] if dep else 0.0) + active
        wait_path[node] = (wait_path[dep] if dep else 0.0) + waiting
    end = max(finish, key=finish.get)
    return {"duration_hours": finish[end], "critical_path": path[end], "critical_path_active_hours": active_path[end], "critical_path_waiting_hours": wait_path[end]}


def _historical_records(path=None):
    src = Path(path) if path else BASE / "historical-calibration.json"
    data = load_json(src, {"records": []})
    if not isinstance(data, dict) or not isinstance(data.get("records"), list):
        raise ValueError("historical calibration file must contain records array")
    for r in data["records"]:
        if r.get("duration_quality") not in QUALITY:
            raise ValueError("invalid historical duration quality")
    return data["records"]


def calibration(task, records):
    cohort = [r for r in records if r.get("calibration_eligible") is True and r.get("duration_quality") == "MEASURED" and r.get("task_type") == task["task_type"] and r.get("complexity") == task["complexity"] and r.get("reuse_level") == task["reuse_level"] and r.get("toolchain") == task.get("toolchain") and isinstance(r.get("duration_hours"), (int, float)) and r["duration_hours"] >= 0]
    values = [float(r["duration_hours"]) for r in cohort]
    if len(values) < 5:
        return {"status": "INSUFFICIENT_COMPARABLE_SAMPLES", "sample_count": len(values), "minimum_required": 5, "used_for_adjustment": False, "forecast_error": "NOT_VERIFIED"}
    ordered = sorted(values)
    def q(p): return ordered[max(0, math.ceil(p * len(ordered)) - 1)]
    paired=[r for r in cohort if isinstance(r.get("forecast_hours"),(int,float)) and math.isfinite(r["forecast_hours"]) and r["forecast_hours"]>=0]
    errors=[float(r["duration_hours"])-float(r["forecast_hours"]) for r in paired]
    total_actual=sum(float(r["duration_hours"]) for r in paired); total_abs_error=sum(abs(e) for e in errors)
    historical_forecast_error={"sample_count":len(paired),"bias_hours":statistics.mean(errors) if errors else "NOT_VERIFIED","mean_absolute_error_hours":statistics.mean(abs(e) for e in errors) if errors else "NOT_VERIFIED","weighted_absolute_percentage_error":total_abs_error/total_actual if paired and total_actual else "NOT_VERIFIED"}
    return {"status": "CALIBRATED", "sample_count": len(values), "median_hours": statistics.median(values), "mean_hours": statistics.mean(values), "empirical_quantiles_nearest_rank": {"25_percent": q(.25), "75_percent": q(.75), "90_percent": q(.90)}, "population_stdev_hours": statistics.pstdev(values), "historical_forecast_error":historical_forecast_error, "quantile_method": "nearest_rank; descriptive empirical sample quantiles, not forecast confidence intervals", "used_for_adjustment": True, "adjustment_factor": statistics.median(values) / max(float(task["execution_hours"]["likely"]), 1e-12)}


def forecast(spec, historical_path=None):
    if not isinstance(spec, dict) or not spec.get("project_id") or not spec.get("project_scope") or not spec.get("scope_version"):
        raise ValueError("project_id, project_scope, and scope_version are required")
    tasks = spec.get("work_packages")
    by_id = _validate_tasks(tasks)
    order = _topological(by_id)
    records = _historical_records(historical_path)
    packages, aggregate_active, owner_effort, remediation = [], 0.0, 0.0, 0.0
    for task in tasks:
        raw = pert(**task["execution_hours"])
        cal = calibration(task, records)
        calibrated = raw * cal["adjustment_factor"] if cal.get("used_for_adjustment") else raw
        aggregate_active += calibrated
        owner_effort += pert(**task["owner_hours"])
        remediation += float(task.get("remediation_hours", 0))
        packages.append({"id": task["id"], "title": task.get("title", task["id"]), "task_type": task["task_type"], "complexity": task["complexity"], "reuse_level": task["reuse_level"], "scope_version": task["scope_version"], "dependencies": task.get("dependencies", []), "execution_hours": {"optimistic": task["execution_hours"]["optimistic"], "likely": task["execution_hours"]["likely"], "pessimistic": task["execution_hours"]["pessimistic"], "pert_expected_raw": raw, "pert_expected_calibrated": calibrated}, "owner_effort_hours_pert": pert(**task["owner_hours"]), "waiting_hours": task["waiting_hours"], "risk": task.get("risk", []), "historical_calibration": cal})
    schedules = {s: _schedule(by_id, order, s) for s in ("optimistic", "likely", "pessimistic")}
    expected = _schedule({**by_id, **{p["id"]: {**by_id[p["id"]], "execution_hours": {**by_id[p["id"]]["execution_hours"], "likely": p["execution_hours"]["pert_expected_calibrated"]}} for p in packages}}, order, "likely")
    contingency_pct = float(spec.get("contingency_percent", 0))
    if not math.isfinite(contingency_pct) or not 0 <= contingency_pct <= 100: raise ValueError("contingency_percent must be finite and between 0 and 100")
    hours_per_day = float(spec.get("calendar", {}).get("working_hours_per_day", 6))
    if not math.isfinite(hours_per_day) or hours_per_day <= 0: raise ValueError("working_hours_per_day must be finite and positive")
    days_per_week=spec.get("calendar",{}).get("working_days_per_week",5)
    if days_per_week != 5: raise ValueError("calendar currently supports a Monday-Friday, five-day work week")
    start = spec.get("calendar", {}).get("start_date")
    if start:
        datetime.strptime(start, "%Y-%m-%d")
    expected_calendar = expected["duration_hours"] * (1 + contingency_pct / 100)
    return {"schema_version": 1, "forecast_id": "forecast-" + uuid.uuid4().hex[:12], "created_at": datetime.now(timezone.utc).isoformat(), "project_id": spec["project_id"], "project_scope": spec.get("project_scope", ""), "scope_version": spec["scope_version"], "status": "ESTIMATED_NOT_MEASURED", "time_unit": "hours", "work_packages": packages, "schedule": {"optimistic": _schedule(by_id, order, "optimistic"), "likely": schedules["likely"], "pert_expected": expected, "pessimistic": schedules["pessimistic"], "critical_path": expected["critical_path"]}, "effort": {"aggregate_active_execution_hours_pert": aggregate_active, "owner_effort_hours_pert": owner_effort, "remediation_hours_estimated": remediation, "waiting_hours_are_separate": True}, "calendar": {"assumptions": spec.get("calendar", {}), "working_hours_per_day": hours_per_day, "expected_hours_with_explicit_contingency": expected_calendar, "expected_working_days": expected_calendar / hours_per_day, "start_date": start, "holiday_calendar": "not modeled", "completion_date": _completion(start, expected_calendar / hours_per_day) if start else "NOT_VERIFIED", "completion_range": {"optimistic_date": _completion(start, _schedule(by_id, order, "optimistic")["duration_hours"] / hours_per_day) if start else "NOT_VERIFIED", "expected_date": _completion(start, expected_calendar / hours_per_day) if start else "NOT_VERIFIED", "pessimistic_date": _completion(start, _schedule(by_id, order, "pessimistic")["duration_hours"] * (1 + contingency_pct / 100) / hours_per_day) if start else "NOT_VERIFIED", "interpretation": "planning range from scenario assumptions; not a statistical confidence interval"}}, "contingency_percent": contingency_pct, "historical_references": spec.get("historical_references", []), "reuse_assumptions": spec.get("reuse_assumptions", []), "material_risks": spec.get("material_risks", []), "confidence": spec.get("confidence", "LOW: expert-judgment PERT; comparable history is sparse"), "next_re_estimation_checkpoint": spec.get("next_re_estimation_checkpoint", "After the next verified work-package completion"), "scope_change_policy": "Scope changes require a separately versioned scope and rationale; the original forecast remains immutable.", "authorization_notice": "Estimation does not authorize execution."}


def _completion(start, days):
    date = datetime.strptime(start, "%Y-%m-%d").date()
    remaining = math.ceil(days)
    while remaining:
        date += timedelta(days=1)
        if date.weekday() < 5: remaining -= 1
    return date.isoformat()


def forecast_error(estimated, actual):
    if estimated == 0:
        return {"actual_to_estimated_ratio": "NOT_VERIFIED", "absolute_error_hours": abs(actual - estimated), "signed_error_hours": actual - estimated}
    return {"actual_to_estimated_ratio": actual / estimated, "absolute_error_hours": abs(actual - estimated), "signed_error_hours": actual - estimated}


def metrics(records):
    comparable = [r for r in records if r.get("quality") == "MEASURED" and isinstance(r.get("forecast_hours"), (int, float)) and isinstance(r.get("actual_hours"), (int, float))]
    if not comparable:
        return {k: "NOT_VERIFIED" for k in ("sample_count", "forecast_bias_hours", "mean_absolute_error_hours", "weighted_absolute_percentage_error", "actual_to_estimated_ratio", "forecast_interval_coverage", "remediation_time_ratio", "blocked_time_ratio", "first_pass_acceptance_rate")}
    errors = [r["actual_hours"] - r["forecast_hours"] for r in comparable]
    den = sum(abs(r["actual_hours"]) for r in comparable)
    fsum, asum = sum(r["forecast_hours"] for r in comparable), sum(r["actual_hours"] for r in comparable)
    def ratio(n, d): return n / d if d else "NOT_VERIFIED"
    interval_rows=[r for r in comparable if isinstance(r.get("pessimistic_hours"), (int,float)) and isinstance(r.get("optimistic_hours"), (int,float))]
    remediation_rows=[r for r in comparable if isinstance(r.get("remediation_hours"), (int,float))]
    blocked_rows=[r for r in comparable if isinstance(r.get("blocked_hours"), (int,float))]
    first_pass=[r for r in comparable if isinstance(r.get("first_pass_accepted"), bool)]
    return {"sample_count": len(comparable), "forecast_bias_hours": statistics.mean(errors), "mean_absolute_error_hours": statistics.mean(abs(x) for x in errors), "weighted_absolute_percentage_error": sum(abs(x) for x in errors) / den if den else "NOT_VERIFIED", "actual_to_estimated_ratio": asum / fsum if fsum else "NOT_VERIFIED", "forecast_interval_coverage": (sum(r["optimistic_hours"] <= r["actual_hours"] <= r["pessimistic_hours"] for r in interval_rows) / len(interval_rows)) if interval_rows else "NOT_VERIFIED", "remediation_time_ratio": ratio(sum(r["remediation_hours"] for r in remediation_rows), sum(r["actual_hours"] for r in remediation_rows)) if remediation_rows and sum(r["actual_hours"] for r in remediation_rows) else "NOT_VERIFIED", "blocked_time_ratio": ratio(sum(r["blocked_hours"] for r in blocked_rows), sum(r["actual_hours"] for r in blocked_rows)) if blocked_rows and sum(r["actual_hours"] for r in blocked_rows) else "NOT_VERIFIED", "first_pass_acceptance_rate": sum(r["first_pass_accepted"] for r in first_pass) / len(first_pass) if first_pass else "NOT_VERIFIED"}


def save_forecast(result):
    BASE.mkdir(parents=True, exist_ok=True)
    path = BASE / (result["forecast_id"] + ".json")
    if path.exists(): raise FileExistsError(path)
    atomic_json(path, result)
    return path


def history():
    BASE.mkdir(parents=True, exist_ok=True)
    return sorted(str(p) for p in BASE.glob("forecast-*.json"))


def forecast_path(forecast_id):
    import re
    if not isinstance(forecast_id,str) or not re.fullmatch(r"forecast-[a-f0-9]{12}",forecast_id):
        raise ValueError("invalid forecast_id")
    path=(BASE/(forecast_id+".json")).resolve()
    if not path.is_relative_to(BASE.resolve()): raise ValueError("forecast path escapes estimation state")
    return path


def record_actual(path, actual):
    forecast_path = Path(path)
    saved = load_json(forecast_path, None)
    if not saved: raise ValueError("forecast not found")
    if not isinstance(actual, dict) or actual.get("scope_version") != saved.get("scope_version"):
        raise ValueError("actuals must explicitly match the forecast scope_version")
    if "elapsed_execution_hours" in actual and (not isinstance(actual["elapsed_execution_hours"],(int,float)) or not math.isfinite(actual["elapsed_execution_hours"]) or actual["elapsed_execution_hours"]<0):
        raise ValueError("elapsed_execution_hours must be a finite non-negative number")
    if "remediation_cycles" in actual and (not isinstance(actual["remediation_cycles"],int) or actual["remediation_cycles"]<0):
        raise ValueError("remediation_cycles must be a non-negative integer")
    completed = actual.get("completed_task_ids")
    remaining = "NOT_VERIFIED"
    error = {"status":"NOT_VERIFIED","reason":"No scope-matched work-package actuals supplied"}
    if completed is not None:
        known_ids={t["id"] for t in saved.get("work_packages", [])}
        if not isinstance(completed, list) or any(not isinstance(x,str) or x not in known_ids for x in completed) or len(completed)!=len(set(completed)):
            raise ValueError("completed_task_ids must refer to forecast work packages")
        remaining_tasks = [t for t in saved.get("work_packages", []) if t["id"] not in set(completed)]
        remaining_ids={t["id"] for t in remaining_tasks}
        remaining_wbs={t["id"]:{"dependencies":[d for d in t.get("dependencies",[]) if d in remaining_ids],"execution_hours":{"optimistic":t["execution_hours"]["optimistic"],"likely":t["execution_hours"]["pert_expected_calibrated"],"pessimistic":t["execution_hours"]["pessimistic"]},"waiting_hours":t["waiting_hours"]} for t in remaining_tasks}
        remaining_path=_topological(remaining_wbs) if remaining_wbs else []
        remaining = {"uncompleted_work_packages": [t["id"] for t in remaining_tasks], "pert_expected_calendar_hours": _schedule(remaining_wbs,remaining_path,"likely")["duration_hours"] if remaining_wbs else 0, "remaining_estimate_source":"recomputed from preserved package estimates; completed dependencies removed", "revised_wbs_required_for_scope_change": True}
        wp_actuals=actual.get("work_package_actual_hours",{})
        if isinstance(wp_actuals,dict) and completed and set(completed).issubset(wp_actuals):
            for value in (wp_actuals[i] for i in completed):
                if not isinstance(value,(int,float)) or not math.isfinite(value) or value < 0:
                    raise ValueError("work-package actual hours must be finite non-negative numbers")
            forecast_by_id={t["id"]:t for t in saved["work_packages"]}
            est=sum(forecast_by_id[i]["execution_hours"]["pert_expected_calibrated"] for i in completed)
            observed=sum(float(wp_actuals[i]) for i in completed)
            error={"status":"MEASURED_SCOPE_MATCHED_CYCLE","compared_work_package_ids":completed,"forecast_active_hours":est,"actual_active_hours":observed,**forecast_error(est,observed)}
    revision = {"revision_id": "revision-" + uuid.uuid4().hex[:12], "recorded_at": datetime.now(timezone.utc).isoformat(), "forecast_id": saved["forecast_id"], "original_forecast_preserved": str(forecast_path), "scope_version": saved["scope_version"], "actuals": actual, "forecast_error": error, "remaining_estimate": remaining, "scope_change": actual.get("scope_change", False), "scope_change_rationale": actual.get("scope_change_rationale"), "forecast_revision_is_append_only": True}
    if revision["scope_change"] and (not revision["scope_change_rationale"] or not actual.get("new_scope_version") or actual.get("new_scope_version")==saved.get("scope_version")):
        raise ValueError("scope change requires a rationale and a distinct new_scope_version; create a separate forecast for that version")
    BASE.mkdir(parents=True, exist_ok=True)
    out = BASE / (revision["revision_id"] + ".json")
    atomic_json(out, revision)
    return out, revision

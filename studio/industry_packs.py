"""Safe declarative Industry Pack discovery and calculation helpers for HR-004."""
from __future__ import annotations

import csv
import json
import re
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from .core import ROOT, atomic_json

PROJECT = ROOT / "projects" / "sme-business-copilot"
PACK_ROOT = PROJECT / "industry-packs"
PACK_STATE = PROJECT / "state" / "hr004"
SUPPORTED_PACK_SCHEMA = 1
SAFE_OPERATIONS = {"COUNT", "SUM", "RATIO", "DIFFERENCE", "AVERAGE"}
SAFE_FILTERS = {"EQ", "IN", "GTE", "LTE"}
FORBIDDEN_KEYS = {"code", "script", "command", "shell", "sql", "exec", "python", "javascript"}


class PackValidationError(ValueError):
    pass


def _date(value: str | date) -> date:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise PackValidationError("invalid ISO date") from exc


def _decimal(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise PackValidationError(f"{field} must be a finite number")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise PackValidationError(f"{field} must be a finite number") from exc
    if not result.is_finite():
        raise PackValidationError(f"{field} must be a finite number")
    return result


def _walk_untrusted(value: Any, key: str = ""):
    if key.casefold() in FORBIDDEN_KEYS:
        raise PackValidationError(f"unsupported executable pack field: {key}")
    if isinstance(value, dict):
        for k, v in value.items():
            _walk_untrusted(v, str(k))
    elif isinstance(value, list):
        for item in value:
            _walk_untrusted(item)
    elif isinstance(value, str):
        if re.search(r"(?i)(https?://|file://|javascript:|\beval\s*\(|\bexec\s*\(|__import__|\bos\.system\s*\()", value):
            raise PackValidationError("external URLs and executable expressions are forbidden in packs")


class IndustryPackRegistry:
    def __init__(self, pack_root: Path = PACK_ROOT, project_root: Path = PROJECT):
        self.pack_root = Path(pack_root).resolve()
        self.project_root = Path(project_root).resolve()

    def _pack_dir(self, pack_id: str) -> Path:
        if not isinstance(pack_id, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", pack_id):
            raise PackValidationError("invalid pack identifier")
        path = (self.pack_root / pack_id).resolve()
        if not path.is_relative_to(self.pack_root):
            raise PackValidationError("pack path escapes the authorized pack root")
        return path

    def _manifest(self, pack_id: str) -> tuple[dict, Path]:
        directory = self._pack_dir(pack_id)
        manifest_path = directory / "pack.json"
        if not manifest_path.is_file() or manifest_path.stat().st_size > 256 * 1024:
            raise PackValidationError("pack manifest is missing or exceeds 256 KiB")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise PackValidationError("pack manifest is unreadable JSON") from exc
        self.validate_manifest(manifest, expected_pack_id=pack_id)
        return manifest, directory

    def validate_manifest(self, manifest: dict, expected_pack_id: str | None = None) -> dict:
        required = {"schema_version", "pack_id", "version", "workspace_id", "name", "industry", "classification",
                    "compatibility", "resources", "entities", "kpis", "rules", "dashboard", "suggested_questions", "approval_status"}
        if not isinstance(manifest, dict) or not required.issubset(manifest):
            raise PackValidationError("pack manifest lacks required fields")
        if manifest["schema_version"] != SUPPORTED_PACK_SCHEMA:
            raise PackValidationError("unsupported pack schema version")
        if expected_pack_id is not None and manifest["pack_id"] != expected_pack_id:
            raise PackValidationError("pack directory and manifest ID differ")
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", str(manifest["pack_id"])):
            raise PackValidationError("invalid pack ID")
        if not re.fullmatch(r"\d+\.\d+\.\d+", str(manifest["version"])):
            raise PackValidationError("pack version must use semantic versioning")
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", str(manifest["workspace_id"])):
            raise PackValidationError("invalid workspace ID")
        if manifest["classification"] != "SYNTHETIC_ONLY" or manifest["approval_status"] not in {"SYNTHETIC_APPROVED", "DRAFT"}:
            raise PackValidationError("only explicitly synthetic pack data is accepted")
        if not isinstance(manifest["compatibility"], dict) or manifest["compatibility"].get("external_enabled") is not False:
            raise PackValidationError("industry packs cannot enable external execution")
        _walk_untrusted(manifest)
        resources = manifest["resources"]
        if not isinstance(resources, dict):
            raise PackValidationError("pack resources must be an object")
        for key, raw_path in resources.items():
            if not isinstance(raw_path, str) or not raw_path or Path(raw_path).is_absolute() or ".." in Path(raw_path).parts:
                raise PackValidationError(f"unsafe pack resource path: {key}")
            resolved = (self.project_root / raw_path).resolve()
            if not resolved.is_relative_to(self.project_root):
                raise PackValidationError(f"pack resource escapes project root: {key}")
            if not resolved.exists():
                raise PackValidationError(f"pack resource is missing: {key}")
        if not isinstance(manifest["entities"], list) or not manifest["entities"]:
            raise PackValidationError("pack must declare canonical entities")
        if not isinstance(manifest["kpis"], list) or not manifest["kpis"]:
            raise PackValidationError("pack must declare KPI definitions")
        kpi_ids = set()
        for kpi in manifest["kpis"]:
            if not isinstance(kpi, dict) or not kpi.get("kpi_id"):
                raise PackValidationError("invalid KPI definition")
            if kpi["kpi_id"] in kpi_ids:
                raise PackValidationError("duplicate KPI ID in pack")
            kpi_ids.add(kpi["kpi_id"])
            if kpi.get("operation") not in SAFE_OPERATIONS:
                raise PackValidationError("KPI operation is not allowlisted")
            if kpi.get("zero_denominator", "ERROR") not in {"ERROR", "NULL", "ZERO"}:
                raise PackValidationError("invalid zero-denominator policy")
        for kpi in manifest["kpis"]:
            for reference in (kpi.get("numerator"), kpi.get("denominator")):
                if reference and reference not in kpi_ids:
                    raise PackValidationError("KPI references an unknown pack KPI")
            for condition in kpi.get("filters", []):
                if condition.get("operator") not in SAFE_FILTERS or not condition.get("field"):
                    raise PackValidationError("KPI filter is not allowlisted")
        rule_ids = {r.get("rule_id") for r in manifest["rules"] if isinstance(r, dict)}
        if len(rule_ids) != len(manifest["rules"]):
            raise PackValidationError("rule definitions must have unique IDs")
        dash = manifest["dashboard"]
        if not isinstance(dash, dict) or not isinstance(dash.get("kpi_ids"), list):
            raise PackValidationError("dashboard definition is malformed")
        if set(dash["kpi_ids"]) - kpi_ids:
            raise PackValidationError("dashboard references an unknown KPI")
        if not isinstance(manifest["suggested_questions"], list):
            raise PackValidationError("suggested questions must be an array")
        return {"status": "CURRENT_PASS", "pack_id": manifest["pack_id"], "version": manifest["version"],
                "workspace_id": manifest["workspace_id"], "kpi_count": len(kpi_ids), "rule_count": len(rule_ids),
                "resource_count": len(resources), "external_enabled": False}

    def list_packs(self) -> list[dict]:
        result = []
        if not self.pack_root.is_dir():
            return result
        for path in sorted(self.pack_root.iterdir()):
            if not path.is_dir():
                continue
            try:
                manifest, _ = self._manifest(path.name)
                validation = self.validate_manifest(manifest, expected_pack_id=path.name)
                result.append({"pack_id": manifest["pack_id"], "version": manifest["version"],
                               "name": manifest["name"], "industry": manifest["industry"],
                               "workspace_id": manifest["workspace_id"], "status": validation["status"],
                               "classification": manifest["classification"]})
            except PackValidationError as exc:
                result.append({"pack_id": path.name, "status": "INVALID", "reason": str(exc)})
        return result

    def get_pack(self, pack_id: str) -> dict:
        manifest, directory = self._manifest(pack_id)
        return {"manifest": manifest, "directory": directory}

    def initialize(self, pack_id: str) -> dict:
        manifest, _ = self._manifest(pack_id)
        workspace_id = manifest["workspace_id"]
        target = PACK_STATE / "workspaces" / f"{workspace_id}.json"
        if target.exists():
            prior = json.loads(target.read_text(encoding="utf-8"))
            if prior.get("pack_id") == pack_id:
                return {"status": "ALREADY_INITIALIZED", "workspace_id": workspace_id, "pack_id": pack_id,
                        "external_enabled": False}
            raise PackValidationError("workspace already belongs to a different pack; refusing overwrite")
        record = {"schema_version": 1, "workspace_id": workspace_id, "pack_id": pack_id,
                  "pack_version": manifest["version"], "classification": "SYNTHETIC_ONLY", "external_enabled": False}
        atomic_json(target, record)
        return {"status": "CURRENT_PASS", **record}


def _truth(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().casefold() in {"true", "1", "yes"}


def load_hospitality_rows(csv_path: Path, manifest: dict, *, max_bytes: int = 1024 * 1024) -> list[dict]:
    path = Path(csv_path).resolve()
    if path.stat().st_size > max_bytes:
        raise PackValidationError("reservation-night CSV exceeds 1 MiB")
    room_ids = set(manifest["room_ids"])
    required_columns = {"inventory_night_id", "room_id", "stay_date", "reservation_id", "booking_status",
                        "channel", "room_night_sold", "available_inventory", "room_revenue", "currency", "out_of_service"}
    eligible_statuses = set(manifest["hospitality_definitions"]["eligible_booking_statuses"])
    records, identifiers, per_date = [], set(), {}
    currencies = set()
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames or not required_columns.issubset(reader.fieldnames):
            raise PackValidationError("reservation-night CSV is missing required columns")
        for line, raw in enumerate(reader, start=2):
            key = raw.get("inventory_night_id", "").strip()
            room_id = raw.get("room_id", "").strip()
            if not key or key in identifiers:
                raise PackValidationError(f"row {line}: missing or duplicate inventory-night ID")
            identifiers.add(key)
            if room_id not in room_ids:
                raise PackValidationError(f"row {line}: unknown room identifier")
            try:
                stay = date.fromisoformat(raw["stay_date"])
            except ValueError as exc:
                raise PackValidationError(f"row {line}: invalid stay date") from exc
            status = raw["booking_status"].strip().upper()
            if status not in eligible_statuses | {"CANCELLED", "NO_SHOW", "UNSOLD"}:
                raise PackValidationError(f"row {line}: unsupported booking status")
            available, sold, out = _truth(raw["available_inventory"]), _truth(raw["room_night_sold"]), _truth(raw["out_of_service"])
            if out and (available or sold):
                raise PackValidationError(f"row {line}: out-of-service inventory cannot be available or sold")
            if status in {"CANCELLED", "NO_SHOW", "UNSOLD"} and sold:
                raise PackValidationError(f"row {line}: cancelled, no-show, or unsold nights cannot count as sold")
            if sold and status not in eligible_statuses:
                raise PackValidationError(f"row {line}: sold night has an ineligible booking status")
            amount = _decimal(raw["room_revenue"], "room_revenue")
            if amount < 0 or (not sold and amount != 0):
                raise PackValidationError(f"row {line}: revenue must be nonnegative and attached to a sold night")
            currency = raw["currency"].strip().upper()
            expected_currency = str(manifest.get("currency", "")).strip().upper()
            if not currency or not re.fullmatch(r"[A-Z]{3}", currency) or currency != expected_currency:
                raise PackValidationError(f"row {line}: currency must be a valid three-letter code matching the workspace currency")
            currencies.add(currency)
            if len(currencies) > 1:
                raise PackValidationError("mixed currencies cannot be aggregated")
            per_date.setdefault(stay, {"available": 0, "sold": 0})
            per_date[stay]["available"] += int(available)
            per_date[stay]["sold"] += int(sold)
            records.append({"inventory_night_id": key, "room_id": room_id, "stay_date": stay,
                            "reservation_id": raw["reservation_id"].strip() or None, "booking_status": status,
                            "channel": raw["channel"].strip(), "room_night_sold": sold,
                            "available_inventory": available, "room_revenue": amount,
                            "currency": currency, "out_of_service": out})
    if not records:
        raise PackValidationError("CSV contains no reservation-night records")
    for stay, counts in per_date.items():
        if counts["sold"] > counts["available"]:
            raise PackValidationError(f"overbooking detected for {stay.isoformat()}")
    return records


def calculate_pack_kpi(pack: dict, records: list[dict], kpi_id: str, *, period_start: str, period_end: str) -> dict:
    manifest = pack["manifest"]
    definitions = {item["kpi_id"]: item for item in manifest["kpis"]}
    if kpi_id not in definitions:
        raise PackValidationError("KPI is not defined by the selected Industry Pack")
    start, end = _date(period_start), _date(period_end)
    if end < start:
        raise PackValidationError("reporting period end precedes start")
    scoped = [r for r in records if start <= r["stay_date"] <= end]
    cache: dict[str, Decimal] = {}
    eligible_counts: dict[str, int] = {}

    def execute(identifier: str, stack: tuple[str, ...] = ()) -> Decimal:
        if identifier in cache:
            return cache[identifier]
        if identifier in stack:
            raise PackValidationError("cyclic pack KPI reference")
        definition = definitions[identifier]
        operation = definition["operation"]
        if operation in {"RATIO", "DIFFERENCE"}:
            top = execute(definition["numerator"], stack + (identifier,))
            bottom = execute(definition["denominator"], stack + (identifier,))
            eligible_counts[identifier] = min(eligible_counts.get(definition["numerator"], len(scoped)),
                                              eligible_counts.get(definition["denominator"], len(scoped)))
            if operation == "DIFFERENCE":
                value = top - bottom
            elif bottom == 0:
                policy = definition.get("zero_denominator", "ERROR")
                if policy == "ERROR":
                    raise PackValidationError("zero denominator; KPI calculation refused")
                value = Decimal(0) if policy == "ZERO" else Decimal("NaN")
            else:
                value = top / bottom * Decimal(str(definition.get("multiplier", 1)))
            cache[identifier] = value
            return value
        selected = []
        for row in scoped:
            include = True
            for condition in definition.get("filters", []):
                actual, expected, operator = row.get(condition["field"]), condition.get("value"), condition["operator"]
                if operator == "EQ": include &= actual == expected
                elif operator == "IN": include &= actual in condition["values"]
                elif operator == "GTE": include &= actual >= _decimal(expected, "filter value")
                elif operator == "LTE": include &= actual <= _decimal(expected, "filter value")
                else: raise PackValidationError("unsupported KPI filter operator")
            if include:
                selected.append(row)
        if operation == "COUNT":
            value = Decimal(len(selected))
        elif operation == "SUM":
            value = sum((_decimal(row.get(definition["measure"]), definition["measure"]) for row in selected), Decimal(0))
        elif operation == "AVERAGE":
            if not selected:
                raise PackValidationError("average has no eligible records")
            value = sum((_decimal(row.get(definition["measure"]), definition["measure"]) for row in selected), Decimal(0)) / Decimal(len(selected))
        else:
            raise PackValidationError("unsupported pack calculation operation")
        eligible_counts[identifier] = len(selected)
        cache[identifier] = value
        return value

    definition = definitions[kpi_id]
    value = execute(kpi_id)
    if not value.is_finite():
        return {"status": "INSUFFICIENT_DATA", "kpi_id": kpi_id, "workspace_id": manifest["workspace_id"],
                "value": None, "unit": definition["unit"], "reporting_period": {"start": start.isoformat(), "end": end.isoformat()},
                "included_record_count": len(scoped), "eligible_record_count": eligible_counts.get(kpi_id, 0),
                "record_count_semantics": "period-scoped reservation-night source rows; KPI filters are represented in the calculation trace",
                "currency": None, "trace": {"operation": definition["operation"], "zero_denominator": definition.get("zero_denominator"), "eligible_record_count": eligible_counts.get(kpi_id, 0)}}
    value = value.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    return {"status": "CURRENT_PASS", "kpi_id": kpi_id, "version": definition["version"],
            "workspace_id": manifest["workspace_id"], "value_decimal": format(value, "f"),
            "value": float(value), "unit": definition["unit"],
            "currency": manifest.get("currency"), "reporting_period": {"start": start.isoformat(), "end": end.isoformat()},
            "included_record_count": len(scoped), "eligible_record_count": eligible_counts.get(kpi_id, len(scoped)),
            "record_count_semantics": "period-scoped reservation-night source rows; KPI filters are represented in the calculation trace",
            "data_grain": "room × stay_date",
            "provenance": {"pack_id": manifest["pack_id"], "pack_version": manifest["version"],
                           "data_source": manifest["resources"].get("synthetic_data")},
            "trace": {"operation": definition["operation"], "numerator": definition.get("numerator"),
                      "denominator": definition.get("denominator"), "multiplier": definition.get("multiplier", 1),
                      "filters": definition.get("filters", []), "eligible_record_count": eligible_counts.get(kpi_id, len(scoped)),
                      "component_eligible_record_counts": {ref: eligible_counts.get(ref, 0) for ref in (definition.get("numerator"), definition.get("denominator")) if ref},
                      "arbitrary_code_executed": False}}

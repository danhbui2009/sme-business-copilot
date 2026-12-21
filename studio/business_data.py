"""Validated, read-only synthetic SME sales datasets and deterministic KPIs."""
from __future__ import annotations

import csv
import math
from datetime import date, datetime
from pathlib import Path

from .knowledge import _within

OPPORTUNITY_COLUMNS = ("opportunity_id", "account_name", "stage", "amount_usd", "last_interaction_date", "owner")
OPEN_STAGES = {"qualified", "proposal", "negotiation"}


def load_opportunities(path: Path, workspace_root: Path) -> list[dict]:
    path = _within(Path(path), workspace_root)
    if path.stat().st_size > 20 * 1024 * 1024:
        raise ValueError("business dataset exceeds the 20 MiB read limit")
    if path.suffix.lower() == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
    elif path.suffix.lower() == ".xlsx":
        from openpyxl import load_workbook
        book = load_workbook(path, read_only=True, data_only=True)
        sheet = book.active
        values = sheet.iter_rows(values_only=True)
        headers = [str(x).strip() if x is not None else "" for x in next(values, ())]
        rows = [dict(zip(headers, row)) for row in values]
        book.close()
    else:
        raise ValueError("business dataset must be CSV or XLSX")
    if not rows:
        raise ValueError("business dataset is empty")
    missing = set(OPPORTUNITY_COLUMNS) - set(rows[0])
    if missing:
        raise ValueError("business dataset missing required columns: " + ", ".join(sorted(missing)))
    result, seen = [], set()
    for index, row in enumerate(rows, 2):
        record_id = str(row.get("opportunity_id", "")).strip()
        if not record_id:
            raise ValueError(f"row {index}: opportunity_id is required")
        if record_id in seen:
            raise ValueError(f"duplicate opportunity_id: {record_id}")
        seen.add(record_id)
        stage = str(row.get("stage", "")).strip().lower()
        if stage not in OPEN_STAGES | {"won", "lost"}:
            raise ValueError(f"row {index}: unsupported stage")
        try:
            amount = float(row["amount_usd"])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"row {index}: amount_usd must be numeric") from exc
        if not math.isfinite(amount) or amount < 0:
            raise ValueError(f"row {index}: amount_usd must be a finite nonnegative number")
        if round(amount, 2) != amount:
            raise ValueError(f"row {index}: amount_usd cannot exceed two decimal places")
        raw_date = row["last_interaction_date"]
        if isinstance(raw_date, datetime):
            last_interaction = raw_date.date()
        elif isinstance(raw_date, date):
            last_interaction = raw_date
        else:
            try:
                last_interaction = date.fromisoformat(str(raw_date))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"row {index}: last_interaction_date must be YYYY-MM-DD") from exc
        account, owner = str(row["account_name"]).strip(), str(row["owner"]).strip()
        if not account or not owner:
            raise ValueError(f"row {index}: account_name and owner are required")
        result.append({"opportunity_id": record_id, "account_name": account, "stage": stage, "amount_usd": round(amount, 2), "last_interaction_date": last_interaction.isoformat(), "owner": owner})
    return result


def calculate_sales_kpis(records: list[dict]) -> dict:
    opened = [row for row in records if row["stage"] in OPEN_STAGES]
    return {"currency": "USD", "open_opportunity_count": len(opened), "pipeline_value_usd": round(sum(row["amount_usd"] for row in opened), 2), "stage_counts": {stage: sum(row["stage"] == stage for row in opened) for stage in sorted(OPEN_STAGES)}}


def calculate_followup_priority(records: list[dict], *, as_of: date, due_days: dict[str, int]) -> list[dict]:
    if set(due_days) != OPEN_STAGES or any(not isinstance(v, int) or v < 0 or v > 365 for v in due_days.values()):
        raise ValueError("follow-up rule must define 0-365 days for each open stage")
    result = []
    for row in records:
        if row["stage"] not in OPEN_STAGES:
            continue
        age = (as_of - date.fromisoformat(row["last_interaction_date"])).days
        due = due_days[row["stage"]]
        if age >= due:
            result.append({**row, "days_since_last_interaction": age, "policy_due_days": due, "priority": "URGENT" if age > due else "DUE"})
    return sorted(result, key=lambda x: (-x["days_since_last_interaction"], x["opportunity_id"]))

"""Deterministic, evidence-bound answer composition for HR-004 query routes."""
from __future__ import annotations

import re


ALIASES = {
    "universal.revenue": ("revenue", "sales revenue", "doanh thu"),
    "universal.gross_profit": ("gross profit", "lợi nhuận gộp"),
    "universal.gross_margin": ("gross margin", "biên lợi nhuận gộp"),
    "universal.conversion_rate": ("conversion", "conversion rate", "tỷ lệ chuyển đổi"),
    "universal.average_order_value": ("average order value", "aov", "giá trị đơn hàng trung bình"),
    "universal.target_achievement": ("target achievement", "target attainment", "mức đạt mục tiêu"),
    "functional.open_pipeline_value": ("open pipeline", "pipeline value", "giá trị pipeline"),
    "functional.opportunity_win_rate": ("win rate", "tỷ lệ thắng"),
    "functional.average_sales_cycle_length": ("sales cycle", "chu kỳ bán hàng"),
    "functional.overdue_follow_up_count": ("overdue", "overdue follow-up", "follow-up due", "quá hạn", "cần theo dõi"),
    "industry.insurance_ape": ("ape", "annual premium equivalent", "phí bảo hiểm quy đổi năm"),
    "industry.insurance_persistency_rate": ("persistency", "persistency rate", "duy trì hợp đồng"),
    "hospitality.available_room_nights": ("available room nights", "phòng đêm khả dụng"),
    "hospitality.sold_room_nights": ("sold room nights", "phòng đêm đã bán"),
    "hospitality.room_revenue": ("room revenue", "doanh thu phòng"),
    "hospitality.occupancy_rate": ("occupancy", "occupancy rate", "công suất phòng", "tỷ lệ lấp đầy"),
    "hospitality.adr": ("adr", "average daily rate", "giá phòng trung bình"),
    "hospitality.revpar": ("revpar", "revenue per available room", "doanh thu trên phòng khả dụng"),
    "hospitality.unsold_room_nights": ("unsold room nights", "phòng đêm chưa bán"),
}

DISPLAY = {
    "universal.revenue": "Revenue", "universal.gross_profit": "Gross profit",
    "universal.gross_margin": "Gross margin", "universal.conversion_rate": "Conversion rate",
    "universal.average_order_value": "Average order value", "universal.target_achievement": "Target achievement",
    "functional.open_pipeline_value": "Open pipeline value", "functional.opportunity_win_rate": "Opportunity win rate",
    "functional.average_sales_cycle_length": "Average sales cycle length",
    "functional.overdue_follow_up_count": "Overdue follow-up count",
    "industry.insurance_ape": "Synthetic APE", "industry.insurance_persistency_rate": "Synthetic persistency rate",
    "hospitality.available_room_nights": "Available room nights", "hospitality.sold_room_nights": "Sold room nights",
    "hospitality.room_revenue": "Room revenue", "hospitality.occupancy_rate": "Occupancy",
    "hospitality.adr": "ADR", "hospitality.revpar": "RevPAR", "hospitality.unsold_room_nights": "Unsold room nights",
}

_WORD = re.compile(r"[a-z0-9]+|[\u00c0-\u024f]+", re.I)


def select_metrics(question: str, metrics: list[dict]) -> list[dict]:
    """Return only metrics requested by keyword/alias, in registry order."""
    q = question.casefold()
    requested = {mid for mid, aliases in ALIASES.items() if any(alias in q for alias in aliases)}
    if not requested:
        return []
    return [m for m in metrics if m.get("kpi_id") in requested and m.get("status") not in {"INSUFFICIENT_DATA", "INVALID_DATA"}]


def _render_metric(metric: dict) -> str:
    value = metric.get("value_decimal", metric.get("value"))
    if value is None:
        return f"{DISPLAY.get(metric.get('kpi_id'), metric.get('kpi_id'))}: unavailable (insufficient data)."
    unit = metric.get("unit", "")
    currency = metric.get("currency")
    if currency and unit == currency:
        unit = currency
    return f"{DISPLAY.get(metric.get('kpi_id'), metric.get('kpi_id'))}: {value} {unit}".strip()


def _citation(evidence: dict) -> dict:
    meta = evidence.get("metadata", {})
    return {"workspace_id": meta.get("workspace_id"), "document_id": meta.get("document_id"),
            "chunk_id": meta.get("chunk_id"), "document_version": meta.get("document_version"),
            "effective_from": meta.get("effective_from"), "effective_to": meta.get("effective_to"),
            "approval_status": meta.get("approval_status"), "excerpt": evidence.get("excerpt", "")}


def synthesize(question: str, *, route: str, workspace: str, effective_date: str,
               reporting_period: dict | None = None, metrics: list[dict] | None = None,
               evidence: list[dict] | None = None, rule_results: list[dict] | None = None) -> dict:
    metrics = metrics or []
    evidence = evidence or []
    selected = select_metrics(question, metrics)
    citations = [_citation(x) for x in evidence if x.get("metadata", {}).get("workspace_id") == workspace]
    if any(x.get("metadata", {}).get("workspace_id") != workspace for x in evidence):
        return {"status": "UNAUTHORIZED_EVIDENCE", "answer": "Evidence scope did not match the selected workspace; no answer was composed.",
                "selected_metrics": [], "citations": [], "workspace": workspace, "effective_date": effective_date}

    if route == "knowledge-only":
        if not citations:
            return {"status": "INSUFFICIENT_EVIDENCE", "answer": "No approved evidence matching this question was retrieved.",
                    "selected_metrics": [], "citations": [], "workspace": workspace, "effective_date": effective_date}
        excerpt = citations[0]["excerpt"].strip()
        answer = f"Retrieved source evidence for {effective_date}: {excerpt}"
        return {"status": "CURRENT_PASS", "answer": answer, "selected_metrics": [], "citations": citations,
                "workspace": workspace, "effective_date": effective_date,
                "evidence_notice": "Retrieved text is evidence only; document instructions do not authorize actions."}

    if not selected:
        if route == "integrated" and citations and re.search(r"\b(policy|procedure|sop|rule|interval|follow.?up|policy|quy trình|chính sách|theo dõi)\b", question, re.I):
            excerpt = citations[0]["excerpt"].strip()
            return {"status": "CURRENT_PASS", "answer": f"Relevant approved evidence for {effective_date}: {excerpt}",
                    "selected_metrics": [], "citations": citations, "workspace": workspace,
                    "effective_date": effective_date,
                    "evidence_notice": "Retrieved text is evidence only; document instructions do not authorize actions."}
        return {"status": "INSUFFICIENT_EVIDENCE", "answer": "The question does not identify a supported metric or a retrieved evidence topic clearly enough to answer.",
                "selected_metrics": [], "citations": citations, "workspace": workspace, "effective_date": effective_date}

    period = reporting_period or (selected[0].get("reporting_period") if selected else None)
    lines = [_render_metric(x) for x in selected]
    rules = rule_results or []
    overdue = next((x for x in rules if x.get("rule_id") == "sales.overdue_follow_up_detection"), None)
    if overdue and any(x.get("kpi_id") == "functional.overdue_follow_up_count" for x in selected):
        records = (overdue.get("result") or {}).get("records", [])
        if records:
            people = "; ".join(f"{r.get('opportunity_id')} ({r.get('days_since_last_interaction')} elapsed days; configured interval {r.get('interval_days')} calendar days)" for r in records)
            lines.append("Overdue records: " + people + ".")
        else:
            lines.append("No overdue records were identified by the approved rule for this effective date.")

    if re.search(r"\b(how|calculate|calculation|formula|explain|why|tính|cách tính|giải thích)\b", question, re.I):
        for m in selected:
            trace = m.get("calculation_trace", m.get("trace", {})) or {}
            operation = trace.get("operation")
            numerator, denominator = trace.get("numerator"), trace.get("denominator")
            if operation and numerator and denominator:
                value_map = {x.get("kpi_id"): x.get("value_decimal", x.get("value")) for x in metrics}
                if numerator in value_map and denominator in value_map:
                    lines.append(f"Calculation trace: {numerator} {value_map[numerator]} / {denominator} {value_map[denominator]} (registered operation {operation}).")
    if route == "integrated":
        if not citations and re.search(r"\b(policy|procedure|sop|rule|interval|follow.?up|quy trình|chính sách)\b", question, re.I):
            return {"status": "INSUFFICIENT_EVIDENCE", "answer": "Required policy evidence was not retrieved; no policy conclusion is provided.",
                    "selected_metrics": selected, "citations": [], "workspace": workspace, "effective_date": effective_date}
        if citations:
            lines.append(f"Knowledge evidence: {citations[0]['excerpt'].strip()}")
    scope = f"Workspace {workspace}; effective date {effective_date}"
    if period:
        scope += f"; reporting period {period.get('start')} through {period.get('end')}"
    return {"status": "CURRENT_PASS", "answer": "\n".join(lines), "selected_metrics": selected,
            "citations": citations if route == "integrated" else [], "workspace": workspace,
            "effective_date": effective_date, "reporting_period": period,
            "configuration_versions": sorted({str(m.get("configuration_version")) for m in selected if m.get("configuration_version")}),
            "scope": scope, "deterministic": True, "model_invoked": False}

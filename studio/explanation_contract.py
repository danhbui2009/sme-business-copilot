"""Shared fail-closed validation for short, grounded model explanations."""
from __future__ import annotations

import json
import re
from typing import Any


class ExplanationContractError(ValueError):
    """A generated explanation did not satisfy the local output contract."""


_UNSUPPORTED_INTERPRETATION = re.compile(
    r"\b(?:prove\w*|suggest\w*|cause\w*|improv\w*|recommend\w*|should|could|might|likely|"
    r"success(?:ful|fully)?|effectiveness|strategy|strategies|risk|demand|profitability|"
    r"higher|lower|increase\w*|decrease\w*)\b", re.I,
)
_UNSUPPORTED_ACTION = re.compile(r"\b(?:send|emailed|updated|deleted|changed|will increase|will decrease)\b", re.I)
_UNSUPPORTED_NUMERIC = re.compile(r"\d|\b(?:USD|EUR|CAD|VND|dollars?)\b", re.I)
_REQUIRED_KEYS = {"explanation", "referenced_fact_ids", "referenced_evidence_ids"}


def parse_and_validate_explanation(
    raw: str,
    *,
    allowed_fact_ids: set[str],
    allowed_evidence_ids: set[str],
    specific_terms: set[str],
    required_terms: set[str] | None = None,
    min_words: int = 6,
    max_words: int = 28,
    evidence_support: dict[str, set[str]] | None = None,
    required_fact_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Parse the strict three-field schema and reject unsupported interpretation.

    Fact/evidence identifiers are reference-integrity checks; they do not establish
    semantic support by themselves. The validator also refuses numerical,
    causal, performance, predictive, or prescriptive claims because this output
    channel is limited to explaining the supplied definition/scope.
    """
    try:
        candidate = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ExplanationContractError("invalid_json") from exc
    if not isinstance(candidate, dict) or set(candidate) != _REQUIRED_KEYS:
        raise ExplanationContractError("schema_mismatch")
    explanation = candidate.get("explanation")
    fact_ids = candidate.get("referenced_fact_ids")
    evidence_ids = candidate.get("referenced_evidence_ids")
    if not isinstance(explanation, str) or not min_words <= len(explanation.split()) <= max_words:
        raise ExplanationContractError("explanation_word_count_out_of_range")
    if not isinstance(fact_ids, list) or not fact_ids or any(not isinstance(x, str) for x in fact_ids):
        raise ExplanationContractError("missing_or_invalid_fact_references")
    if set(fact_ids) - allowed_fact_ids:
        raise ExplanationContractError("unknown_fact_reference")
    if not isinstance(evidence_ids, list) or not evidence_ids or any(not isinstance(x, str) for x in evidence_ids):
        raise ExplanationContractError("missing_or_invalid_evidence_references")
    if set(evidence_ids) - allowed_evidence_ids:
        raise ExplanationContractError("unknown_evidence_reference")
    if required_fact_ids and not required_fact_ids.issubset(set(fact_ids)):
        raise ExplanationContractError("missing_required_fact_reference")
    if evidence_support is not None:
        for evidence_id in evidence_ids:
            supported_facts = evidence_support.get(evidence_id, set())
            if not supported_facts.intersection(fact_ids):
                raise ExplanationContractError("citation_does_not_support_referenced_claim")
        for fact_id in (required_fact_ids or set()):
            if not any(fact_id in evidence_support.get(evidence_id, set()) for evidence_id in evidence_ids):
                raise ExplanationContractError("required_claim_lacks_supporting_citation")
    if _UNSUPPORTED_NUMERIC.search(explanation):
        raise ExplanationContractError("unsupported_numerical_claim")
    if _UNSUPPORTED_ACTION.search(explanation):
        raise ExplanationContractError("unsupported_action_or_change_claim")
    if _UNSUPPORTED_INTERPRETATION.search(explanation):
        raise ExplanationContractError("unsupported_performance_causal_or_prescriptive_claim")
    terms = set(re.findall(r"[a-z]{4,}", explanation.casefold()))
    if not specific_terms.intersection(terms):
        raise ExplanationContractError("generic_or_non_specific_explanation")
    missing_scope = {term for term in (required_terms or set())
                     if not any(word.startswith(term) for word in terms)}
    if missing_scope:
        raise ExplanationContractError("missing_formula_scope_terms")
    return candidate


def explanation_length_instruction(max_words: int) -> str:
    if not isinstance(max_words, int) or max_words < 6:
        raise ValueError("explanation maximum must be an integer of at least six words")
    return f"The explanation must be one sentence of 6 to {max_words} words."

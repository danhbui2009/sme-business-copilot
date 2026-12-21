"""Fail-closed, locally testable scoped read-only preflight authorization.

This module contains no network transport. A production adapter is deliberately
not registered; the only adapter shipped here is an explicitly synthetic mock.
"""
from __future__ import annotations

import json
import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

from .core import ROOT, atomic_json, get_project, list_projects
from .approval import ApprovalVerificationError, create_authorization_request, load_signed_approval
from .read_only_adapter import AdapterError, OPERATION_RESOURCE_TYPES, _DISPATCH_TOKEN

CAPABILITY = "READ_ONLY_PREFLIGHT"
POLICY_VERSION = "paips-governance-1"
GRANT_SCHEMA = 1
GRANTS_PATH = ROOT / "projects" / "authorization-grants.json"
AUDIT_PATH = ROOT / "reports" / "read-only-preflight-audit.json"
PRIVATE_TARGETS_PATH = ROOT / "configuration" / "private-preflight-targets.json"
PRIVATE_APPROVALS_PATH = ROOT / "configuration" / "private-preflight-approvals.json"

# Each ID is bound to one reviewed adapter method and a fixed read category.
OPERATIONS = {
    "workbook.metadata": ("read_workbook_metadata", "workbook_metadata"),
    "workbook.ownership": ("read_workbook_ownership", "ownership_metadata"),
    "workbook.sharing": ("read_workbook_sharing", "sharing_metadata"),
    "script.metadata": ("read_script_metadata", "script_metadata"),
    "deployment.metadata": ("read_deployment_metadata", "deployment_metadata"),
    "deployment.version": ("read_deployment_version", "deployment_version"),
    "script.current_source": ("read_current_script_source", "current_script_source"),
    "script.deployed_source": ("read_deployed_script_source", "deployed_script_source"),
    "workbook.schema": ("read_workbook_schema", "workbook_schema"),
    "workbook.synthetic_evidence": ("read_minimum_synthetic_evidence", "synthetic_evidence"),
}
READ_ONLY_DISPATCH_METHODS = frozenset(value[0] for value in OPERATIONS.values())
READ_ONLY_CATEGORIES = frozenset(value[1] for value in OPERATIONS.values())
GRANT_FIELDS = {
    "schema_version", "authorization_id", "project_id", "capability", "target_resource_ids",
    "authorized_actor_id", "permitted_operation_ids", "approval_reference", "issued_at",
    "expires_at", "revoked", "execution_scope", "policy_version",
}
REQUEST_FIELDS = {"project_id", "target_resource_id", "operation_id"}


class AuthorizationDenied(PermissionError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _utc(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("timestamp must be an ISO-8601 string")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("timestamp is malformed") from exc
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


def _identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or value.strip() != value:
        raise ValueError(f"{label} must be a non-empty exact string")
    if value == "*" or "*" in value or re.search(r"\b(any|all|wildcard)\b", value, re.I):
        raise ValueError(f"{label} cannot be a wildcard")
    if len(value) > 256 or any(ord(c) < 32 for c in value):
        raise ValueError(f"{label} is invalid")
    return value


def validate_grant(grant: Any, *, now: datetime | None = None) -> dict[str, Any]:
    if not isinstance(grant, dict) or set(grant) != GRANT_FIELDS:
        raise ValueError("grant is incomplete or contains unsupported fields")
    if grant["schema_version"] != GRANT_SCHEMA or grant["capability"] != CAPABILITY:
        raise ValueError("grant schema or capability is unsupported")
    for key in ("authorization_id", "project_id", "authorized_actor_id", "approval_reference", "execution_scope", "policy_version"):
        _identifier(grant[key], key)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{1,127}", grant["authorization_id"]):
        raise ValueError("authorization_id must be a safe reference")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}", grant["project_id"]):
        raise ValueError("grant project_id must be a lowercase slug")
    targets = grant["target_resource_ids"]
    operations = grant["permitted_operation_ids"]
    if not isinstance(targets, list) or not targets:
        raise ValueError("grant must contain exact target resource IDs")
    if len(set(targets)) != len(targets):
        raise ValueError("grant target list contains duplicates")
    for target in targets:
        _identifier(target, "target_resource_id")
    if not isinstance(operations, list) or not operations or len(set(operations)) != len(operations):
        raise ValueError("grant must contain a unique operation allowlist")
    if any(operation not in OPERATIONS for operation in operations):
        raise ValueError("grant contains an unreviewed operation")
    if grant["execution_scope"] != "PREFLIGHT_ONLY" or grant["policy_version"] != POLICY_VERSION:
        raise ValueError("grant execution scope or policy version is unsupported")
    if not isinstance(grant["revoked"], bool):
        raise ValueError("grant revocation status must be boolean")
    issued, expires = _utc(grant["issued_at"]), _utc(grant["expires_at"])
    current = now or datetime.now(timezone.utc)
    if expires <= issued:
        raise ValueError("grant expiration must follow issue time")
    if current < issued:
        raise ValueError("grant is not yet valid")
    if current >= expires:
        raise ValueError("grant has expired")
    if grant["revoked"]:
        raise ValueError("grant has been revoked")
    return grant


def load_grants(path: Path = GRANTS_PATH) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict) or set(data) != {"schema_version", "grants"} or data["schema_version"] != GRANT_SCHEMA or not isinstance(data["grants"], list):
        raise ValueError("authorization grant store is malformed")
    result: dict[str, dict[str, Any]] = {}
    for item in data["grants"]:
        if not isinstance(item, dict):
            raise ValueError("authorization grant store contains a malformed record")
        # Expiry and revocation are checked at dispatch, not by listing the store.
        if set(item) != GRANT_FIELDS:
            raise ValueError("authorization grant store contains an incomplete record")
        auth_id = _identifier(item.get("authorization_id"), "authorization_id")
        if auth_id in result:
            raise ValueError("authorization grant store contains duplicate IDs")
        result[auth_id] = item
    return result


def persist_grant(grant: Any, path: Path = GRANTS_PATH) -> None:
    """Persist a structurally valid record; approval still must be trusted at dispatch."""
    validate_grant(grant)
    # Persistence does not activate authority. Enforced approval is independently resolved.
    grants = load_grants(path)
    auth_id = _identifier(grant["authorization_id"], "authorization_id")
    if auth_id in grants:
        raise ValueError("authorization ID already exists")
    records = list(grants.values()) + [grant]
    atomic_json(path, {"schema_version": GRANT_SCHEMA, "grants": records})


@dataclass(frozen=True)
class ActorEvidence:
    actor_id: str
    verified: bool
    credential_context_id: str | None = None
    source: str = "UNVERIFIED"


class ReadOnlyAdapter:
    """Adapter boundary. Live implementations must authenticate actor and hard-code reads."""
    def establish_actor(self) -> ActorEvidence | None:
        return None


class SyntheticMockAdapter(ReadOnlyAdapter):
    """Test-only adapter with synthetic IDs/data; performs no network requests."""
    def __init__(self, actor_id: str, results: Mapping[str, Any] | None = None):
        self._actor_id = actor_id
        self.results = dict(results or {})
        self.calls: list[tuple[str, str]] = []

    def establish_actor(self) -> ActorEvidence:
        return ActorEvidence(self._actor_id, True, f"synthetic:{id(self)}", "SYNTHETIC_TEST")

    def _dispatch_read(self, operation_id, target_id, target, *, permit, expected_permit, before_transport, actor_evidence):
        if permit is not expected_permit or permit is not _DISPATCH_TOKEN:
            raise PermissionError("adapter dispatch requires authorization enforcement")
        if target.get("resource_id") != target_id or actor_evidence.credential_context_id != self.establish_actor().credential_context_id:
            raise PermissionError("mock target or actor context mismatch")
        before_transport()
        self.calls.append((operation_id, target_id))
        return self.results.get(operation_id, {"synthetic": True, "operation_id": operation_id})

# Extend only by a reviewed adapter implementation and code change. No live adapter
# is registered in this release. Values distinguish mock evidence from live reads.
REVIEWED_ADAPTERS = MappingProxyType({SyntheticMockAdapter: "MOCK"})


def _approval_matches(reference: str, grant: dict[str, Any], approvals_path: Path):
    if grant.get("approval_reference") != reference:
        raise AuthorizationDenied("approval_reference_scope_mismatch")
    try:
        return load_signed_approval(reference, grant, approvals_path)
    except ApprovalVerificationError as exc:
        raise AuthorizationDenied(exc.reason) from exc


def load_active_policy() -> dict[str, Any]:
    path = ROOT / "configuration" / "studio.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("external_enabled") is not False:
        raise ValueError("active governance policy is invalid")
    return {"external_enabled": False,
            "capabilities": data.get("capabilities", {}),
            "private_data_read_exception": data.get("private_data_read_exception", False),
            "policy_version": data.get("read_only_policy_version", POLICY_VERSION)}


def _resolve_target(target_id: str, project_id: str) -> dict[str, Any] | None:
    try:
        data = json.loads(PRIVATE_TARGETS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("schema_version") != 1 or not isinstance(data.get("targets"), list):
        return None
    rows = [x for x in data["targets"] if isinstance(x, dict) and x.get("project_id") == project_id and x.get("resource_id") == target_id]
    if len(rows) != 1 or rows[0].get("status") != "APPROVED" or rows[0].get("protected") is not False:
        return None
    if rows[0].get("resource_type") not in {"spreadsheet", "apps_script_project", "apps_script_deployment"}:
        return None
    return rows[0]


def _audit(event: dict[str, Any], audit_path: Path) -> None:
    try:
        data = json.loads(audit_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema_version") != 1 or not isinstance(data.get("events"), list):
            data = {"schema_version": 1, "events": []}
    except (OSError, json.JSONDecodeError):
        data = {"schema_version": 1, "events": []}
    data["events"].append(event)
    atomic_json(audit_path, data)


def authorize_and_execute(
    request: Mapping[str, Any], *, adapter: ReadOnlyAdapter,
):
    """Authorize and dispatch one fixed read. All denials occur before adapter dispatch."""
    timestamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    event = {"timestamp": timestamp, "authorization_reference": None, "project_id": None,
             "capability": CAPABILITY, "operation_id": None, "decision": "DENY",
             "denial_reason": "invalid_request", "target_reference": None,
             "actor_verification": "NOT_VERIFIED", "dispatch_attempted": False,
             "execution_result": "NOT_DISPATCHED", "transport_result": "NOT_CALLED",
             "execution_context": "LOCAL_TEST", "external_operation": "NOT_PERFORMED"}
    result = None
    adapter_kind = None
    grant = None
    evidence = None
    resolved_target = None
    operation_id = None
    project_id = None
    target_id = None
    try:
        if not isinstance(request, Mapping) or set(request) != REQUEST_FIELDS:
            raise AuthorizationDenied("request_shape_not_allowed")
        try:
            project_id = _identifier(request["project_id"], "project_id")
            target_id = _identifier(request["target_resource_id"], "target_resource_id")
        except ValueError:
            raise AuthorizationDenied("invalid_request")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}", project_id):
            raise AuthorizationDenied("invalid_request")
        operation_id = request["operation_id"]
        # Keep real IDs out of reports; the digest is correlation-only and not reversible.
        event.update(project_id=project_id, target_reference=hashlib.sha256(target_id.encode("utf-8")).hexdigest()[:16], operation_id=operation_id if isinstance(operation_id, str) and operation_id in OPERATIONS else None)
        policy = load_active_policy()
        if not isinstance(policy, Mapping) or policy.get("external_enabled") is not False:
            raise AuthorizationDenied("general_external_execution_must_remain_disabled")
        caps = policy.get("capabilities")
        if not isinstance(caps, Mapping) or caps.get(CAPABILITY) is not True:
            raise AuthorizationDenied("capability_disabled")
        if policy.get("private_data_read_exception") is not True:
            raise AuthorizationDenied("higher_priority_private_data_prohibition")
        if operation_id not in OPERATIONS:
            raise AuthorizationDenied("operation_not_in_reviewed_catalog")
        # A caller-provided method, URL, or body is rejected by the exact request shape above.
        project = get_project(project_id)
        if project.get("authorization_status") != "EXTERNAL_DISABLED":
            raise AuthorizationDenied("project_not_in_default_deny_state")
        grants = load_grants(GRANTS_PATH)
        candidates = [g for g in grants.values() if g.get("project_id") == project_id and target_id in g.get("target_resource_ids", [])]
        if len(candidates) != 1:
            raise AuthorizationDenied("missing_or_ambiguous_scoped_grant")
        grant = candidates[0]
        authorization_reference = grant.get("authorization_id")
        if isinstance(authorization_reference, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{1,127}", authorization_reference):
            event["authorization_reference"] = authorization_reference
        try:
            validate_grant(grant)
        except (ValueError, TypeError, KeyError):
            raise AuthorizationDenied("grant_invalid_expired_or_revoked")
        if grant["project_id"] != project_id:
            raise AuthorizationDenied("project_mismatch")
        if target_id not in grant["target_resource_ids"]:
            raise AuthorizationDenied("target_unapproved_or_mismatch")
        resolved_target = _resolve_target(target_id, project_id)
        if resolved_target is None or resolved_target.get("resource_type") != OPERATION_RESOURCE_TYPES[operation_id]:
            raise AuthorizationDenied("target_unapproved_wrong_type_or_mismatch")
        if resolved_target.get("resource_type") == "apps_script_deployment":
            script_id = resolved_target.get("script_project_id")
            if script_id not in grant["target_resource_ids"]:
                raise AuthorizationDenied("linked_script_target_not_granted")
            linked = _resolve_target(script_id, project_id)
            if linked is None or linked.get("resource_type") != "apps_script_project":
                raise AuthorizationDenied("linked_script_target_not_approved")
        if operation_id not in grant["permitted_operation_ids"]:
            raise AuthorizationDenied("operation_not_granted")
        if grant["policy_version"] != policy.get("policy_version"):
            raise AuthorizationDenied("policy_version_mismatch")
        _approval_matches(grant["approval_reference"], grant, PRIVATE_APPROVALS_PATH)
        adapter_kind = REVIEWED_ADAPTERS.get(type(adapter))
        if adapter_kind not in {"MOCK", "OFFLINE_TEST", "REAL_READ_ONLY"}:
            raise AuthorizationDenied("real_adapter_not_verified")
        evidence = adapter.establish_actor()
        if not isinstance(evidence, ActorEvidence) or evidence.verified is not True or not evidence.credential_context_id:
            raise AuthorizationDenied("actual_actor_unverified")
        event["actor_verification"] = "SYNTHETIC_VERIFIED" if adapter_kind in {"MOCK", "OFFLINE_TEST"} and evidence.source == "SYNTHETIC_TEST" else "VERIFIED"
        if adapter_kind in {"MOCK", "OFFLINE_TEST"} and evidence.source != "SYNTHETIC_TEST":
            raise AuthorizationDenied("synthetic_adapter_requires_synthetic_identity")
        if adapter_kind == "REAL_READ_ONLY" and evidence.source != "GOOGLE_AUTHENTICATED_CREDENTIAL":
            raise AuthorizationDenied("real_actor_authentication_not_verified")
        if evidence.actor_id != grant["authorized_actor_id"]:
            raise AuthorizationDenied("actual_actor_mismatch")
        # Defend against catalog drift: only reviewed read-category operations may dispatch.
        method_name, category = OPERATIONS[operation_id]
        if method_name not in READ_ONLY_DISPATCH_METHODS or category not in READ_ONLY_CATEGORIES:
            raise AuthorizationDenied("operation_not_classified_read_only")
        dispatch = getattr(adapter, "_dispatch_read", None)
        if not callable(dispatch):
            raise AuthorizationDenied("read_only_adapter_unavailable")
        def revalidate_before_transport():
            latest_policy = load_active_policy()
            if latest_policy.get("external_enabled") is not False:
                raise AuthorizationDenied("general_external_execution_must_remain_disabled")
            latest_caps = latest_policy.get("capabilities")
            if not isinstance(latest_caps, Mapping) or latest_caps.get(CAPABILITY) is not True or latest_policy.get("private_data_read_exception") is not True:
                raise AuthorizationDenied("operational_policy_disabled_before_dispatch")
            latest_projects = [p for p in list_projects() if p["project_id"] == project_id]
            if len(latest_projects) != 1 or latest_projects[0].get("authorization_status") != "EXTERNAL_DISABLED":
                raise AuthorizationDenied("project_policy_changed_before_dispatch")
            current_grants = load_grants(GRANTS_PATH)
            current_grant = current_grants.get(grant["authorization_id"])
            try:
                validate_grant(current_grant)
            except (ValueError, TypeError, KeyError):
                raise AuthorizationDenied("grant_expired_revoked_or_changed_before_dispatch")
            if current_grant != grant:
                raise AuthorizationDenied("grant_changed_before_dispatch")
            if operation_id not in current_grant["permitted_operation_ids"] or target_id not in current_grant["target_resource_ids"]:
                raise AuthorizationDenied("grant_scope_changed_before_dispatch")
            current_target = _resolve_target(target_id, project_id)
            if current_target != resolved_target:
                raise AuthorizationDenied("target_changed_before_dispatch")
            if current_target.get("resource_type") != OPERATION_RESOURCE_TYPES[operation_id]:
                raise AuthorizationDenied("target_type_changed_before_dispatch")
            if current_grant.get("policy_version") != latest_policy.get("policy_version"):
                raise AuthorizationDenied("policy_version_mismatch_before_dispatch")
            _approval_matches(current_grant["approval_reference"], current_grant, PRIVATE_APPROVALS_PATH)
            current_actor = adapter.establish_actor()
            if not isinstance(current_actor, ActorEvidence) or current_actor.verified is not True or current_actor.actor_id != evidence.actor_id or current_actor.credential_context_id != evidence.credential_context_id:
                raise AuthorizationDenied("actor_context_changed_before_dispatch")
            event.update(decision="ALLOW", denial_reason=None, dispatch_attempted=True, transport_result="ATTEMPTED")
        event.update(decision="ALLOW", denial_reason=None, execution_result="PENDING_DISPATCH")
        result = dispatch(operation_id, target_id, resolved_target, permit=_DISPATCH_TOKEN, expected_permit=_DISPATCH_TOKEN, before_transport=revalidate_before_transport, actor_evidence=evidence)
        synthetic_adapter = adapter_kind in {"MOCK", "OFFLINE_TEST"}
        event["execution_result"] = "MOCK_COMPLETED" if synthetic_adapter else "EXTERNAL_READ_COMPLETED"
        event["transport_result"] = "OFFLINE_TEST_COMPLETED" if adapter_kind == "OFFLINE_TEST" else ("MOCK_COMPLETED" if adapter_kind == "MOCK" else "READ_COMPLETED")
        event["external_operation"] = "NOT_PERFORMED" if synthetic_adapter else "PERFORMED_READ_ONLY"
        event["execution_context"] = "LOCAL_TEST" if synthetic_adapter else "OPERATIONAL"
    except AuthorizationDenied as exc:
        event["decision"] = "DENY"
        event["denial_reason"] = exc.reason
        if event["dispatch_attempted"]:
            event["transport_result"] = "DENIED_AT_PRE_DISPATCH_GUARD"
            event["dispatch_attempted"] = False
    except AdapterError:
        event["decision"] = "ALLOW"
        event["denial_reason"] = None
        dispatched = event["dispatch_attempted"]
        event["execution_result"] = "FAILED_AFTER_DISPATCH" if dispatched else "FAILED_BEFORE_DISPATCH"
        event["transport_result"] = "OFFLINE_TRANSPORT_ERROR" if dispatched else "NOT_CALLED"
        event["external_operation"] = "ATTEMPTED_READ" if dispatched and adapter_kind == "REAL_READ_ONLY" else "NOT_PERFORMED"
        event["execution_context"] = "LOCAL_TEST" if adapter_kind in {"MOCK", "OFFLINE_TEST"} else "OPERATIONAL"
    except (ValueError, OSError, json.JSONDecodeError, KeyError, TypeError):
        event["decision"] = "DENY"
        event["denial_reason"] = "authorization_data_invalid"
    finally:
        _audit(event, AUDIT_PATH)
    if event["decision"] != "ALLOW":
        raise AuthorizationDenied(event["denial_reason"])
    if event["execution_result"].startswith("FAILED_"):
        raise AuthorizationDenied("adapter_execution_failed")
    return {"decision": "ALLOW", "operation_id": event["operation_id"],
            "execution_result": "OFFLINE_TEST" if adapter_kind == "OFFLINE_TEST" else ("MOCK" if adapter_kind == "MOCK" else "EXTERNAL_READ"), "result": result}

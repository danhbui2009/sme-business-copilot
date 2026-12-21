"""Signed approval verification with an explicitly unprovisioned trust boundary.

This module never creates signing keys. The default provider is absent, so
operational approval verification fails closed until an independently protected
Owner authority is provisioned outside the writable Studio workspace.
"""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Protocol

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .core import ROOT, atomic_json

APPROVAL_STORE_SCHEMA = 1
REQUEST_STORE_SCHEMA = 1
AUTHORIZATION_REQUESTS_PATH = ROOT / "projects" / "preflight-authorization-requests.json"


class ApprovalVerificationError(PermissionError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ApprovalTrustSnapshot:
    authority_id: str
    public_key_pem: bytes
    revocation_envelope: Mapping[str, Any]


class ApprovalTrustProvider(Protocol):
    """Must supply a protected key and current monotonic revocation snapshot."""
    def load_snapshot(self) -> ApprovalTrustSnapshot | None: ...


# No provider is installed. A future provider is a host/Owner-controlled
# composition change, not a request parameter, JSON setting, or CLI argument.
APPROVAL_TRUST_PROVIDER: ApprovalTrustProvider | None = None


def load_trust_snapshot() -> ApprovalTrustSnapshot | None:
    provider = APPROVAL_TRUST_PROVIDER
    if provider is None:
        return None
    return provider.load_snapshot()


def canonical_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _utc(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ApprovalVerificationError("approval_timestamp_invalid")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ApprovalVerificationError("approval_timestamp_invalid") from exc
    if result.tzinfo is None:
        raise ApprovalVerificationError("approval_timestamp_invalid")
    return result.astimezone(timezone.utc)


def _public_key(snapshot: ApprovalTrustSnapshot) -> Ed25519PublicKey:
    if not isinstance(snapshot, ApprovalTrustSnapshot) or not snapshot.authority_id or not isinstance(snapshot.public_key_pem, bytes):
        raise ApprovalVerificationError("trust_anchor_invalid")
    try:
        key = serialization.load_pem_public_key(snapshot.public_key_pem)
    except (ValueError, TypeError) as exc:
        raise ApprovalVerificationError("trust_anchor_invalid") from exc
    if not isinstance(key, Ed25519PublicKey):
        raise ApprovalVerificationError("trust_anchor_algorithm_unsupported")
    return key


def _verify_envelope_signature(envelope: Any, key: Ed25519PublicKey, expected_schema: int) -> Mapping[str, Any]:
    if not isinstance(envelope, Mapping) or set(envelope) != {"schema_version", "payload", "signature"}:
        raise ApprovalVerificationError("signed_record_malformed")
    if envelope.get("schema_version") != expected_schema or not isinstance(envelope.get("payload"), Mapping):
        raise ApprovalVerificationError("signed_record_malformed")
    encoded = envelope.get("signature")
    if not isinstance(encoded, str):
        raise ApprovalVerificationError("signed_record_signature_missing")
    try:
        signature = base64.b64decode(encoded, validate=True)
        key.verify(signature, canonical_json(envelope["payload"]))
    except (ValueError, TypeError, InvalidSignature) as exc:
        raise ApprovalVerificationError("signed_record_signature_invalid") from exc
    return envelope["payload"]


def verify_revocation_snapshot(snapshot: ApprovalTrustSnapshot, *, now: datetime | None = None) -> frozenset[str]:
    key = _public_key(snapshot)
    payload = _verify_envelope_signature(snapshot.revocation_envelope, key, 1)
    required = {"authority_id", "sequence", "issued_at", "expires_at", "revoked_authorization_ids"}
    if set(payload) != required or payload.get("authority_id") != snapshot.authority_id:
        raise ApprovalVerificationError("revocation_snapshot_scope_invalid")
    sequence = payload.get("sequence")
    revoked = payload.get("revoked_authorization_ids")
    if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 1:
        raise ApprovalVerificationError("revocation_sequence_invalid")
    if not isinstance(revoked, list) or any(not isinstance(item, str) or not item for item in revoked) or len(set(revoked)) != len(revoked):
        raise ApprovalVerificationError("revocation_list_invalid")
    current = now or datetime.now(timezone.utc)
    if _utc(payload["issued_at"]) > current or _utc(payload["expires_at"]) <= current:
        raise ApprovalVerificationError("revocation_snapshot_stale")
    return frozenset(revoked)


def approval_payload(grant: Mapping[str, Any]) -> dict[str, Any]:
    """Canonical payload shape for an external Owner signer; this function does not sign."""
    return {"status": "APPROVED", "approval_reference": grant.get("approval_reference"), "grant": dict(grant)}


def verify_approval(envelope: Any, grant: Mapping[str, Any], snapshot: ApprovalTrustSnapshot, *, now: datetime | None = None) -> dict[str, Any]:
    key = _public_key(snapshot)
    payload = _verify_envelope_signature(envelope, key, APPROVAL_STORE_SCHEMA)
    if set(payload) != {"status", "approval_reference", "grant"}:
        raise ApprovalVerificationError("approval_payload_shape_invalid")
    if payload.get("status") != "APPROVED" or payload.get("approval_reference") != grant.get("approval_reference"):
        raise ApprovalVerificationError("approval_scope_mismatch")
    if not isinstance(payload.get("grant"), Mapping) or dict(payload["grant"]) != dict(grant):
        raise ApprovalVerificationError("approval_grant_mismatch")
    revoked = verify_revocation_snapshot(snapshot, now=now)
    if grant.get("authorization_id") in revoked or grant.get("revoked") is True:
        raise ApprovalVerificationError("approval_revoked")
    return {"approval_reference": grant["approval_reference"], "authority_id": snapshot.authority_id}


def load_signed_approval(reference: str, grant: Mapping[str, Any], approval_path: Path, *, now: datetime | None = None) -> dict[str, Any]:
    snapshot = load_trust_snapshot()
    if snapshot is None:
        raise ApprovalVerificationError("owner_trust_provider_not_provisioned")
    try:
        store = json.loads(approval_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ApprovalVerificationError("approval_record_missing") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise ApprovalVerificationError("approval_store_invalid") from exc
    if not isinstance(store, dict) or set(store) != {"schema_version", "approvals"} or store.get("schema_version") != APPROVAL_STORE_SCHEMA or not isinstance(store.get("approvals"), list):
        raise ApprovalVerificationError("approval_store_invalid")
    matches = [item for item in store["approvals"] if isinstance(item, dict) and isinstance(item.get("payload"), dict) and item["payload"].get("approval_reference") == reference]
    if len(matches) != 1:
        raise ApprovalVerificationError("approval_reference_missing_or_ambiguous")
    return verify_approval(matches[0], grant, snapshot, now=now)


def create_authorization_request(candidate: Mapping[str, Any], path: Path = AUTHORIZATION_REQUESTS_PATH) -> str:
    """Record a non-authoritative agent request. This never creates a grant or approval."""
    allowed = {"project_id", "capability", "target_resource_ids", "authorized_actor_id", "permitted_operation_ids", "execution_scope", "expires_at", "policy_version"}
    if not isinstance(candidate, Mapping) or set(candidate) != allowed:
        raise ValueError("authorization request shape is invalid")
    if candidate.get("capability") != "READ_ONLY_PREFLIGHT" or candidate.get("execution_scope") != "PREFLIGHT_ONLY":
        raise ValueError("only READ_ONLY_PREFLIGHT requests are supported")
    if not isinstance(candidate.get("project_id"), str) or not isinstance(candidate.get("target_resource_ids"), list) or not candidate["target_resource_ids"]:
        raise ValueError("authorization request scope is incomplete")
    if not isinstance(candidate.get("permitted_operation_ids"), list) or not candidate["permitted_operation_ids"]:
        raise ValueError("authorization request operation list is incomplete")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {"schema_version": REQUEST_STORE_SCHEMA, "requests": []}
    except json.JSONDecodeError as exc:
        raise ValueError("authorization request store is invalid") from exc
    if not isinstance(data, dict) or set(data) != {"schema_version", "requests"} or data.get("schema_version") != REQUEST_STORE_SCHEMA or not isinstance(data["requests"], list):
        raise ValueError("authorization request store is invalid")
    import uuid
    request_id = "req-" + uuid.uuid4().hex
    record = {"request_id": request_id, "status": "REQUESTED", "requested_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"), "candidate": dict(candidate)}
    data["requests"].append(record)
    atomic_json(path, data)
    return request_id

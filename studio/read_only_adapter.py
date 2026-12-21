"""Fixed Google REST request definitions and offline-testable read adapter.

Definitions were checked against the locally installed Google API discovery
documents cited in DISCOVERY_PROVENANCE. This module contains no live transport.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Mapping, Protocol
from urllib.parse import quote, urlencode

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_SOURCE_FILES = 100
MAX_SYNTHETIC_EVIDENCE_CELLS = 100
_DISPATCH_TOKEN = object()

DISCOVERY_PROVENANCE = {
    "sheets.v4": {"revision": "20260610", "sha256": "f4aa19b8e7a0c0e4b7eeb9bcc5dede3800a33f8c89c5f6a6dc4826ea62423e85"},
    "drive.v3": {"revision": "20260428", "sha256": "cbae8393c7eb88a9a0f4db9b2fa6c4aa729ca757b206b7cc30727d281f0a3feb"},
    "script.v1": {"revision": "20250824", "sha256": "b36dd29a4791e422df79a3d7c876f4a4d3ede53f1abaf2bb559984542bfae370"},
}

OPERATION_RESOURCE_TYPES = {
    "workbook.metadata": "spreadsheet",
    "workbook.ownership": "spreadsheet",
    "workbook.sharing": "spreadsheet",
    "workbook.schema": "spreadsheet",
    "workbook.synthetic_evidence": "spreadsheet",
    "script.metadata": "apps_script_project",
    "script.current_source": "apps_script_project",
    "deployment.metadata": "apps_script_deployment",
    "deployment.version": "apps_script_deployment",
    "script.deployed_source": "apps_script_deployment",
}

SCOPES = {
    "sheets_read": "https://www.googleapis.com/auth/spreadsheets.readonly",
    "drive_metadata_read": "https://www.googleapis.com/auth/drive.metadata.readonly",
    "script_project_read": "https://www.googleapis.com/auth/script.projects.readonly",
    "script_deployment_read": "https://www.googleapis.com/auth/script.deployments.readonly",
}


class AdapterError(ValueError):
    pass


@dataclass(frozen=True)
class FixedRequest:
    operation_id: str
    method: str
    url: str
    query: tuple[tuple[str, str], ...]
    required_scopes: tuple[str, ...]
    response_fields: str


@dataclass(frozen=True)
class OfflineResponse:
    status_code: int
    headers: Mapping[str, str]
    body: bytes
    final_url: str
    redirected: bool = False


class OfflineTransport(Protocol):
    """Final transport seam. Production network transport is intentionally absent."""
    def send(self, request: FixedRequest, credential_context: Any) -> OfflineResponse: ...


class CredentialContext(Protocol):
    """Future provider must bind actor proof and request credentials to one context."""
    context_id: str
    def actor_evidence(self) -> Any: ...


# Only fixed hosts/service paths from the inspected discovery documents.
SERVICE_ROOTS = {
    "sheets": "https://sheets.googleapis.com/",
    "drive": "https://www.googleapis.com/drive/v3/",
    "script": "https://script.googleapis.com/",
}


def _resource_id(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", value):
        raise AdapterError("resource identifier is malformed")
    return value


def _path_id(value: str) -> str:
    return quote(_resource_id(value), safe="-_")


def _safe_ranges(value: Any, *, header_only: bool) -> list[str]:
    if not isinstance(value, list) or not 1 <= len(value) <= 8:
        raise AdapterError("approved range configuration is missing or invalid")
    out = []
    for item in value:
        if not isinstance(item, str) or len(item) > 160 or any(c in item for c in "?#%"):
            raise AdapterError("approved range is malformed")
        # Restrict to literal A1 ranges. Header reads must be one row only.
        pattern = r"(?:'[^'!]{1,80}'|[A-Za-z0-9_ ]{1,80})!\$?[A-Z]{1,3}\$?[1-9][0-9]*:\$?[A-Z]{1,3}\$?[1-9][0-9]*"
        if not re.fullmatch(pattern, item):
            raise AdapterError("approved range is outside the supported A1 form")
        if header_only:
            rows = re.search(r"!\$?[A-Z]{1,3}\$?([1-9][0-9]*):\$?[A-Z]{1,3}\$?([1-9][0-9]*)$", item)
            if not rows or rows.group(1) != rows.group(2):
                raise AdapterError("schema ranges must contain only one header row")
        out.append(item)
    return out


def build_fixed_request(operation_id: str, target: Mapping[str, Any]) -> FixedRequest:
    """Build one fixed HTTPS GET from the catalog and approved private target record."""
    target_id = _resource_id(target.get("resource_id"))
    expected_type = OPERATION_RESOURCE_TYPES.get(operation_id)
    if expected_type is None or target.get("resource_type") != expected_type:
        raise AdapterError("operation and approved resource type do not match")
    q: dict[str, str] = {}
    repeated_ranges: list[str] = []
    method = "GET"
    if operation_id == "workbook.metadata":
        host, path, scopes = "sheets", f"v4/spreadsheets/{_path_id(target_id)}", (SCOPES["sheets_read"],)
        fields = "spreadsheetId,properties(title,locale,timeZone),sheets(properties(sheetId,title,index,gridProperties(rowCount,columnCount)))"
        q = {"includeGridData": "false", "fields": fields}
    elif operation_id == "workbook.ownership":
        host, path, scopes = "drive", f"files/{_path_id(target_id)}", (SCOPES["drive_metadata_read"],)
        fields = "id,name,mimeType,ownedByMe,owners(displayName,emailAddress,permissionId),driveId,shared"
        q = {"fields": fields, "supportsAllDrives": "true"}
    elif operation_id == "workbook.sharing":
        host, path, scopes = "drive", f"files/{_path_id(target_id)}/permissions", (SCOPES["drive_metadata_read"],)
        fields = "permissions(id,type,role,domain,emailAddress,deleted,expirationTime),nextPageToken"
        q = {"fields": fields, "pageSize": "100", "supportsAllDrives": "true", "useDomainAdminAccess": "false"}
    elif operation_id == "script.metadata":
        host, path, scopes = "script", f"v1/projects/{_path_id(target_id)}", (SCOPES["script_project_read"],)
        fields = "scriptId,title,parentId,createTime,updateTime,creator(email,name),lastModifyUser(email,name)"
        q = {"fields": fields}
    elif operation_id == "deployment.metadata":
        script_id = _resource_id(target.get("script_project_id"))
        host, path, scopes = "script", f"v1/projects/{_path_id(script_id)}/deployments/{_path_id(target_id)}", (SCOPES["script_deployment_read"],)
        fields = "deploymentId,updateTime,deploymentConfig(scriptId,versionNumber,manifestFileName,description),entryPoints(entryPointType,webApp(access,executeAs))"
        q = {"fields": fields}
    elif operation_id == "deployment.version":
        script_id = _resource_id(target.get("script_project_id"))
        version = target.get("version_number")
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            raise AdapterError("approved deployment version is invalid")
        host, path, scopes = "script", f"v1/projects/{_path_id(script_id)}/versions/{version}", (SCOPES["script_project_read"],)
        fields = "scriptId,versionNumber,createTime,description"
        q = {"fields": fields}
    elif operation_id in {"script.current_source", "script.deployed_source"}:
        if operation_id == "script.current_source":
            script_id = target_id
            path = f"v1/projects/{_path_id(script_id)}/content"
        else:
            script_id = _resource_id(target.get("script_project_id"))
            version = target.get("version_number")
            if not isinstance(version, int) or isinstance(version, bool) or version < 1:
                raise AdapterError("approved deployment version is invalid")
            path = f"v1/projects/{_path_id(script_id)}/content"
            q["versionNumber"] = str(version)
        host, scopes = "script", (SCOPES["script_project_read"],)
        fields = "scriptId,files(name,type,source)"
        q["fields"] = fields
    elif operation_id == "workbook.schema":
        ranges = _safe_ranges(target.get("schema_ranges"), header_only=True)
        host, path, scopes = "sheets", f"v4/spreadsheets/{_path_id(target_id)}", (SCOPES["sheets_read"],)
        fields = "spreadsheetId,sheets(properties(sheetId,title),data(startRow,startColumn,rowData(values(effectiveValue(stringValue,numberValue,boolValue),formattedValue))))"
        q = {"includeGridData": "true", "fields": fields}
        repeated_ranges = ranges
    elif operation_id == "workbook.synthetic_evidence":
        ranges = _safe_ranges(target.get("synthetic_evidence_ranges"), header_only=False)
        if len(ranges) != 1:
            raise AdapterError("synthetic evidence must use one approved fixed range")
        expected = target.get("expected_synthetic_values")
        if not isinstance(expected, list) or not 1 <= len(expected) <= MAX_SYNTHETIC_EVIDENCE_CELLS:
            raise AdapterError("approved synthetic evidence markers are missing")
        encoded_range = quote(ranges[0], safe="!:$'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_")
        host, path, scopes = "sheets", f"v4/spreadsheets/{_path_id(target_id)}/values/{encoded_range}", (SCOPES["sheets_read"],)
        fields = "range,majorDimension,values"
        q = {"majorDimension": "ROWS", "valueRenderOption": "FORMATTED_VALUE", "fields": fields}
    else:
        raise AdapterError("operation is not implemented by the read-only adapter")
    url = SERVICE_ROOTS[host] + path
    if not url.startswith("https://") or host not in SERVICE_ROOTS:
        raise AdapterError("request destination is invalid")
    pairs = [(key, value) for key, value in sorted(q.items())]
    pairs.extend(("ranges", value) for value in repeated_ranges)
    return FixedRequest(operation_id, method, url, tuple(pairs), scopes, fields)


class GoogleReadOnlyAdapter:
    """Fixed Google request builder with an injected transport; no network code."""
    def __init__(self, transport: OfflineTransport, credential_context: CredentialContext):
        self._transport = transport
        self._credential_context = credential_context

    def establish_actor(self):
        evidence = self._credential_context.actor_evidence()
        if getattr(evidence, "credential_context_id", None) != getattr(self._credential_context, "context_id", None):
            return None
        return evidence

    def _dispatch_read(self, operation_id: str, target_id: str, target: Mapping[str, Any], *, permit: object, expected_permit: object, before_transport, actor_evidence):
        if permit is not expected_permit:
            raise AdapterError("adapter dispatch requires authorization enforcement")
        if target.get("resource_id") != target_id:
            raise AdapterError("adapter target differs from approved target")
        request = build_fixed_request(operation_id, target)
        if actor_evidence is None or getattr(actor_evidence, "credential_context_id", None) != getattr(self._credential_context, "context_id", None):
            raise AdapterError("actor evidence is not bound to this credential context")
        before_transport()
        response = self._transport.send(request, self._credential_context)
        return minimize_response(operation_id, response, target, actor_evidence)


def minimize_response(operation_id: str, response: OfflineResponse, target: Mapping[str, Any], actor_evidence: Any):
    if not isinstance(response, OfflineResponse) or response.status_code != 200:
        raise AdapterError("read response was not successful")
    request = build_fixed_request(operation_id, target)
    expected_url = request.url + ("?" + urlencode(request.query) if request.query else "")
    if response.redirected or response.final_url != expected_url:
        raise AdapterError("redirect or destination mismatch rejected")
    content_type = next((v for k, v in response.headers.items() if k.lower() == "content-type"), "")
    if "application/json" not in content_type.lower() or len(response.body) > MAX_RESPONSE_BYTES:
        raise AdapterError("response type or size rejected")
    try:
        data = json.loads(response.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AdapterError("response JSON is invalid") from exc
    if not isinstance(data, dict):
        raise AdapterError("response shape is invalid")
    if operation_id == "workbook.metadata":
        props = data.get("properties")
        sheets = data.get("sheets")
        if data.get("spreadsheetId") != target["resource_id"] or not isinstance(props, dict) or not isinstance(sheets, list):
            raise AdapterError("spreadsheet metadata response does not match target")
        return {"resource_matches": True, "title": _short_text(props.get("title")), "locale": _short_text(props.get("locale")), "timeZone": _short_text(props.get("timeZone")), "sheets": [_min_sheet(s) for s in sheets]}
    if operation_id == "workbook.ownership":
        if data.get("id") != target["resource_id"] or not isinstance(data.get("owners", []), list):
            raise AdapterError("Drive ownership response does not match target")
        expected = getattr(actor_evidence, "actor_id", None)
        owners = data.get("owners", [])
        return {"resource_matches": True, "mimeType": _short_text(data.get("mimeType")), "ownedByMe": data.get("ownedByMe") if isinstance(data.get("ownedByMe"), bool) else None, "owner_count": len(owners), "owner_matches_actor": bool(expected) and any(isinstance(x, dict) and x.get("emailAddress", "").casefold() == expected.casefold() for x in owners)}
    if operation_id == "workbook.sharing":
        permissions = data.get("permissions")
        if not isinstance(permissions, list) or data.get("nextPageToken"):
            raise AdapterError("sharing response is incomplete")
        expected = target.get("expected_permission_fingerprints")
        if not isinstance(expected, list):
            raise AdapterError("approved sharing comparison is unavailable")
        normalized = []
        for row in permissions:
            if not isinstance(row, dict) or row.get("type") not in {"user", "group", "domain", "anyone"} or row.get("role") not in {"owner", "organizer", "fileOrganizer", "writer", "commenter", "reader"}:
                raise AdapterError("sharing response contains an unsupported permission")
            identity = row.get("emailAddress") or row.get("domain") or row.get("type")
            normalized.append(hashlib.sha256(str(identity).strip().casefold().encode("utf-8")).hexdigest())
        return {"permission_count": len(permissions), "principals_match_approved_set": sorted(normalized) == sorted(expected), "roles": sorted(row["role"] for row in permissions)}
    if operation_id == "script.metadata":
        if data.get("scriptId") != target["resource_id"]:
            raise AdapterError("Apps Script metadata response does not match target")
        return {"resource_matches": True, "title": _short_text(data.get("title")), "parent_id_matches_approved": data.get("parentId") == target.get("parent_resource_id"), "createTime": _short_text(data.get("createTime")), "updateTime": _short_text(data.get("updateTime"))}
    if operation_id in {"deployment.metadata", "deployment.version"}:
        if operation_id == "deployment.metadata":
            cfg = data.get("deploymentConfig")
            if data.get("deploymentId") != target["resource_id"] or not isinstance(cfg, dict) or cfg.get("scriptId") != target.get("script_project_id"):
                raise AdapterError("deployment metadata response does not match target")
            entry_points = data.get("entryPoints", [])
            web = [e.get("webApp", {}) for e in entry_points if isinstance(e, dict) and e.get("entryPointType") == "WEB_APP"]
            return {"resource_matches": True, "versionNumber": cfg.get("versionNumber"), "webApp": [{"access": e.get("access"), "executeAs": e.get("executeAs")} for e in web], "entryPointTypes": sorted(e.get("entryPointType") for e in entry_points if isinstance(e, dict))}
        if data.get("scriptId") != target.get("script_project_id") or data.get("versionNumber") != target.get("version_number"):
            raise AdapterError("version response does not match approved deployment version")
        return {"resource_matches": True, "versionNumber": data["versionNumber"], "createTime": _short_text(data.get("createTime"))}
    if operation_id in {"script.current_source", "script.deployed_source"}:
        expected_script_id = target["resource_id"] if operation_id == "script.current_source" else target.get("script_project_id")
        files = data.get("files")
        if data.get("scriptId") != expected_script_id or not isinstance(files, list) or len(files) > MAX_SOURCE_FILES:
            raise AdapterError("script content response does not match target or size limit")
        result = []
        for item in files:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not isinstance(item.get("type"), str) or not isinstance(item.get("source"), str):
                raise AdapterError("script source file response is invalid")
            source = item["source"].encode("utf-8")
            if len(source) > MAX_RESPONSE_BYTES:
                raise AdapterError("script file exceeds response size limit")
            result.append({"name": _short_text(item["name"]), "type": item["type"], "source_sha256": hashlib.sha256(source).hexdigest(), "source_bytes": len(source)})
        return {"script_matches": True, "file_count": len(result), "files": sorted(result, key=lambda x: x["name"].casefold())}
    if operation_id == "workbook.schema":
        if data.get("spreadsheetId") != target["resource_id"] or not isinstance(data.get("sheets"), list):
            raise AdapterError("schema response does not match target")
        headers = []
        for sheet in data["sheets"]:
            if not isinstance(sheet, dict) or not isinstance(sheet.get("properties"), dict):
                raise AdapterError("schema response structure is invalid")
            title = _short_text(sheet["properties"].get("title"))
            for grid in sheet.get("data", []):
                for row in grid.get("rowData", []):
                    for cell in row.get("values", []):
                        value = cell.get("effectiveValue", {})
                        header = value.get("stringValue") if isinstance(value, dict) else None
                        if header is None and isinstance(cell.get("formattedValue"), str):
                            header = cell["formattedValue"]
                        headers.append({"sheet": title, "header": _short_text(header)})
        return {"header_count": len(headers), "headers": headers}
    if operation_id == "workbook.synthetic_evidence":
        values = data.get("values")
        if not isinstance(values, list):
            raise AdapterError("synthetic evidence response is invalid")
        flat = [cell for row in values if isinstance(row, list) for cell in row]
        expected = target.get("expected_synthetic_values")
        if len(flat) > MAX_SYNTHETIC_EVIDENCE_CELLS or not isinstance(expected, list):
            raise AdapterError("synthetic evidence response exceeds configured limits")
        return {"range_matches": data.get("range") in target.get("synthetic_evidence_ranges", []), "cells_checked": len(flat), "synthetic_markers_match": flat == expected}
    raise AdapterError("operation response handling is not implemented")


def _short_text(value: Any, max_length: int = 160):
    return value[:max_length] if isinstance(value, str) else None


def _min_sheet(sheet: Any):
    if not isinstance(sheet, dict) or not isinstance(sheet.get("properties"), dict):
        raise AdapterError("spreadsheet metadata sheet entry is invalid")
    props = sheet["properties"]
    grid = props.get("gridProperties", {})
    return {"sheetId": props.get("sheetId"), "title": _short_text(props.get("title")), "index": props.get("index"), "rowCount": grid.get("rowCount") if isinstance(grid, dict) else None, "columnCount": grid.get("columnCount") if isinstance(grid, dict) else None}

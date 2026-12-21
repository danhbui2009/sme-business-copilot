"""Bounded, workspace-scoped backup and restore for the local synthetic MVP."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import uuid
import zipfile
from pathlib import Path, PurePosixPath

MAX_BACKUP_BYTES = 64 * 1024 * 1024
MAX_BACKUP_FILES = 500
MAX_FILE_BYTES = 16 * 1024 * 1024
AREAS = {"imports", "knowledge_overlay", "configuration", "imported_data", "knowledge_files"}
_workspace_locks: dict[str, threading.RLock] = {}
_workspace_locks_guard = threading.Lock()


def _workspace_lock(workspace: str):
    with _workspace_locks_guard:
        return _workspace_locks.setdefault(workspace, threading.RLock())


class WorkspaceBackupError(ValueError):
    pass


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _safe_relative(value: str) -> str:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise WorkspaceBackupError("backup contains an unsafe relative path")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise WorkspaceBackupError("backup contains a path traversal")
    return path.as_posix()


def _workspace_sources(workspace: str, state_root: Path, fixture_root: Path, knowledge_root: Path):
    roots = {
        "imports": Path(state_root) / "imports" / workspace,
        "knowledge_overlay": Path(state_root) / "knowledge" / workspace,
        "configuration": Path(fixture_root) / workspace / "hr004-imports",
        "imported_data": Path(fixture_root) / workspace / "data" / "hr004-imports",
    }
    files: list[tuple[str, str, Path]] = []
    for area, root in roots.items():
        if root.is_dir():
            for path in sorted(root.rglob("*")):
                if path.is_symlink():
                    raise WorkspaceBackupError("workspace state contains a symlink")
                if path.is_file():
                    files.append((area, path.relative_to(root).as_posix(), path))
    overlay = roots["knowledge_overlay"] / "manifest-overlay.json"
    if overlay.is_file():
        try:
            data = json.loads(overlay.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkspaceBackupError("workspace knowledge overlay is invalid") from exc
        if data.get("workspace_id") != workspace or data.get("external_enabled") is not False:
            raise WorkspaceBackupError("workspace knowledge overlay scope is invalid")
        for relative in data.get("documents", {}):
            relative = _safe_relative(relative)
            path = Path(knowledge_root) / Path(*PurePosixPath(relative).parts)
            resolved_root = Path(knowledge_root).resolve()
            if not path.resolve().is_relative_to(resolved_root) or not path.is_file():
                raise WorkspaceBackupError("knowledge source referenced by overlay is missing or escapes its root")
            files.append(("knowledge_files", relative, path))
    return roots, files


def create_backup(workspace: str, backup_root: Path, state_root: Path, fixture_root: Path,
                  knowledge_root: Path) -> dict:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,63}", str(workspace)):
        raise WorkspaceBackupError("invalid workspace identifier")
    with _workspace_lock(workspace):
        return _create_backup_locked(workspace, backup_root, state_root, fixture_root, knowledge_root)


def _create_backup_locked(workspace: str, backup_root: Path, state_root: Path, fixture_root: Path,
                          knowledge_root: Path) -> dict:
    _, files = _workspace_sources(workspace, state_root, fixture_root, knowledge_root)
    if len(files) > MAX_BACKUP_FILES:
        raise WorkspaceBackupError("workspace has too many files for bounded backup")
    entries = []
    payloads = []
    total = 0
    for area, relative, source in files:
        relative = _safe_relative(relative)
        raw = source.read_bytes()
        if len(raw) > MAX_FILE_BYTES:
            raise WorkspaceBackupError("workspace file exceeds backup size limit")
        total += len(raw)
        if total > MAX_BACKUP_BYTES:
            raise WorkspaceBackupError("workspace backup exceeds 64 MiB")
        member = f"payload/{area}/{relative}"
        entries.append({"area": area, "relative_path": relative, "member": member,
                        "size_bytes": len(raw), "sha256": _hash(raw)})
        payloads.append((member, raw))
    manifest = {"schema_version": 1, "workspace_id": workspace, "external_enabled": False,
                "synthetic_data_only": True, "entries": entries, "file_count": len(entries),
                "total_size_bytes": total}
    backup_id = uuid.uuid4().hex
    root = Path(backup_root); root.mkdir(parents=True, exist_ok=True)
    target = root / f"{workspace}-{backup_id}.zip"
    fd, temp_name = tempfile.mkstemp(prefix=".backup-", suffix=".tmp", dir=root)
    os.close(fd)
    temp = Path(temp_name)
    try:
        with zipfile.ZipFile(temp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, sort_keys=True))
            for member, raw in payloads:
                archive.writestr(member, raw)
        if temp.stat().st_size > MAX_BACKUP_BYTES:
            raise WorkspaceBackupError("compressed backup exceeds 64 MiB")
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)
    return {"status": "CURRENT_PASS", "workspace": workspace, "backup_id": backup_id,
            "archive": target.name, "sha256": _hash(target.read_bytes()),
            "size_bytes": target.stat().st_size, "file_count": len(entries),
            "content_bytes": total, "manifest": manifest, "external_enabled": False}


def validate_backup(workspace: str, backup_id: str, backup_root: Path) -> tuple[Path, dict, dict[str, bytes]]:
    if not re.fullmatch(r"[a-f0-9]{32}", str(backup_id)):
        raise WorkspaceBackupError("invalid backup identifier")
    archive_path = Path(backup_root) / f"{workspace}-{backup_id}.zip"
    if not archive_path.is_file() or archive_path.stat().st_size > MAX_BACKUP_BYTES:
        raise WorkspaceBackupError("backup is unavailable or exceeds the size limit")
    try:
        with zipfile.ZipFile(archive_path, "r") as archive:
            names = archive.namelist()
            if len(names) > MAX_BACKUP_FILES + 1 or len(names) != len(set(names)):
                raise WorkspaceBackupError("backup member count or names are invalid")
            info = {item.filename: item for item in archive.infolist()}
            if "manifest.json" not in info:
                raise WorkspaceBackupError("backup manifest is missing")
            for item in info.values():
                mode = item.external_attr >> 16
                if (mode & 0o170000) == 0o120000:
                    raise WorkspaceBackupError("backup symlink is prohibited")
            manifest = json.loads(archive.read("manifest.json"))
            if (manifest.get("schema_version") != 1 or manifest.get("workspace_id") != workspace
                    or manifest.get("external_enabled") is not False or manifest.get("synthetic_data_only") is not True):
                raise WorkspaceBackupError("backup workspace or governance manifest is invalid")
            entries = manifest.get("entries")
            if not isinstance(entries, list) or len(entries) > MAX_BACKUP_FILES:
                raise WorkspaceBackupError("backup entry list is invalid")
            payloads = {}
            total = 0
            expected_names = {"manifest.json"}
            seen_targets = set()
            for entry in entries:
                area = entry.get("area"); relative = _safe_relative(entry.get("relative_path"))
                member = entry.get("member")
                if area not in AREAS or member != f"payload/{area}/{relative}" or member not in info:
                    raise WorkspaceBackupError("backup entry is outside the workspace allowlist")
                if f"{area}/{relative}" in seen_targets:
                    raise WorkspaceBackupError("backup contains duplicate workspace target entries")
                seen_targets.add(f"{area}/{relative}")
                expected_names.add(member)
                if info[member].file_size > MAX_FILE_BYTES:
                    raise WorkspaceBackupError("backup member exceeds per-file size limit")
                raw = archive.read(member); total += len(raw)
                if len(raw) != entry.get("size_bytes") or _hash(raw) != entry.get("sha256"):
                    raise WorkspaceBackupError("backup entry checksum or size mismatch")
                payloads[f"{area}/{relative}"] = raw
            if set(names) != expected_names or total > MAX_BACKUP_BYTES:
                raise WorkspaceBackupError("backup contains unlisted data or exceeds the size limit")
            if manifest.get("file_count") != len(entries) or manifest.get("total_size_bytes") != total:
                raise WorkspaceBackupError("backup manifest totals do not match contents")
            return archive_path, manifest, payloads
    except (zipfile.BadZipFile, json.JSONDecodeError, OSError) as exc:
        raise WorkspaceBackupError("backup archive is corrupt") from exc


def restore_backup(workspace: str, backup_id: str, confirmation: str, backup_root: Path,
                   state_root: Path, fixture_root: Path, knowledge_root: Path) -> dict:
    if confirmation != f"RESTORE SYNTHETIC WORKSPACE {workspace}":
        raise PermissionError("explicit workspace-bound synthetic restore confirmation is required")
    with _workspace_lock(workspace):
        return _restore_backup_locked(workspace, backup_id, confirmation, backup_root,
                                      state_root, fixture_root, knowledge_root)


def _restore_backup_locked(workspace: str, backup_id: str, confirmation: str, backup_root: Path,
                           state_root: Path, fixture_root: Path, knowledge_root: Path) -> dict:
    _, manifest, payloads = validate_backup(workspace, backup_id, backup_root)
    roots, current_files = _workspace_sources(workspace, state_root, fixture_root, knowledge_root)
    roots["knowledge_files"] = Path(knowledge_root)
    staged = Path(state_root) / f".restore-{uuid.uuid4().hex}"
    staged.mkdir(parents=True, exist_ok=False)
    swaps: list[tuple[Path, Path | None, Path]] = []
    try:
        area_dirs = {key: staged / key for key in ("imports", "knowledge_overlay", "configuration", "imported_data")}
        for directory in area_dirs.values(): directory.mkdir(parents=True)
        knowledge_stage = staged / "knowledge_files"; knowledge_stage.mkdir()
        for key, raw in payloads.items():
            area, relative = key.split("/", 1)
            relative = _safe_relative(relative)
            if area in area_dirs:
                destination = area_dirs[area] / Path(*PurePosixPath(relative).parts)
            else:
                destination = knowledge_stage / Path(*PurePosixPath(relative).parts)
            destination.parent.mkdir(parents=True, exist_ok=True); destination.write_bytes(raw)
        overlay_path = area_dirs["knowledge_overlay"] / "manifest-overlay.json"
        if overlay_path.exists():
            overlay = json.loads(overlay_path.read_text(encoding="utf-8"))
            if overlay.get("workspace_id") != workspace:
                raise WorkspaceBackupError("restored knowledge overlay workspace mismatch")
            expected_docs = {_safe_relative(x) for x in overlay.get("documents", {})}
            actual_docs = {key.split("/", 1)[1] for key in payloads if key.startswith("knowledge_files/")}
            if expected_docs != actual_docs:
                raise WorkspaceBackupError("backup does not contain exactly the knowledge sources referenced by its overlay")
        elif any(key.startswith("knowledge_files/") for key in payloads):
            raise WorkspaceBackupError("knowledge source files have no manifest overlay")
        transaction_backup = staged / "previous"; transaction_backup.mkdir()
        for area, target_root in roots.items():
            if area == "knowledge_files": continue
            target_root = target_root.resolve()
            allowed_parent = Path(state_root).resolve() if area in {"imports", "knowledge_overlay"} else Path(fixture_root).resolve()
            if not target_root.is_relative_to(allowed_parent): raise WorkspaceBackupError("restore target escapes its authorized workspace root")
            replacement = area_dirs[area]
            previous = transaction_backup / replacement.name if target_root.exists() else None
            swaps.append((target_root, previous, replacement))
        # Knowledge source files are installed atomically one by one; all hashes were checked before this point.
        knowledge_targets=[]
        incoming_knowledge={key.split("/",1)[1] for key in payloads if key.startswith("knowledge_files/")}
        current_knowledge={relative for area,relative,_ in current_files if area=="knowledge_files"}
        for relative in sorted(current_knowledge-incoming_knowledge):
            target=(Path(knowledge_root)/Path(*PurePosixPath(relative).parts)).resolve()
            if not target.is_relative_to(Path(knowledge_root).resolve()): raise WorkspaceBackupError("knowledge cleanup path escapes its root")
            old=transaction_backup/"removed-knowledge"/Path(*PurePosixPath(relative).parts)
            knowledge_targets.append((target,None,old))
        for key, raw in payloads.items():
            if not key.startswith("knowledge_files/"): continue
            relative=PurePosixPath(key.split("/",1)[1]); target=(Path(knowledge_root)/Path(*relative.parts)).resolve()
            if not target.is_relative_to(Path(knowledge_root).resolve()): raise WorkspaceBackupError("knowledge restore path escapes its root")
            source=knowledge_stage/Path(*relative.parts); old=transaction_backup/"knowledge"/Path(*relative.parts)
            if target.exists(): old.parent.mkdir(parents=True,exist_ok=True); shutil.copy2(target,old)
            knowledge_targets.append((target,source,old if old.exists() else None))
        committed=[]
        try:
            for target, previous, replacement in swaps:
                target.parent.mkdir(parents=True,exist_ok=True)
                if target.exists():
                    os.replace(target,previous)
                committed.append((target,previous))
                os.replace(replacement,target)
            for target,source,old in knowledge_targets:
                target.parent.mkdir(parents=True,exist_ok=True)
                committed.append((target,old))
                if target.exists():
                    if source is None:
                        old.parent.mkdir(parents=True,exist_ok=True)
                        os.replace(target,old)
                    else:
                        target.unlink()
                if source is not None: os.replace(source,target)
        except Exception:
            for target,previous in reversed(committed):
                if target.is_dir(): shutil.rmtree(target,ignore_errors=True)
                else: target.unlink(missing_ok=True)
                if previous and previous.exists(): os.replace(previous,target)
            raise
    finally:
        shutil.rmtree(staged, ignore_errors=True)
    return {"status":"CURRENT_PASS","workspace":workspace,"backup_id":backup_id,
            "restored_files":manifest["file_count"],"sha256_verified":True,
            "knowledge_index":"source and overlay restored; derived index is rebuilt on next retrieval",
            "external_enabled":False}

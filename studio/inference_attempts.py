"""Persistent, fail-closed reservation ledger for explicitly controlled inference.

This module records a request reservation before the caller dispatches it. A
reservation consumes budget even if the process exits, times out, or receives an
HTTP error. It is an execution guard, not an Owner authorization mechanism: the
authorization reference must come from the supported PAIPS workflow.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator


class AttemptBudgetError(ValueError):
    pass


@contextmanager
def _locked(path: Path, timeout: float = 10.0) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    handle = lock_path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt
            if os.fstat(handle.fileno()).st_size == 0:
                handle.seek(0)
                handle.write(b"0")
                handle.flush()
            deadline = time.monotonic() + timeout
            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("timed out acquiring inference ledger lock")
                    time.sleep(0.01)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        handle.close()


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class PersistentAttemptBudget:
    """Atomic single-dispatch reservation tied to one frozen case and budget."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def initialize(self, *, case_id: str, case_sha256: str, maximum: int,
                   authorization_reference: str) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", case_id or ""):
            raise AttemptBudgetError("invalid frozen case identifier")
        if not re.fullmatch(r"[0-9a-f]{64}", case_sha256 or ""):
            raise AttemptBudgetError("a frozen case SHA-256 is required")
        if not isinstance(maximum, int) or not 1 <= maximum <= 3:
            raise AttemptBudgetError("maximum attempts must be between one and three")
        if not isinstance(authorization_reference, str) or not authorization_reference.strip():
            raise AttemptBudgetError("supported workflow authorization reference is required")
        with _locked(self.path):
            if self.path.exists():
                state = self._load()
                if (state["case_id"], state["case_sha256"], state["maximum"], state["authorization_reference"]) != (case_id, case_sha256, maximum, authorization_reference):
                    raise AttemptBudgetError("existing ledger contract differs; counters cannot be reset")
                return state
            state = {"schema_version": 1, "case_id": case_id, "case_sha256": case_sha256,
                     "maximum": maximum, "authorization_reference": authorization_reference,
                     "reservations": [], "created_at": _now()}
            self._write(state)
            return state

    def reserve(self, *, attempt_id: str, authorization_reference: str) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", attempt_id or ""):
            raise AttemptBudgetError("invalid attempt identifier")
        with _locked(self.path):
            state = self._load()
            if authorization_reference != state["authorization_reference"]:
                raise AttemptBudgetError("continuation is not covered by the recorded authorization")
            if any(row["attempt_id"] == attempt_id for row in state["reservations"]):
                raise AttemptBudgetError("duplicate attempt identifier")
            if len(state["reservations"]) >= state["maximum"]:
                raise AttemptBudgetError("inference attempt budget exhausted")
            row = {"attempt_id": attempt_id, "status": "RESERVED", "reserved_at": _now()}
            state["reservations"].append(row)
            self._write(state)
            return dict(row)

    def finish(self, *, attempt_id: str, status: str, details: dict | None = None) -> dict:
        if status not in {"ACCEPTED", "REJECTED", "HTTP_FAILURE", "TIMEOUT", "INTERRUPTED"}:
            raise AttemptBudgetError("unsupported attempt completion status")
        with _locked(self.path):
            state = self._load()
            row = next((r for r in state["reservations"] if r["attempt_id"] == attempt_id), None)
            if row is None:
                raise AttemptBudgetError("attempt was not reserved")
            if row["status"] != "RESERVED":
                raise AttemptBudgetError("attempt is already finalized")
            row.update({"status": status, "finished_at": _now(), "details": details or {}})
            self._write(state)
            return dict(row)

    def _load(self) -> dict:
        if not self.path.exists():
            raise AttemptBudgetError("attempt ledger is not initialized")
        try:
            state = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise AttemptBudgetError("attempt ledger is unreadable; dispatch denied") from exc
        if (state.get("schema_version") != 1 or not isinstance(state.get("reservations"), list)
                or not isinstance(state.get("maximum"), int) or len(state["reservations"]) > state["maximum"]):
            raise AttemptBudgetError("attempt ledger is invalid; dispatch denied")
        return state

    def _write(self, state: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=self.path.name + ".", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(state, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
        finally:
            if os.path.exists(name):
                os.unlink(name)

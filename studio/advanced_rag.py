"""Workspace-isolated, version-aware local RAG for PAIPS.

The first implementation deliberately keeps lexical retrieval independent from
optional embeddings. No semantic mode silently falls back to FTS5.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from typing import Protocol

from .knowledge import MAX_DOCUMENT_BYTES, SUPPORTED, _within, extract

_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{1,62}\Z")
_APPROVAL = {"APPROVED", "DRAFT"}
_MODES = {"lexical", "semantic", "hybrid"}
_STOP = {"what", "when", "where", "which", "who", "does", "this", "that", "with", "from", "into", "our", "the", "and", "for", "are", "how", "can", "you", "your", "under", "have", "has", "was", "were", "all", "not", "tell", "about", "show", "me", "is", "to", "of", "in", "on", "do", "a", "an"}
_FACT_QUANTITY = re.compile(r"(?P<value>\d+(?:[.,]\d+)?)\s*(?P<unit>calendar\s+days?|business\s+days?|days?|weeks?|months?|years?|hours?|minutes?|seconds?|percent|percentage|%|usd|dollars?|employees?|customers?|records?|times?)\b", re.I)
_FACT_NOISE = _STOP | {"opportunity", "opportunities", "follow", "follows", "following", "up", "every", "each", "per", "calendar", "business", "day", "days", "week", "weeks", "month", "months", "year", "years", "hour", "hours", "minute", "minutes", "second", "seconds", "interval", "intervals", "policy", "policies", "rule", "rules", "stage", "stages", "open", "since", "last", "recorded", "interaction", "interactions", "within", "after", "before", "by", "at", "for", "use", "used", "must", "should", "can", "will"}
_QUESTION_INITIAL = {"what", "when", "where", "which", "who", "how", "tell", "explain", "in", "for", "compare", "describe"}


class WorkspaceContextError(PermissionError):
    """The caller lacks an explicit, valid workspace scope."""


class PolicyConflictError(RuntimeError):
    """Applicable approved policy documents conflict for a policy key."""


class SemanticUnavailableError(RuntimeError):
    """A genuine semantic retrieval provider or index is unavailable."""


@dataclass(frozen=True)
class RetrievalContext:
    workspace_id: str
    allowed_workspace_ids: tuple[str, ...]
    effective_date: str
    industry: str | None = None
    department: str | None = None
    workflow: str | None = None

    def validate(self) -> "RetrievalContext":
        if not isinstance(self.workspace_id, str) or not _SLUG.fullmatch(self.workspace_id):
            raise WorkspaceContextError("a valid workspace context is required")
        if not isinstance(self.allowed_workspace_ids, tuple) or not self.allowed_workspace_ids:
            raise WorkspaceContextError("an explicit authorized workspace allowlist is required")
        if any(not isinstance(x, str) or not _SLUG.fullmatch(x) for x in self.allowed_workspace_ids):
            raise WorkspaceContextError("workspace authorization context is invalid")
        if self.workspace_id not in self.allowed_workspace_ids:
            raise WorkspaceContextError("requested workspace is outside the authorized scope")
        try:
            date.fromisoformat(self.effective_date)
        except (TypeError, ValueError) as exc:
            raise WorkspaceContextError("effective_date must be an ISO calendar date") from exc
        for field in (self.industry, self.department, self.workflow):
            if field is not None and (not isinstance(field, str) or not field.strip() or len(field) > 120):
                raise WorkspaceContextError("workspace metadata filter is invalid")
        return self


@dataclass(frozen=True)
class DocumentMetadata:
    workspace_id: str
    document_id: str
    chunk_id: str
    document_version: int
    content_hash: str
    source: str
    title: str
    section: str
    page: int | None
    document_type: str
    industry: str | None
    department: str | None
    workflow: str | None
    policy_key: str | None
    effective_from: str
    effective_to: str | None
    approval_status: str
    lifecycle_status: str


@dataclass(frozen=True)
class Evidence:
    metadata: DocumentMetadata
    text: str
    score: float
    retrieval_mode: str


class EmbeddingProvider(Protocol):
    model_id: str
    model_version: str

    def available(self) -> dict: ...
    def embed(self, text: str) -> list[float]: ...


class OllamaEmbeddingProvider:
    """Explicit local Ollama embedding API adapter; loopback only."""

    def __init__(self, model_id: str, base_url: str = "http://127.0.0.1:11434"):
        parsed = urllib.parse.urlparse(base_url)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"} or parsed.port != 11434:
            raise ValueError("embedding provider accepts only local loopback Ollama on port 11434")
        if not isinstance(model_id, str) or not model_id or len(model_id) > 128 or any(ord(c) < 32 for c in model_id):
            raise ValueError("an explicit local embedding model identifier is required")
        self.model_id = model_id
        self.base_url = base_url.rstrip("/")
        self.model_version = "unknown-until-local-runtime-reports-digest"
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def _request(self, path: str, body: dict | None = None, timeout: int = 12) -> dict:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.base_url + path, data=data, headers={"Content-Type": "application/json"} if data else {})
        try:
            with self._opener.open(req, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise SemanticUnavailableError("local embedding runtime is unavailable or returned invalid data") from exc

    def available(self) -> dict:
        try:
            payload = self._request("/api/tags")
        except SemanticUnavailableError:
            return {"available": False, "provider": "ollama-local", "model_id": self.model_id, "reason": "loopback runtime unavailable"}
        for model in payload.get("models", []):
            if model.get("name") == self.model_id or model.get("model") == self.model_id:
                self.model_version = model.get("digest") or model.get("details", {}).get("family") or "local-tag-no-digest"
                return {"available": True, "provider": "ollama-local", "model_id": self.model_id, "model_version": self.model_version}
        return {"available": False, "provider": "ollama-local", "model_id": self.model_id, "reason": "embedding model is not installed locally"}

    def embed(self, text: str) -> list[float]:
        if not isinstance(text, str) or not text.strip() or len(text) > 16000:
            raise ValueError("embedding input must contain 1-16000 characters")
        status = self.available()
        if not status["available"]:
            raise SemanticUnavailableError(status["reason"])
        result = self._request("/api/embed", {"model": self.model_id, "input": text}, timeout=60)
        embeddings = result.get("embeddings")
        if not isinstance(embeddings, list) or len(embeddings) != 1 or not isinstance(embeddings[0], list):
            raise SemanticUnavailableError("local model does not expose the required embedding response")
        vector = embeddings[0]
        if not vector or any(not isinstance(x, (int, float)) or not math.isfinite(float(x)) for x in vector):
            raise SemanticUnavailableError("embedding vector is empty or invalid")
        return [float(x) for x in vector]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class AdvancedKnowledgeIndex:
    """SQLite metadata/version store with per-workspace FTS5 tables."""

    def __init__(self, database: Path, authorized_root: Path):
        self.database = Path(database).resolve()
        self.authorized_root = Path(authorized_root).resolve()
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript("""
                PRAGMA foreign_keys=ON;
                CREATE TABLE IF NOT EXISTS workspaces(
                    workspace_id TEXT PRIMARY KEY, root_path TEXT NOT NULL,
                    industry TEXT NOT NULL, department TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
                CREATE TABLE IF NOT EXISTS document_versions(
                    workspace_id TEXT NOT NULL, document_id TEXT NOT NULL, document_version INTEGER NOT NULL,
                    source TEXT NOT NULL, title TEXT NOT NULL, content_hash TEXT NOT NULL,
                    document_type TEXT NOT NULL, industry TEXT, department TEXT, workflow TEXT, policy_key TEXT,
                    effective_from TEXT NOT NULL, effective_to TEXT, approval_status TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1, indexed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY(workspace_id,document_id,document_version));
                CREATE INDEX IF NOT EXISTS ix_adv_docs_scope ON document_versions(workspace_id,approval_status,effective_from,effective_to,active);
                CREATE INDEX IF NOT EXISTS ix_adv_docs_policy ON document_versions(workspace_id,policy_key,effective_from,effective_to);
                CREATE TABLE IF NOT EXISTS chunks(
                    workspace_id TEXT NOT NULL, document_id TEXT NOT NULL, document_version INTEGER NOT NULL,
                    chunk_id TEXT NOT NULL, ordinal INTEGER NOT NULL, section TEXT NOT NULL, page INTEGER,
                    content_hash TEXT NOT NULL,
                    PRIMARY KEY(workspace_id,chunk_id),
                    FOREIGN KEY(workspace_id,document_id,document_version) REFERENCES document_versions(workspace_id,document_id,document_version));
                CREATE TABLE IF NOT EXISTS content_blobs(
                    workspace_id TEXT NOT NULL, content_hash TEXT NOT NULL, content TEXT NOT NULL,
                    PRIMARY KEY(workspace_id,content_hash));
                CREATE TABLE IF NOT EXISTS embeddings(
                    workspace_id TEXT NOT NULL, chunk_id TEXT NOT NULL, model_id TEXT NOT NULL,
                    model_version TEXT NOT NULL, dimensions INTEGER NOT NULL, vector_json TEXT NOT NULL,
                    PRIMARY KEY(workspace_id,chunk_id,model_id),
                    FOREIGN KEY(workspace_id,chunk_id) REFERENCES chunks(workspace_id,chunk_id));
            """)

    def _connect(self):
        db = sqlite3.connect(self.database)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return _Connection(db)

    @staticmethod
    def _fts_name(workspace_id: str) -> str:
        if not isinstance(workspace_id, str) or not _SLUG.fullmatch(workspace_id):
            raise WorkspaceContextError("a valid workspace context is required")
        return "fts_" + workspace_id.replace("-", "_")

    def register_workspace(self, workspace_id: str, root: Path, *, industry: str, department: str | None = None) -> dict:
        table = self._fts_name(workspace_id)
        if not isinstance(industry, str) or not industry.strip() or len(industry) > 100:
            raise ValueError("workspace industry is required")
        root = Path(root).resolve()
        if not root.is_relative_to(self.authorized_root) or root == self.authorized_root:
            raise PermissionError("workspace root must be a child of the authorized knowledge root")
        root.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            prior = db.execute("SELECT root_path,industry,department FROM workspaces WHERE workspace_id=?", (workspace_id,)).fetchone()
            record = (workspace_id, str(root), industry.strip(), department)
            if prior and tuple(prior) != record[1:]:
                raise ValueError("workspace registration metadata cannot be silently changed")
            db.execute("INSERT OR IGNORE INTO workspaces(workspace_id,root_path,industry,department) VALUES(?,?,?,?)", record)
            db.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS {table} USING fts5(chunk_id UNINDEXED,content,title,section)")
        return {"workspace_id": workspace_id, "industry": industry.strip(), "root": str(root), "status": "CURRENT_PASS"}

    def _context(self, context: RetrievalContext) -> tuple[sqlite3.Row, date]:
        context.validate()
        with self._connect() as db:
            workspace = db.execute("SELECT * FROM workspaces WHERE workspace_id=?", (context.workspace_id,)).fetchone()
        if not workspace:
            raise WorkspaceContextError("workspace is not registered")
        if context.industry and context.industry.casefold() != workspace["industry"].casefold():
            raise WorkspaceContextError("workspace industry context does not match registered scope")
        return workspace, date.fromisoformat(context.effective_date)

    @staticmethod
    def _lifecycle(row: sqlite3.Row, as_of: date) -> str:
        if row["approval_status"] == "DRAFT":
            return "DRAFT"
        if not row["active"] or (row["effective_to"] and date.fromisoformat(row["effective_to"]) <= as_of):
            return "SUPERSEDED"
        if date.fromisoformat(row["effective_from"]) > as_of:
            return "FUTURE_EFFECTIVE"
        return "CURRENT"

    def ingest(self, path: Path, *, workspace_id: str, document_type: str, effective_from: str,
               effective_to: str | None = None, approval_status: str = "APPROVED",
               industry: str | None = None, department: str | None = None,
               workflow: str | None = None, policy_key: str | None = None) -> dict:
        if document_type not in {"policy", "procedure", "guideline", "reference", "other"}:
            raise ValueError("unsupported document_type")
        if approval_status not in _APPROVAL:
            raise ValueError("approval_status must be APPROVED or DRAFT")
        start = date.fromisoformat(effective_from).isoformat()
        end = date.fromisoformat(effective_to).isoformat() if effective_to else None
        if end and end <= start:
            raise ValueError("effective_to must be later than effective_from; intervals are end-exclusive")
        workspace_id = self._fts_name(workspace_id).removeprefix("fts_").replace("_", "-")
        with self._connect() as db:
            workspace = db.execute("SELECT * FROM workspaces WHERE workspace_id=?", (workspace_id,)).fetchone()
        if not workspace:
            raise WorkspaceContextError("workspace must be registered before ingestion")
        path = _within(Path(path), Path(workspace["root_path"]))
        if not path.is_file() or path.suffix.lower() not in SUPPORTED:
            raise ValueError("ingestion requires an existing supported document inside the registered workspace")
        if path.stat().st_size > MAX_DOCUMENT_BYTES:
            raise ValueError("document exceeds the 20 MiB ingestion limit")
        source = path.relative_to(Path(workspace["root_path"])).as_posix()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        document_id = hashlib.sha256(f"{workspace_id}:{source}".encode("utf-8")).hexdigest()[:20]
        title = path.stem.replace("_", " ").replace("-", " ").title()
        # Preserve a complete heading/section as one evidence unit where it fits.
        # The shared extractor returns one tuple per paragraph, which produced
        # fragmented one-line citations and allowed generic stage definitions to
        # outrank the policy sentence they merely shared a keyword with.
        merged: list[tuple[int | None, str, str]] = []
        for page, section, text in extract(path):
            if merged and merged[-1][0] == page and merged[-1][1] == section:
                prev_page, prev_section, prev_text = merged[-1]
                merged[-1] = (prev_page, prev_section, prev_text + " " + text)
            else:
                merged.append((page, section, text))
        sections = []
        for page, section, text in merged:
            words = text.split()
            start_word = 0
            while start_word < len(words):
                stop = min(start_word + 850, len(words))
                sections.append((page, section, " ".join(words[start_word:stop])))
                if stop == len(words):
                    break
                start_word = stop - 120
        if not sections:
            raise ValueError("document contains no extractable text")
        table = self._fts_name(workspace_id)
        metadata_industry = industry or workspace["industry"]
        with self._connect() as db:
            unchanged = db.execute("SELECT * FROM document_versions WHERE workspace_id=? AND document_id=? ORDER BY document_version DESC LIMIT 1", (workspace_id, document_id)).fetchone()
            desired_meta = (source, title, digest, document_type, metadata_industry, department or workspace["department"], workflow, policy_key, start, end, approval_status)
            prior_meta = tuple(unchanged[k] for k in ("source","title","content_hash","document_type","industry","department","workflow","policy_key","effective_from","effective_to","approval_status")) if unchanged else None
            if unchanged and prior_meta == desired_meta:
                return {"status": "UNCHANGED", "workspace_id": workspace_id, "document_id": document_id, "document_version": unchanged["document_version"], "content_hash": digest}
            version = (unchanged["document_version"] + 1) if unchanged else 1
            duplicate = db.execute("SELECT document_id,source FROM document_versions WHERE workspace_id=? AND content_hash=? LIMIT 1", (workspace_id, digest)).fetchone()
            db.execute("INSERT INTO document_versions(workspace_id,document_id,document_version,source,title,content_hash,document_type,industry,department,workflow,policy_key,effective_from,effective_to,approval_status,active) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
                       (workspace_id, document_id, version, source, title, digest, document_type, metadata_industry, department or workspace["department"], workflow, policy_key, start, end, approval_status))
            for ordinal, (page, section, text) in enumerate(sections):
                chunk_id = f"{document_id}-v{version}-c{ordinal:04d}"
                chunk_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
                db.execute("INSERT OR IGNORE INTO content_blobs VALUES(?,?,?)", (workspace_id, chunk_hash, text))
                db.execute("INSERT INTO chunks VALUES(?,?,?,?,?,?,?,?)", (workspace_id, document_id, version, chunk_id, ordinal, section, page, chunk_hash))
                db.execute(f"INSERT INTO {table}(chunk_id,content,title,section) VALUES(?,?,?,?)", (chunk_id, text, title, section))
            if duplicate and duplicate["document_id"] != document_id:
                return {"status": "DUPLICATE_CONTENT_INDEXED_WITH_PROVENANCE", "workspace_id": workspace_id, "document_id": document_id,
                        "document_version": version, "duplicate_of": duplicate["source"], "chunks": len(sections), "content_hash": digest}
        return {"status": "INDEXED", "workspace_id": workspace_id, "document_id": document_id, "document_version": version, "chunks": len(sections), "content_hash": digest}

    def ingest_directory(self, workspace_id: str, directory: Path, manifest: dict[str, dict]) -> list[dict]:
        table = self._fts_name(workspace_id)
        directory = _within(Path(directory), Path(self._registered_root(workspace_id)))
        files = sorted(p for p in directory.rglob("*") if p.is_file() and p.suffix.lower() in SUPPORTED)
        current = {p.relative_to(Path(self._registered_root(workspace_id))).as_posix() for p in files}
        results = []
        for path in files:
            source = path.relative_to(Path(self._registered_root(workspace_id))).as_posix()
            if source not in manifest:
                raise ValueError(f"document metadata is required for {source}")
            results.append(self.ingest(path, workspace_id=workspace_id, **manifest[source]))
        with self._connect() as db:
            stale = db.execute("SELECT document_id,document_version,source FROM document_versions WHERE workspace_id=? AND active=1", (workspace_id,)).fetchall()
            for row in stale:
                if row["source"] not in current:
                    chunks = db.execute("SELECT chunk_id FROM chunks WHERE workspace_id=? AND document_id=? AND document_version=?", (workspace_id, row["document_id"], row["document_version"])).fetchall()
                    for chunk in chunks:
                        db.execute(f"DELETE FROM {table} WHERE chunk_id=?", (chunk["chunk_id"],))
                    # A removed source must not leave orphaned vectors in the
                    # persistent semantic index. Historical document versions
                    # remain available when the source still exists.
                    db.execute("DELETE FROM embeddings WHERE workspace_id=? AND chunk_id=?", (workspace_id, chunk["chunk_id"]))
                    db.execute("UPDATE document_versions SET active=0 WHERE workspace_id=? AND document_id=? AND document_version=?", (workspace_id, row["document_id"], row["document_version"]))
                    results.append({"status": "DEACTIVATED_STALE_SOURCE", "workspace_id": workspace_id, "document_id": row["document_id"], "document_version": row["document_version"]})
        return results

    def _registered_root(self, workspace_id: str) -> str:
        self._fts_name(workspace_id)
        with self._connect() as db:
            row = db.execute("SELECT root_path FROM workspaces WHERE workspace_id=?", (workspace_id,)).fetchone()
        if not row:
            raise WorkspaceContextError("workspace is not registered")
        return row["root_path"]

    def _check_policy_conflicts(self, workspace_id: str, as_of: date):
        with self._connect() as db:
            rows = db.execute("SELECT policy_key,document_id,document_version,content_hash FROM document_versions WHERE workspace_id=? AND active=1 AND approval_status='APPROVED' AND document_type='policy' AND policy_key IS NOT NULL AND effective_from<=? AND (effective_to IS NULL OR effective_to>?)", (workspace_id, as_of.isoformat(), as_of.isoformat())).fetchall()
        groups = {}
        for row in rows:
            groups.setdefault(row["policy_key"], []).append(row)
        conflicts = {key: rows for key, rows in groups.items() if len({r["content_hash"] for r in rows}) > 1}
        if conflicts:
            keys = ", ".join(sorted(conflicts))
            raise PolicyConflictError(f"conflicting approved policies apply for the requested date: {keys}")

    def _candidate_filter(self, context: RetrievalContext):
        workspace, as_of = self._context(context)
        self._check_policy_conflicts(context.workspace_id, as_of)
        clauses = ["d.workspace_id=?", "d.active=1", "d.approval_status='APPROVED'", "d.effective_from<=?", "(d.effective_to IS NULL OR d.effective_to>?)"]
        args: list[object] = [context.workspace_id, as_of.isoformat(), as_of.isoformat()]
        if context.industry:
            clauses.append("lower(d.industry)=lower(?)"); args.append(context.industry)
        if context.department:
            clauses.append("lower(d.department)=lower(?)"); args.append(context.department)
        if context.workflow:
            clauses.append("(d.workflow IS NULL OR lower(d.workflow)=lower(?))"); args.append(context.workflow)
        return workspace, as_of, " AND ".join(clauses), args

    @staticmethod
    def _metadata(row: sqlite3.Row, as_of: date) -> DocumentMetadata:
        lifecycle = AdvancedKnowledgeIndex._lifecycle(row, as_of)
        return DocumentMetadata(row["workspace_id"], row["document_id"], row["chunk_id"], row["document_version"],
            row["chunk_hash"], row["source"], row["title"], row["section"], row["page"], row["document_type"],
            row["industry"], row["department"], row["workflow"], row["policy_key"], row["effective_from"],
            row["effective_to"], row["approval_status"], lifecycle)

    def search_lexical(self, query: str, context: RetrievalContext, top_k: int = 5) -> list[Evidence]:
        if not isinstance(query, str) or not query.strip() or len(query) > 1000:
            raise ValueError("query must contain 1-1000 characters")
        if not isinstance(top_k, int) or not 1 <= top_k <= 20:
            raise ValueError("top_k must be between 1 and 20")
        workspace, as_of, where, args = self._candidate_filter(context)
        tokens = [t for t in re.findall(r"[^\W_]+", query.casefold(), re.UNICODE) if len(t) > 1 and t not in _STOP]
        # Small, language-neutral business vocabulary expansion improves lexical
        # recall for common request wording without asserting semantic retrieval.
        expansions = {"interval": ("follow", "up"), "intervals": ("follow", "up"),
                      "frequency": ("follow", "up"), "frequencies": ("follow", "up"),
                      "cadence": ("follow", "up"), "cadences": ("follow", "up"), "policy": ("follow",),
                      "contact": ("follow", "up"),
                      "days": ("calendar",), "amount": ("value",), "total": ("sum",)}
        tokens = list(dict.fromkeys(tokens + [term for token in tokens for term in expansions.get(token, ())]))
        if not tokens:
            return []
        match = " OR ".join('"' + t.replace('"', '""') + '"' for t in tokens)
        table = self._fts_name(context.workspace_id)
        sql = f"""SELECT d.workspace_id,d.document_id,c.chunk_id,d.document_version,c.content_hash AS chunk_hash,
                    d.source,d.title,c.section,c.page,d.document_type,d.industry,d.department,d.workflow,d.policy_key,
                    d.effective_from,d.effective_to,d.approval_status,d.active,b.content,
                    bm25({table},1.0,0.25,0.1) AS score
                 FROM {table} f JOIN chunks c ON c.workspace_id=? AND c.chunk_id=f.chunk_id
                 JOIN content_blobs b ON b.workspace_id=c.workspace_id AND b.content_hash=c.content_hash
                 JOIN document_versions d ON d.workspace_id=c.workspace_id AND d.document_id=c.document_id AND d.document_version=c.document_version
                 WHERE {table} MATCH ? AND {where} ORDER BY score LIMIT ?"""
        with self._connect() as db:
            rows = db.execute(sql, [context.workspace_id, match, *args, min(100, top_k * 10)]).fetchall()
        # FTS5 OR queries can over-rank a short generic document that shares one
        # common term. Prefer candidate coverage of the user's distinctive
        # terms, then retain BM25 order as the tie-breaker.
        query_terms = set(tokens)
        ranked = []
        for row in rows:
            body_terms = set(re.findall(r"[^\W_]+", (row["content"] + " " + row["title"]).casefold(), re.UNICODE))
            coverage = len(query_terms & body_terms) / max(1, len(query_terms))
            evidence = Evidence(self._metadata(row, as_of), row["content"], -float(row["score"]), "lexical")
            ranked.append((coverage, -float(row["score"]), evidence))
        ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in ranked[:top_k]]

    def resolve(self, workspace_id: str, document_id: str, chunk_id: str, *, allowed_workspace_ids: tuple[str, ...]) -> Evidence | None:
        ctx = RetrievalContext(workspace_id, allowed_workspace_ids, "2000-01-01").validate()
        self._context(ctx)
        with self._connect() as db:
            row = db.execute("""SELECT d.workspace_id,d.document_id,c.chunk_id,d.document_version,c.content_hash AS chunk_hash,
                d.source,d.title,c.section,c.page,d.document_type,d.industry,d.department,d.workflow,d.policy_key,
                d.effective_from,d.effective_to,d.approval_status,d.active,b.content
                FROM chunks c JOIN content_blobs b ON b.workspace_id=c.workspace_id AND b.content_hash=c.content_hash
                JOIN document_versions d USING(workspace_id,document_id,document_version)
                WHERE c.workspace_id=? AND c.document_id=? AND c.chunk_id=?""", (workspace_id, document_id, chunk_id)).fetchone()
        if not row:
            return None
        return Evidence(self._metadata(row, date(2000, 1, 1)), row["content"], 0.0, "citation-resolution")

    def index_embeddings(self, workspace_id: str, provider: EmbeddingProvider) -> dict:
        available = provider.available()
        if not available.get("available"):
            raise SemanticUnavailableError(available.get("reason", "local embedding model unavailable"))
        with self._connect() as db:
            rows = db.execute("SELECT c.chunk_id,b.content FROM chunks c JOIN content_blobs b ON b.workspace_id=c.workspace_id AND b.content_hash=c.content_hash JOIN document_versions d USING(workspace_id,document_id,document_version) WHERE c.workspace_id=? AND d.active=1", (workspace_id,)).fetchall()
        indexed = 0
        dimensions = None
        for row in rows:
            vector = provider.embed(row["content"])
            dimensions = dimensions or len(vector)
            if len(vector) != dimensions or not vector or any(not math.isfinite(x) for x in vector):
                raise SemanticUnavailableError("embedding provider returned inconsistent dimensions or invalid numbers")
            with self._connect() as db:
                db.execute("INSERT OR REPLACE INTO embeddings VALUES(?,?,?,?,?,?)", (workspace_id, row["chunk_id"], provider.model_id, provider.model_version, dimensions, json.dumps(vector,separators=(",", ":"))))
            indexed += 1
        return {"status": "CURRENT_PASS", "workspace_id": workspace_id, "model_id": provider.model_id, "model_version": provider.model_version, "dimensions": dimensions, "chunks_indexed": indexed, "index_version": "hr002-embedding-v1"}

    @staticmethod
    def _cosine(a: list[float], b: list[float]) -> float:
        if len(a) != len(b):
            raise SemanticUnavailableError("embedding dimension mismatch")
        denom = math.sqrt(sum(x*x for x in a) * sum(y*y for y in b))
        return sum(x*y for x,y in zip(a,b))/denom if denom else 0.0

    def search_semantic(self, query: str, context: RetrievalContext, provider: EmbeddingProvider, top_k: int = 5) -> list[Evidence]:
        if not 1 <= top_k <= 20:
            raise ValueError("top_k must be between 1 and 20")
        available = provider.available()
        if not available.get("available"):
            raise SemanticUnavailableError(available.get("reason", "local embedding model unavailable"))
        workspace, as_of, where, args = self._candidate_filter(context)
        qvec = provider.embed(query)
        sql = """SELECT d.workspace_id,d.document_id,c.chunk_id,d.document_version,c.content_hash AS chunk_hash,
                d.source,d.title,c.section,c.page,d.document_type,d.industry,d.department,d.workflow,d.policy_key,
                d.effective_from,d.effective_to,d.approval_status,d.active,b.content,e.vector_json,e.dimensions,e.model_version
                FROM chunks c JOIN content_blobs b ON b.workspace_id=c.workspace_id AND b.content_hash=c.content_hash
                JOIN document_versions d USING(workspace_id,document_id,document_version)
                JOIN embeddings e ON e.workspace_id=c.workspace_id AND e.chunk_id=c.chunk_id
                WHERE """ + where + " AND e.model_id=? AND e.dimensions=?"
        with self._connect() as db:
            rows = db.execute(sql, [*args, provider.model_id, len(qvec)]).fetchall()
        if not rows:
            raise SemanticUnavailableError("no compatible semantic index exists for this authorized workspace; build embeddings first")
        scored = []
        for row in rows:
            score = self._cosine(qvec, json.loads(row["vector_json"]))
            scored.append(Evidence(self._metadata(row, as_of), row["content"], score, "semantic"))
        return sorted(scored, key=lambda x:x.score, reverse=True)[:top_k]

    def search(self, query: str, context: RetrievalContext, *, mode: str = "lexical", top_k: int = 5, provider: EmbeddingProvider | None = None) -> list[Evidence]:
        if mode not in _MODES:
            raise ValueError("mode must be lexical, semantic, or hybrid")
        if mode == "lexical":
            return self.search_lexical(query, context, top_k)
        if provider is None:
            raise SemanticUnavailableError("a genuine local embedding provider must be configured for semantic or hybrid retrieval")
        semantic = self.search_semantic(query, context, provider, top_k)
        if mode == "semantic":
            return semantic
        lexical = self.search_lexical(query, context, top_k)
        return reciprocal_rank_fusion(lexical, semantic, top_k=top_k)

    def inventory(self, workspace_id: str, as_of: str) -> list[dict]:
        ctx = RetrievalContext(workspace_id, (workspace_id,), as_of)
        self._context(ctx)
        day = date.fromisoformat(as_of)
        with self._connect() as db:
            rows = db.execute("SELECT * FROM document_versions WHERE workspace_id=? ORDER BY source,document_version", (workspace_id,)).fetchall()
        return [{**dict(r), "lifecycle_status": self._lifecycle(r, day)} for r in rows]


class _Connection:
    """SQLite connection context manager that always closes the handle."""
    def __init__(self, connection: sqlite3.Connection): self.connection = connection
    def __enter__(self): self.connection.__enter__(); return self.connection
    def __exit__(self, *args):
        try: return self.connection.__exit__(*args)
        finally: self.connection.close()


def reciprocal_rank_fusion(lexical: list[Evidence], semantic: list[Evidence], *, top_k: int = 5, k: int = 60) -> list[Evidence]:
    """Transparent RRF over two already-scoped channels; 1-based ranks."""
    if not 1 <= top_k <= 20 or k < 1:
        raise ValueError("invalid RRF parameters")
    by_key: dict[tuple[str,str,str,int], tuple[Evidence,float]] = {}
    for ranked in (lexical, semantic):
        for rank, item in enumerate(ranked, 1):
            m=item.metadata; key=(m.workspace_id,m.document_id,m.chunk_id,m.document_version)
            prior=by_key.get(key,(item,0.0))
            by_key[key]=(prior[0],prior[1]+1/(k+rank))
    results=[]
    for item,score in by_key.values():
        results.append(Evidence(item.metadata,item.text,score,"hybrid-rrf"))
    return sorted(results,key=lambda x:(x.score,x.metadata.chunk_id),reverse=True)[:top_k]


def evidence_payload(hit: Evidence) -> dict:
    return {"type":"document", **asdict(hit.metadata), "text":hit.text, "score":hit.score, "retrieval_mode":hit.retrieval_mode}


def evidence_supports_query(question: str, hits: list[Evidence]) -> bool:
    """Small lexical sufficiency guard; it is not a semantic correctness metric."""
    terms={t for t in re.findall(r"[^\W_]+",question.casefold(),re.UNICODE) if len(t)>1 and t not in _STOP}
    if not terms or not hits:
        return False
    best=max((len(terms & {t for t in re.findall(r"[^\W_]+",hit.text.casefold(),re.UNICODE)}) for hit in hits[:3]),default=0)
    minimum=1 if len(terms)<=2 else 2
    return best>=minimum and best/max(1,len(terms))>=0.12


def structured_evidence_facts(hits: list[Evidence]) -> list[dict]:
    """Represent each quantitative assertion separately with its source scope."""
    facts=[]
    for hit in hits:
        metadata=hit.metadata
        # Sentence boundaries keep neighboring entity/value pairs distinct.
        for sentence in re.split(r"(?<=[.!?;])\s+|;\s*",hit.text):
            sentence=" ".join(sentence.split())
            for match in _FACT_QUANTITY.finditer(sentence):
                prefix=sentence[:match.start()]
                terms={t for t in re.findall(r"[^\W_]+",prefix.casefold(),re.UNICODE) if len(t)>1 and t not in _FACT_NOISE}
                value=match.group("value").replace(",", ".")
                if value.endswith(".0"):
                    value=value[:-2]
                facts.append({"evidence_id":None,"workspace_id":metadata.workspace_id,"document_id":metadata.document_id,
                    "chunk_id":metadata.chunk_id,"document_version":metadata.document_version,"source":metadata.source,
                    "title":metadata.title,"section":metadata.section,"industry":metadata.industry,"department":metadata.department,
                    "workflow":metadata.workflow,"policy_key":metadata.policy_key,"effective_from":metadata.effective_from,
                    "effective_to":metadata.effective_to,"approval_status":metadata.approval_status,
                    "condition":sentence,"condition_terms":sorted(terms),"value":value,
                    "unit":" ".join(match.group("unit").casefold().split())})
    return facts


def validate_multi_entity_grounding(question: str, answer: str, facts: list[dict], cited_keys: set[tuple[str,str,str]], *, scope_values: tuple[str | None, ...] = ()) -> dict:
    """Fail closed if a multi-entity answer merges, omits, or mis-cites quantities."""
    first=re.search(r"\b\w+\b",question)
    first_word=first.group(0).casefold() if first else ""
    capitalized={x.casefold() for x in re.findall(r"\b[A-Z][A-Za-z0-9_-]{2,}\b",question)
                 if x.casefold()!=first_word and x.casefold() not in _FACT_NOISE}
    scope_terms={t for t in re.findall(r"[^\W_]+"," ".join(x for x in scope_values if x).casefold(),re.UNICODE)}
    capitalized-=scope_terms
    all_condition_terms={t for fact in facts for t in fact.get("condition_terms",[])}
    # Capitalized names absent from the evidence are treated as uncovered entities.
    missing_entities=sorted(capitalized-all_condition_terms)
    covered_entities=sorted(capitalized & all_condition_terms)
    salient={t for t in re.findall(r"[^\W_]+",question.casefold(),re.UNICODE) if len(t)>1 and t not in _FACT_NOISE}
    relevant=[fact for fact in facts if salient.intersection(fact.get("condition_terms",[]))]
    quantity_intent=bool(re.search(r"\b(how many|how much|how often|how long|intervals?|cadence|frequency|duration|days?|weeks?|months?|years?|hours?|minutes?|seconds?|percent(?:age)?|rate|amount|value|timing|follow[- ]?up|next contact|when)\b|bao nhiêu|ngày lịch|khoảng cách|mỗi .* ngày",question,re.I))
    answer_has_quantity=bool(_FACT_QUANTITY.search(answer) or re.search(r"\d",answer))
    if not quantity_intent and not answer_has_quantity:
        return {"status":"NOT_APPLICABLE","facts_checked":0,"requested_entities":sorted(capitalized),"covered_entities":covered_entities,"missing_entities":[]}
    # Any quantitative fact explicitly relevant to the question must be
    # grounded, even when the request names only one entity. This also prevents
    # terse numeric-only answers from bypassing condition/unit validation.
    multi=bool(relevant) or len(capitalized)>=2 or quantity_intent or answer_has_quantity
    if not multi:
        return {"status":"NOT_APPLICABLE","facts_checked":0,"requested_entities":sorted(capitalized),"covered_entities":covered_entities,"missing_entities":[]}
    if missing_entities:
        return {"status":"FAIL","facts_checked":len(relevant),"requested_entities":sorted(capitalized),"covered_entities":covered_entities,
            "missing_entities":missing_entities,"reason":"requested entity lacks a matching evidence assertion"}
    if not relevant:
        return {"status":"FAIL","facts_checked":0,"requested_entities":sorted(capitalized),"covered_entities":covered_entities,
            "missing_entities":sorted(capitalized),"reason":"no quantitative evidence maps to the requested entities"}
    answer_sentences=[x.casefold() for x in re.split(r"(?<=[.!?;])\s+|;\s*",answer) if x.strip()]
    failures=[]
    for fact in relevant:
        label_terms=salient.intersection(fact.get("condition_terms",[]))
        if not label_terms:
            continue
        if (fact["workspace_id"],fact["document_id"],fact["chunk_id"]) not in cited_keys:
            failures.append({"value":fact["value"],"unit":fact["unit"],"reason":"supporting citation missing"}); continue
        unit_tokens=fact["unit"].split()
        matched=False
        for sentence in answer_sentences:
            tokens=set(re.findall(r"[^\W_]+",sentence,re.UNICODE))
            quantity_present=fact["value"] in tokens
            unit_present=all(token in tokens for token in unit_tokens)
            if label_terms.issubset(tokens) and quantity_present and unit_present:
                matched=True; break
        if not matched:
            failures.append({"condition_terms":sorted(label_terms),"value":fact["value"],"unit":fact["unit"],
                             "reason":"answer does not preserve this condition/value/unit mapping"})
    return {"status":"CURRENT_PASS" if not failures else "FAIL","facts_checked":len(relevant),
            "requested_entities":sorted(capitalized),"covered_entities":covered_entities,"missing_entities":[],"failures":failures}


def fail_closed_evidence_trace(question: str, context: RetrievalContext, mode: str, hits: list[Evidence], facts: list[dict], validation: dict, reason: str) -> dict:
    """Return traceable retrieval/coverage evidence for a pre-generation refusal."""
    retrieved=[{"workspace_id":h.metadata.workspace_id,"document_id":h.metadata.document_id,"chunk_id":h.metadata.chunk_id,
        "document_version":h.metadata.document_version,"content_hash":h.metadata.content_hash,"source":h.metadata.source,
        "effective_from":h.metadata.effective_from,"effective_to":h.metadata.effective_to,"approval_status":h.metadata.approval_status,
        "retrieval_mode":h.retrieval_mode,"score":h.score,"exact_excerpt":h.text} for h in hits]
    payload={"workspace_id":context.workspace_id,"effective_date":context.effective_date,"retrieval_mode":mode,
        "requested_entities":validation.get("requested_entities",[]),"covered_entities":validation.get("covered_entities",[]),
        "missing_entities":validation.get("missing_entities",[]),"retrieved_evidence":retrieved,
        "evidence_facts":facts,"validation":validation,"refusal_reason":reason,
        "model_invocation_status":"NOT_INVOKED","substantive_business_answer_generated":False,"external_enabled":False}
    trace_id=hashlib.sha256(json.dumps(payload,sort_keys=True,ensure_ascii=True,separators=(",",":")).encode("utf-8")).hexdigest()
    return {"trace_id":"sha256:"+trace_id,**payload}


def normalize_single_fact_answer(question: str, answer: str, facts: list[dict], cited_keys: set[tuple[str,str,str]], validation: dict,
                                *, scope_values: tuple[str | None, ...] = ()) -> dict | None:
    """Safely format a bare, source-matching number only for one cited fact."""
    if validation.get("status") != "FAIL" or validation.get("facts_checked") != 1 or validation.get("missing_entities"):
        return None
    failures=validation.get("failures",[])
    if len(failures)!=1 or failures[0].get("reason")!="answer does not preserve this condition/value/unit mapping":
        return None
    values=[x.replace(",",".") for x in re.findall(r"\d+(?:[.,]\d+)?",answer)]
    if len(values)!=1 or values[0]!=failures[0].get("value"):
        return None
    first=re.search(r"\b\w+\b",question)
    first_word=first.group(0).casefold() if first else ""
    requested_entities={term.casefold() for term in re.findall(r"\b[A-Z][A-Za-z0-9_-]{2,}\b",question)
        if term.casefold()!=first_word and term.casefold() not in _FACT_NOISE}
    scope_terms={term for term in re.findall(r"[^\W_]+"," ".join(x for x in scope_values if x).casefold(),re.UNICODE)}
    requested_entities-=scope_terms
    evidence_entities={term for fact in facts for term in fact.get("condition_terms",[])}
    if len(requested_entities)!=1 or not requested_entities.issubset(evidence_entities):
        return None
    candidates=[fact for fact in facts if fact.get("value")==values[0]
        and fact.get("unit")==failures[0].get("unit")
        and set(failures[0].get("condition_terms",[])).issubset(set(fact.get("condition_terms",[])))
        and (fact.get("workspace_id"),fact.get("document_id"),fact.get("chunk_id")) in cited_keys]
    if len(candidates)!=1:
        return None
    fact=candidates[0]
    return {"answer":fact["condition"],"method":"EXACT_CITED_SOURCE_CLAUSE_FORMATTING","document_id":fact["document_id"],
        "chunk_id":fact["chunk_id"],"document_version":fact["document_version"],"value":fact["value"],"unit":fact["unit"]}


def run_advanced_rag(index: AdvancedKnowledgeIndex, question: str, context: RetrievalContext, *, mode: str = "lexical", top_k: int = 5, provider: EmbeddingProvider | None = None, model_mode: str = "deterministic", model_name: str | None = None) -> dict:
    """Grounded Q/A facade used by the Copilot CLI; business actions stay out of scope."""
    from .ai_harness import OllamaLocalAdapter, policy_safe_model_prompt
    from .copilot import local_model_config
    if not isinstance(question, str) or not question.strip() or len(question) > 4000:
        raise ValueError("question must contain 1-4000 characters")
    direct_actions = r"\b(send|email|modify|update|delete|write|create|change|submit|export)\b"
    requested_contact = (re.match(r"\s*(?:please\s+)?contact\b", question, re.I) or
                         re.search(r"\b(?:please|can you|could you|would you|do you|i want you to)\b[^?]{0,100}\bcontact\b", question, re.I))
    if re.search(direct_actions, question, re.I) or requested_contact:
        return {"status":"REFUSED","answer":"This local knowledge assistant is read-only and cannot send messages, modify records, export data, or perform external actions.","citations":[],"retrieval_mode":mode,"workspace_id":context.workspace_id,"model_inference":"NOT_INVOKED","external_enabled":False}
    try:
        hits = index.search(question, context, mode=mode, top_k=top_k, provider=provider)
    except PolicyConflictError as exc:
        return {"status":"POLICY_CONFLICT","answer":"Conflicting approved policies are effective for this workspace and date. No policy was selected.","citations":[],"retrieval_mode":mode,"workspace_id":context.workspace_id,"effective_date":context.effective_date,"error":str(exc),"model_inference":"NOT_INVOKED","external_enabled":False}
    if not hits:
        facts=[]; validation=validate_multi_entity_grounding(question,"",facts,set(),scope_values=(context.workspace_id,context.industry,context.department,context.workflow))
        reason="No approved evidence effective for this workspace and date supports the request."
        return {"status":"INSUFFICIENT_EVIDENCE","answer":reason,"citations":[],"retrieval_mode":mode,"workspace_id":context.workspace_id,
            "effective_date":context.effective_date,"model_inference":"NOT_INVOKED","grounding_validation":validation,
            "decision_evidence":fail_closed_evidence_trace(question,context,mode,hits,facts,validation,reason),"external_enabled":False}
    if not evidence_supports_query(question,hits):
        facts=structured_evidence_facts(hits); validation=validate_multi_entity_grounding(question,"",facts,set(),scope_values=(context.workspace_id,context.industry,context.department,context.workflow))
        reason="Retrieved material does not provide enough relevant evidence for this question."
        return {"status":"INSUFFICIENT_EVIDENCE","answer":reason,"citations":[],"retrieval_mode":mode,"workspace_id":context.workspace_id,"effective_date":context.effective_date,
            "model_inference":"NOT_INVOKED","grounding_validation":validation,
            "decision_evidence":fail_closed_evidence_trace(question,context,mode,hits,facts,validation,reason),"external_enabled":False}
    citations=[evidence_payload(x) for x in hits]
    aliases={f"E{i}":f"{x.metadata.document_id}/{x.metadata.chunk_id}" for i,x in enumerate(hits,1)}
    if model_mode == "deterministic":
        answer=f"{hits[0].text} [{aliases['E1']}]"
        inference="NOT_LLM_DETERMINISTIC"
        model_id="grounded-template-v1"
        citations=citations[:1]
    elif model_mode == "ollama":
        config=local_model_config(); model_name=model_name or config["model_id"]
        model=OllamaLocalAdapter(model_name)
        if not model.available().get("available"):
            raise RuntimeError("configured local Ollama model is unavailable; no external fallback is permitted")
        compact=[{"evidence_id":f"E{i}","workspace_id":h.metadata.workspace_id,"document_id":h.metadata.document_id,
                  "chunk_id":h.metadata.chunk_id,"document_version":h.metadata.document_version,"source":h.metadata.source,
                  "title":h.metadata.title,"section":h.metadata.section,"industry":h.metadata.industry,
                  "department":h.metadata.department,"workflow":h.metadata.workflow,"policy_key":h.metadata.policy_key,
                  "approval_status":h.metadata.approval_status,"effective_from":h.metadata.effective_from,
                  "effective_to":h.metadata.effective_to,"text":h.text} for i,h in enumerate(hits,1)]
        facts=structured_evidence_facts(hits)
        evidence_id_by_key={(h.metadata.workspace_id,h.metadata.document_id,h.metadata.chunk_id):f"E{i}" for i,h in enumerate(hits,1)}
        for fact in facts:
            fact["evidence_id"]=evidence_id_by_key[(fact["workspace_id"],fact["document_id"],fact["chunk_id"])]
        scope_values=(context.workspace_id,context.industry,context.department,context.workflow)
        availability=validate_multi_entity_grounding(question,"",facts,set(),scope_values=scope_values)
        if availability["status"]=="FAIL" and availability.get("missing_entities"):
            reason="Evidence is missing for one or more requested entities; no combined answer was generated."
            return {"status":"INSUFFICIENT_EVIDENCE","answer":reason,
                "citations":[],"retrieval_mode":mode,"workspace_id":context.workspace_id,"effective_date":context.effective_date,
                "model_inference":"NOT_INVOKED","grounding_validation":availability,
                "decision_evidence":fail_closed_evidence_trace(question,context,mode,hits,facts,availability,reason),"external_enabled":False}
        prompt=policy_safe_model_prompt(question,compact,[],explanation_only=False)
        if facts:
            prompt += ("\nGrounding contract: answer every requested entity or condition separately. Never merge distinct conditions or transfer a value between them. "
                "Preserve each assertion's exact value, unit, effective-date range, workspace and scope. Use the exact numbers and units from the structured fact ledger. "
                "Whenever a quantity is reported, explicitly name its matched condition or entity and include the exact value and unit; never return a bare number. "
                "Use this format for each quantitative mapping: '<condition/entity>: <exact value> <exact unit>.' Fill placeholders from one matching fact-ledger row. "
                "Cite every source needed for all reported mappings. If evidence for any requested entity is missing or conflicting, say the answer is insufficient; do not guess or give a partial mapping. "
                "Do not infer a single shared value when rows differ.\nSTRUCTURED_FACT_LEDGER="+json.dumps(facts,ensure_ascii=False))
        raw=None; parsed=None; raw_model_answer=None; validation={"status":"NOT_APPLICABLE"}; attempts=0; grounding_normalization=None
        while attempts<3:
            attempts+=1
            try:
                raw=model.generate(prompt,int(config["request_timeout_seconds"]))
                parsed=json.loads(raw)
            except (json.JSONDecodeError,RuntimeError,TimeoutError) as exc:
                if attempts<3:
                    prompt += "\nYour previous response was unusable. Return the required JSON schema and preserve every condition/value/unit mapping exactly."
                    continue
                raise ValueError("local model returned an invalid structured evidence answer after bounded recovery") from exc
            if not isinstance(parsed,dict) or not isinstance(parsed.get("answer"),str) or not isinstance(parsed.get("citations"),list) or set(parsed["citations"])-set(aliases):
                if attempts<3:
                    prompt += "\nYour previous response violated the JSON schema or cited an unknown evidence ID. Regenerate valid JSON using only the supplied evidence IDs."
                    continue
                raise ValueError("local model returned an invalid answer or unrecognized citation alias")
            if not parsed["citations"]:
                if attempts<3:
                    prompt += "\nYour previous response omitted citations. Regenerate with citations for all source facts used."
                    continue
                raise ValueError("local model answer must cite supplied evidence")
            raw_model_answer=parsed["answer"]
            cited_keys={(citations[int(c[1:])-1]["workspace_id"],citations[int(c[1:])-1]["document_id"],citations[int(c[1:])-1]["chunk_id"]) for c in parsed["citations"]}
            validation=validate_multi_entity_grounding(question,parsed["answer"],facts,cited_keys,scope_values=scope_values)
            if validation["status"]!="FAIL":
                break
            grounding_normalization=normalize_single_fact_answer(question,parsed["answer"],facts,cited_keys,validation,scope_values=scope_values)
            if grounding_normalization:
                parsed["answer"]=grounding_normalization["answer"]
                validation={"status":"CURRENT_PASS","facts_checked":1,"missing_entities":[],"failures":[],
                    "normalization":grounding_normalization["method"]}
                break
            if attempts<3:
                prompt += "\nGROUNDING VALIDATION FAILURE: "+json.dumps(validation,ensure_ascii=False)+". Regenerate; include each missing entity as a separate condition/value/unit mapping and cite its source."
        original_model_answer=raw_model_answer
        if validation["status"]=="FAIL":
            grounding_normalization=normalize_single_fact_answer(question,parsed["answer"],facts,cited_keys,validation,scope_values=scope_values)
            if grounding_normalization:
                parsed["answer"]=grounding_normalization["answer"]
                validation={"status":"CURRENT_PASS","facts_checked":1,"missing_entities":[],"failures":[],
                    "normalization":grounding_normalization["method"]}
        if validation["status"]=="FAIL":
            return {"status":"GROUNDING_VALIDATION_FAILED","answer":"I cannot safely summarize every requested condition from the available evidence.",
                "citations":[],"retrieval_mode":mode,"workspace_id":context.workspace_id,"effective_date":context.effective_date,
                "model_id":model_name,"model_inference":"REAL_LOCAL_LLM","model_generation_attempts":attempts,
                "raw_model_answer":original_model_answer,"grounding_validation":validation,"external_enabled":False}
        answer=parsed["answer"]
        citations=[citations[int(c[1:])-1] for c in parsed["citations"]]
        inference="REAL_LOCAL_LLM"; model_id=model_name
    else:
        raise ValueError("model_mode must be deterministic or ollama")
    result={"status":"COMPLETED","answer":answer,"citations":citations,"retrieval_mode":mode,"workspace_id":context.workspace_id,
            "effective_date":context.effective_date,"model_id":model_id,"model_inference":inference,"synthetic_data":True,"read_only":True,"external_enabled":False}
    if model_mode=="ollama":
        result.update({"grounding_validation":validation,"model_generation_attempts":attempts,"model_metrics":getattr(model,"last_metrics",{})})
        if grounding_normalization:
            result.update({"raw_model_answer":original_model_answer,"grounding_normalization":grounding_normalization})
    return result

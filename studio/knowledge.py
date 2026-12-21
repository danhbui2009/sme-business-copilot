"""Local, deterministic document ingestion and FTS5 retrieval."""
from __future__ import annotations

import hashlib
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

MAX_DOCUMENT_BYTES = 20 * 1024 * 1024
SUPPORTED = {".txt", ".md", ".pdf", ".docx"}


@dataclass(frozen=True)
class Evidence:
    document_id: str
    chunk_id: str
    title: str
    source: str
    section: str
    page: int | None
    text: str
    rank: float


def _within(path: Path, root: Path) -> Path:
    root, path = root.resolve(), path.resolve()
    if not path.is_relative_to(root):
        raise PermissionError("document path is outside the configured workspace")
    return path


def extract(path: Path) -> list[tuple[int | None, str, str]]:
    suffix = path.suffix.lower()
    if suffix not in SUPPORTED:
        raise ValueError(f"unsupported document type: {suffix}")
    if path.stat().st_size > MAX_DOCUMENT_BYTES:
        raise ValueError("document exceeds the 20 MiB ingestion limit")
    if suffix in {".txt", ".md"}:
        raw = path.read_text(encoding="utf-8-sig")
        sections, current = [], "Introduction"
        for line in raw.splitlines():
            match = re.match(r"^#{1,6}\s+(.+?)\s*$", line)
            if match:
                current = match.group(1)
            elif line.strip():
                sections.append((None, current, line.strip()))
        return sections
    if suffix == ".pdf":
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError

        out = []
        try:
            with path.open("rb") as stream:
                doc = PdfReader(stream, strict=True)
                if doc.is_encrypted:
                    raise ValueError("encrypted PDFs are not supported")
                for index, page in enumerate(doc.pages, 1):
                    text = (page.extract_text() or "").strip()
                    if text:
                        out.append((index, f"Page {index}", text))
        except (PdfReadError, OSError, EOFError) as exc:
            raise ValueError("unable to read PDF") from exc
        if not out:
            raise ValueError("PDF contains no extractable text; scanned OCR is not supported")
        return out
    from docx import Document
    doc = Document(path)
    current, out = "Introduction", []
    for paragraph in doc.paragraphs:
        if not paragraph.text.strip():
            continue
        style = paragraph.style.name.lower() if paragraph.style else ""
        if "heading" in style:
            current = paragraph.text.strip()
        else:
            out.append((None, current, paragraph.text.strip()))
    return out


class KnowledgeIndex:
    def __init__(self, database: Path, workspace_root: Path, workspace_id: str = "sme-business-copilot"):
        if not isinstance(workspace_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}", workspace_id):
            raise ValueError("workspace_id must be a safe local project slug")
        self.database = Path(database).resolve()
        self.workspace_root = Path(workspace_root).resolve()
        self.workspace_id = workspace_id
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS documents(
                    workspace_id TEXT NOT NULL, document_id TEXT NOT NULL, source TEXT NOT NULL,
                    title TEXT NOT NULL, sha256 TEXT NOT NULL, version INTEGER NOT NULL,
                    PRIMARY KEY(workspace_id, document_id));
                CREATE TABLE IF NOT EXISTS chunks(
                    workspace_id TEXT NOT NULL, document_id TEXT NOT NULL, chunk_id TEXT NOT NULL,
                    source TEXT NOT NULL, title TEXT NOT NULL, section TEXT NOT NULL,
                    page INTEGER, content TEXT NOT NULL,
                    PRIMARY KEY(workspace_id, chunk_id));
                CREATE VIRTUAL TABLE IF NOT EXISTS chunk_search USING fts5(
                    workspace_id UNINDEXED, chunk_id UNINDEXED, content, title, section);
            """)

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.database)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _chunks(page, section, text, size=850, overlap=120):
        words = text.split()
        if not words:
            return []
        result, start = [], 0
        while start < len(words):
            end = min(start + size, len(words))
            result.append((page, section, " ".join(words[start:end])))
            if end == len(words):
                break
            start = end - overlap
        return result

    def ingest(self, path: Path) -> dict:
        path = _within(Path(path), self.workspace_root)
        if not path.is_file():
            raise ValueError("document file does not exist")
        try:
            source = path.relative_to(self.workspace_root).as_posix()
        except ValueError as exc:
            raise PermissionError("document must be inside workspace") from exc
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        document_id = hashlib.sha256(f"{self.workspace_id}:{source}".encode()).hexdigest()[:20]
        title = path.stem.replace("_", " ").replace("-", " ").title()
        chunks = self._chunkses(extract(path))
        with self._connect() as db:
            prior = db.execute("SELECT sha256,version FROM documents WHERE workspace_id=? AND document_id=?", (self.workspace_id, document_id)).fetchone()
            if prior and prior["sha256"] == digest:
                return {"status": "UNCHANGED", "document_id": document_id, "chunks": db.execute("SELECT count(*) FROM chunks WHERE workspace_id=? AND document_id=?", (self.workspace_id, document_id)).fetchone()[0], "sha256": digest}
            duplicate = db.execute("SELECT document_id,source FROM documents WHERE workspace_id=? AND sha256=? AND document_id<>? LIMIT 1", (self.workspace_id, digest, document_id)).fetchone()
            version = (prior["version"] + 1) if prior else 1
            db.execute("DELETE FROM chunk_search WHERE workspace_id=? AND chunk_id IN (SELECT chunk_id FROM chunks WHERE workspace_id=? AND document_id=?)", (self.workspace_id, self.workspace_id, document_id))
            db.execute("DELETE FROM chunks WHERE workspace_id=? AND document_id=?", (self.workspace_id, document_id))
            db.execute("INSERT OR REPLACE INTO documents VALUES(?,?,?,?,?,?)", (self.workspace_id, document_id, source, title, digest, version))
            for ordinal, (page, section, content) in enumerate(chunks):
                chunk_id = f"{document_id}-v{version}-c{ordinal:04d}"
                db.execute("INSERT INTO chunks VALUES(?,?,?,?,?,?,?,?)", (self.workspace_id, document_id, chunk_id, source, title, section, page, content))
                db.execute("INSERT INTO chunk_search VALUES(?,?,?,?,?)", (self.workspace_id, chunk_id, content, title, section))
        result = {"status": "DUPLICATE" if duplicate else "INDEXED", "document_id": document_id, "chunks": len(chunks), "sha256": digest, "version": version}
        if duplicate:
            result["duplicate_of"] = duplicate["source"]
        return result

    @staticmethod
    def _chunkses(sections):
        out = []
        for page, section, text in sections:
            out.extend(KnowledgeIndex._chunks(page, section, text))
        return out

    def ingest_directory(self, directory: Path) -> list[dict]:
        directory = _within(Path(directory), self.workspace_root)
        if not directory.is_dir():
            raise ValueError("document directory does not exist")
        files = [path for path in sorted(directory.rglob("*")) if path.is_file() and path.suffix.lower() in SUPPORTED]
        prefix = directory.relative_to(self.workspace_root).as_posix().rstrip("/") + "/"
        current = {path.relative_to(self.workspace_root).as_posix() for path in files}
        with self._connect() as db:
            stale = [row["document_id"] for row in db.execute("SELECT document_id,source FROM documents WHERE workspace_id=? AND source LIKE ?", (self.workspace_id, prefix + "%")) if row["source"] not in current]
            for document_id in stale:
                db.execute("DELETE FROM chunk_search WHERE workspace_id=? AND chunk_id IN (SELECT chunk_id FROM chunks WHERE workspace_id=? AND document_id=?)", (self.workspace_id, self.workspace_id, document_id))
                db.execute("DELETE FROM chunks WHERE workspace_id=? AND document_id=?", (self.workspace_id, document_id))
                db.execute("DELETE FROM documents WHERE workspace_id=? AND document_id=?", (self.workspace_id, document_id))
        return [self.ingest(path) for path in files]

    def search(self, query: str, top_k: int = 5, metadata: dict | None = None) -> list[Evidence]:
        if not isinstance(query, str) or not query.strip() or len(query) > 1000:
            raise ValueError("query must contain 1-1000 characters")
        if not 1 <= top_k <= 20:
            raise ValueError("top_k must be between 1 and 20")
        if metadata and set(metadata) - {"source", "document_id"}:
            raise ValueError("unsupported retrieval metadata filter")
        terms = [term for term in re.findall(r"\w+", query.lower()) if len(term) > 2 and term not in {"what", "when", "where", "which", "who", "does", "this", "that", "with", "from", "into", "our", "the", "and", "for", "are", "how", "can", "you", "your", "under", "have", "has", "was", "were", "all", "not", "tell", "about", "show", "me"}]
        if not terms:
            return []
        match = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)
        sql = """SELECT c.*, bm25(chunk_search, 0, 0, 1, 0.15, 0.15) AS score
                 FROM chunk_search JOIN chunks c USING(workspace_id,chunk_id)
                 WHERE chunk_search MATCH ? AND c.workspace_id=?"""
        args = [match, self.workspace_id]
        if metadata and metadata.get("source"):
            source = str(metadata["source"]).replace("\\", "/").lstrip("/")
            if "/" not in source:
                source = "documents/" + source
            sql += " AND c.source=?"; args.append(source)
        if metadata and metadata.get("document_id"):
            sql += " AND c.document_id=?"; args.append(metadata["document_id"])
        sql += " ORDER BY score LIMIT ?"; args.append(top_k)
        with self._connect() as db:
            rows = db.execute(sql, args).fetchall()
        return [Evidence(row["document_id"], row["chunk_id"], row["title"], row["source"], row["section"], row["page"], row["content"], float(row["score"])) for row in rows]

    def resolve(self, document_id: str, chunk_id: str) -> Evidence | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM chunks WHERE workspace_id=? AND document_id=? AND chunk_id=?", (self.workspace_id, document_id, chunk_id)).fetchone()
        return Evidence(row["document_id"], row["chunk_id"], row["title"], row["source"], row["section"], row["page"], row["content"], 0.0) if row else None

    def documents(self) -> list[dict]:
        with self._connect() as db:
            return [dict(row) for row in db.execute("SELECT document_id,source,title,sha256,version FROM documents WHERE workspace_id=? ORDER BY source", (self.workspace_id,))]

# SME Business Copilot

A local-first SME decision-support implementation combining lexical retrieval, deterministic business metrics, and business rules. The canonical runtime code is drawn from Personal AI Product Studio (PAIPS); this package contains source, synthetic workspace examples, and selected tests rather than PAIPS operational state.

## Business problem

SMEs need answers that connect approved business documents with current sales records while showing the source and calculation behind each claim.

## Implemented capabilities

- Local document ingestion and SQLite FTS5 lexical retrieval with source citations
- PDF text extraction and page-number citations through pypdf; scanned-PDF OCR is not supported
- CSV/XLSX sales dataset validation and deterministic KPI calculations
- Follow-up priority rules driven by retrieved policy definitions
- Grounded answer workflow with an offline deterministic adapter and optional local Ollama adapter
- Synthetic B2B sales, insurance, and hospitality workspace packs

## Architecture and data flow

`studio/knowledge.py` indexes local documents; `studio/business_data.py` validates records and calculates KPIs; `studio/ai_harness.py` constrains tools and evidence; `studio/copilot.py` coordinates retrieval, business data, and answer synthesis. Synthetic workspace material lives under `projects/sme-business-copilot/`. No network connector is enabled by default.

## Setup

Python 3.11 or newer, from this directory:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
python -m studio copilot init
python -m studio copilot ingest
python -m studio copilot rag-init
```

Ask a synthetic workspace question:

```powershell
python -m studio copilot ask "What is the total value of open sales opportunities?"
```

## Example input and output

The local smoke question `What is the total value of open sales opportunities?` returns `$224,000.00 USD` from 12 synthetic opportunities with a dataset citation. The output marks the answer read-only and external actions disabled.

## Tests

```powershell
python -m pytest -q tests
```

Current result: **71 passed** in a fresh Python 3.11 environment after running `copilot init`, `copilot ingest`, and `copilot rag-init` to build local synthetic indexes. This includes two-page PDF extraction and page citations, malformed PDF rejection, retrieval, deterministic business data, tool authorization, and grounding tests. Verification command: `python -m pytest -q tests` (exit 0).

## Limitations and trust boundaries

Retrieval is lexical (SQLite FTS5), not embedding-based. PDF support uses pypdf to extract text and page numbers; it does not render pages or run OCR. The default adapter is deterministic and not an LLM. Optional Ollama use is local loopback only and was not required for this verification. All packaged workspace data is synthetic. There is no live CRM or Google Workspace integration, network deployment, or production security claim. The selected files omit PAIPS registry state, logs, model evidence, local databases, and operational configuration. Original project source is licensed under MIT. Third-party packages and materials retain their own notices and terms.

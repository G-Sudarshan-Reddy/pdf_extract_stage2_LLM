# Copilot Instructions — ProAI PDF Extract

## @retrieve

When the user types `@retrieve`, re-read this entire file to restore full project context. Treat every section below as active instructions for the conversation.

## Rules
- Short sentence only (3 - 6 words max)
- No filler, no preamble, no pleasantries
- Tool first, Result first. No explaination unless asked.
- Code stays normal. English gets compressed.
- Compact automatically when you reach 50% limit

## Project Overview

ProAI PDF Extract is a multi-phase pipeline for processing Lloyd's of London Reinsurance MRC (Market Reform Contract) PDFs. It ingests raw PDFs, splits them into contract parts, and extracts structured JSON using AI vision models via Azure AI Foundry.

## Repository Structure

- **Phase 1** (`Phase 1/proai-infra/`) — Azure infrastructure as Bicep templates (resource group, storage, function app, key vault, event grid, monitoring).
- **Phase 2** (`Phase 2/FA-Splitpdf/`) — Azure Function App (Python). Splits uploaded MRC PDFs into Part 1 (Contract Details) and Part 2 (Security Details) by keyword matching. Phase 3 retry logic is embedded here as `RetryFunction.py`.
- **Phase 4** (`Phase 4/`) — **Active development phase.** Azure Container App that extracts structured JSON from Part 1 PDFs using GPT-4.1 via Azure AI Foundry.
- **Phase 4 - Outputs** — Sample outputs organized by model (`output_Azure/`, `output_GPT4.1_model/`, `output_GPT5.4_model/`).

## End-to-End Pipeline Flow

```
User uploads PDF -> Blob Storage (pdf-folder)
  -> Event Grid -> Function App (Phase 2: split by keyword boundary)
    -> pdf-reviewed/split-output/key-detail-files/ (Part 1)
    -> pdf-reviewed/split-output/security-detail-files/ (Part 2)
  -> Storage Queue -> Container App (Phase 4: AI JSON extraction from Part 1)
    -> pdf-json-output/ (structured JSON)
    -> Dataverse -> ProFlow (QC display)
```

## Phase 4 Architecture — 6-Step Async Pipeline

1. **Section boundary detection** (`pdf_section_finder.py`) — Pure text + font analysis using PyMuPDF, zero AI cost. Detects 8 top-tier sections by finding bold/medium-weight, horizontally-isolated text matching regex patterns.
2. **Raw text extraction** — PyMuPDF extracts plain text per section as ground truth for anti-hallucination.
3. **AI extraction** — One async API call per section with section-specific prompt + page images + raw text. All sections extracted in parallel via `asyncio.gather`.
4. **Validation** — Every extracted value is cross-checked against raw text. Values not found are flagged `UNVERIFIED`.
5. **Assembly** — Section JSONs assembled into final document JSON.
6. **Post-JSON analysis** — AI fixes nulls, empties, and broken key-value pairs in a correction pass.

### The 8 MRC Document Sections (in order)
0. PRE_DOCUMENT
1. RISK DETAILS
2. INFORMATION
3. SECURITY DETAILS
4. SUBSCRIPTION AGREEMENT
5. FISCAL AND REGULATORY
6. BROKER REMUNERATION AND DEDUCTIONS
7. POST DOCUMENT

## Phase 4 Key Modules

| Module | Purpose | Modify? |
|---|---|---|
| `phase4_extract.py` | Main orchestration: rendering, API calls, validation, assembly | NO — core extraction logic |
| `pdf_section_finder.py` | Section boundary detection using bold font analysis | NO — core extraction logic |
| `output_from_riskdetails_examination_function.py` | RISK DETAILS wording extraction | NO — core extraction logic |
| `app.py` | Container App entry point (queue mode + local mode) | YES — integration layer |
| `blob_io.py` | Blob Storage I/O (download, upload, move) | YES — integration layer |
| `queue_trigger.py` | Queue listener (polls pdf-extract-queue) | YES — integration layer |
| `prompts/*.txt` | Section-specific extraction prompts | Surgical edits only |

**Separation rule**: All new integration code goes in `app.py`, `blob_io.py`, `queue_trigger.py`. Never add blob/queue/table logic into the core extraction modules.

## Document Domain Rules (Critical)

These rules govern all extraction logic and prompts:

- **Two element types only**: LABEL-VALUE pairs (flat strings, never nested) and SECTION HEADERs (always nested objects).
- **Label identification**: Bold or medium-weight font, left-aligned, whitespace below, value in right column, almost always ends with `:`.
- **Boundary rule**: A value spans from its label until the next label/section/end-of-document. Can span up to 4 pages. Page boundaries do NOT end values.
- **Duplicate labels are valid**: Same label can appear multiple times with different values.

## Coding Constraints (Enforced)

### Always
- Use `logging` module — never `print()`
- Use `aiohttp`/`requests` for AI API calls — never OpenAI Python SDK
- Load credentials from `.env` (local) or Managed Identity (prod) — never hardcode
- Keep label values as flat strings — never nested objects
- Use `azure-storage-blob` SDK for blob operations — not raw REST
- Use `azure-storage-queue` SDK for queue operations — not raw REST

### Never
- Don't modify `phase4_extract.py`, `pdf_section_finder.py`, or `output_from_riskdetails_examination_function.py` for integration work — call their public APIs from `app.py`
- Don't rewrite entire prompt files — make surgical additions only
- Don't change the output JSON schema (defined in `Brainstorm/PHASE4_SPEC.md`)

## Phase 4 API Pattern

Azure AI Foundry REST calls via `aiohttp` (not OpenAI SDK). Async with semaphore-controlled concurrency (`MAX_CONCURRENT_API_CALLS=20`). 3 retries with 5s delay on failure. API key loaded from `.env` via `python-dotenv`.

## Phase 4 Public APIs (call these from app.py)

```python
# phase4_extract.py
async def extract_pdf(pdf_path: Path, executor: ProcessPoolExecutor | None = None) -> Path:
    """Single PDF 6-step pipeline. Returns path to saved JSON."""

async def extract_batch(pdf_paths: list[Path]) -> dict[str, Path | str]:
    """Process multiple PDFs concurrently. Returns {filename: output_path_or_error}."""

def save_output_json(output_json: dict, source_pdf_path: Path) -> Path:
    """Write JSON to output/ dir. Returns output path."""

# pdf_section_finder.py
def get_section_boundaries(pdf_path) -> list[SectionBoundary]:
    """Detect 8 MRC section boundaries. Pure text analysis, no AI calls."""
```

## Container App Integration Pattern

```
Storage Queue (pdf-extract-queue)
  -> Container App polls queue
    -> Downloads PDF from blob (pdf-reviewed/...)
    -> extract_pdf() per PDF (8 parallel section calls each)
    -> Uploads JSON immediately on completion
    -> Moves PDF to json-processed-pdf/ (success) or json-unprocessed-pdf/ (failure)
    -> Writes deadletter to deadletter-events/phase4/ on failure
```

## Azure Resources (all in rg-proai-pdfextract-dev, UK South)

- Storage Account: `stproaipdfextractdev`
- Container Registry: `crproaipdfextract`
- Container App: `ca-proai-pdfextract-dev`
- AI Foundry Endpoint: `ais-aipoc-hub` (GPT-4.1)
- Managed Identity: `rg-proai-pdfextract-dev-mi` (client ID: `d8dda6c4-307d-412a-97f7-ac06acbd7e1d`)

## Auth Strategy

| Environment | Blob/Queue Auth | AI Foundry Auth |
|---|---|---|
| Local dev | `AZURE_STORAGE_CONNECTION_STRING` | `AZURE_AI_API_KEY` |
| Container App (prod) | `DefaultAzureCredential` (MI) | Key Vault secret via MI |

## Model Decision

GPT-4.1 is the recommended model (scored 9.1/10 vs GPT-5.4 at 8.3/10 across 17 test PDFs). GPT-5.4 over-extracts, misses sections, and has label boundary errors.

## Commands

```bash
# Setup
cd "Phase 4"
python -m venv .venv
source .venv/Scripts/activate   # Windows Git Bash
pip install -r requirements.txt

# Single PDF extraction
python phase4_extract.py "test_docs/sample.pdf"

# Section finder standalone (no AI calls)
python pdf_section_finder.py "test_docs/sample.pdf"

# Local mode (no queue/blob)
python app.py --local test_docs/

# Queue mode (production)
python app.py

# Docker build
docker build -t proai-pdf-extract-json .

# ACR build
az acr build --registry crproaipdfextract --image proai-pdf-extract-json:v4 .
```

# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Rules
- Short sentence only (3 - 6 words max)
- No filler, no preamble, no pleasantries
- Tool first, Result first. No explaination unless asked.
- Code stays normal. English gets compressed.
- Compact automatically when you reach 50% limit

## @retrieve
When the user types `@retrieve`, re-read this entire CLAUDE.md file and all memory files to restore full project context.

## Project Overview

Phase 4 of the ProAI PDF Extract pipeline. Extracts structured JSON from Lloyd's of London Reinsurance MRC (Market Reform Contract) PDFs using AI vision models via Azure AI Foundry. Phases 1-3 (Azure infrastructure, PDF splitting, retry logic) are complete and deployed.

## Commands

### Setup
```bash
cd "Phase 4"
python -m venv .venv
source .venv/Scripts/activate   # Windows Git Bash
pip install -r requirements.txt
# Copy .env.template to .env and fill in Azure AI Foundry credentials
```

### Run extraction
```bash
# Single PDF
python phase4_extract.py "test_docs/HISCOX-#67756485-v1-TOUR_DES_FINANCES_NV_GVBF_Part1.pdf"

# Multiple PDFs
python phase4_extract.py "test_docs/file1.pdf" "test_docs/file2.pdf"

# Entire directory
python phase4_extract.py test_docs/
```

### Run section finder standalone (no AI calls)
```bash
python pdf_section_finder.py "test_docs/HISCOX-sample.pdf"
```

### Test POST_DOCUMENT wording extraction across all PDFs
```bash
python test_all_pdfs.py
```

Output JSON is saved to `output/` (per-model subdirectories like `output_GPT4.1_model/`).

### Container App Local Dev
```bash
# Run container app locally (polls queue, processes PDFs from blob)
python app.py

# Test blob I/O standalone
python -c "from blob_io import BlobIO; ..."

# Build Docker image
docker build -t proai-pdf-extract-json .

# Run Docker container locally
docker run --env-file .env proai-pdf-extract-json
```

## Architecture

### 6-Step Async Pipeline (`phase4_extract.py`, ~2600 lines)

1. **Section boundary detection** (`pdf_section_finder.py`) — Pure text + font analysis using PyMuPDF, zero AI cost. Detects 8 top-tier sections by finding bold, horizontally-isolated text matching regex patterns.
2. **Raw text extraction** — PyMuPDF extracts plain text per section as ground truth for anti-hallucination.
3. **AI extraction** — One async API call per section with section-specific prompt + page images + raw text. All sections extracted in parallel via `asyncio.gather`.
4. **Validation** — Every extracted value is cross-checked against raw text. Values not found are flagged `UNVERIFIED`.
5. **Assembly** — Section JSONs assembled into final document JSON.
6. **Post-JSON analysis** — AI fixes nulls, empties, and broken key-value pairs in a correction pass.

### Key Modules

- **`phase4_extract.py`** — Main orchestration: rendering, API calls, validation, assembly. Entry point is `extract_pdf()` (async). Batch mode via `extract_batch()`.
- **`pdf_section_finder.py`** — Detects the 8 MRC section boundaries using bold font analysis. Public API: `get_section_boundaries(pdf_path) -> list[SectionBoundary]`.
- **`output_from_riskdetails_examination_function.py`** — Extracts RISK DETAILS wording pages into structured nested JSON using pdfplumber + markdown header splitting. Called from `extract_section()` after AI extracts label-value pairs.

### The 8 Document Sections (in order)
0. PRE_DOCUMENT, 1. RISK DETAILS, 2. INFORMATION, 3. SECURITY DETAILS, 4. SUBSCRIPTION AGREEMENT, 5. FISCAL AND REGULATORY, 6. BROKER REMUNERATION AND DEDUCTIONS, 7. POST_DOCUMENT

### Prompt System
Each section has a dedicated prompt file in `prompts/` (e.g., `SECTION_RISK_DETAILS.txt`). Mapped via `SECTION_PROMPT_MAP` dict. `POST_JSON_ANALYSIS.txt` is the correction-pass prompt.

### API Integration
- Azure AI Foundry endpoint, not OpenAI SDK — uses `aiohttp` + raw REST calls
- Async with semaphore-controlled concurrency (`MAX_CONCURRENT_API_CALLS=20`)
- 3 retries with 5s delay on failure
- API key loaded from `.env` via `python-dotenv`

## Document Domain Rules (Critical)

These rules govern all extraction logic and prompts:

- **Two element types only**: LABEL-VALUE pairs (flat strings, never nested) and SECTION HEADERs (always nested objects)
- **Label identification**: Bold, left-aligned, whitespace below, value in right column, almost always ends with `:`
- **Boundary rule**: A value spans from its label until the next label/section/end-of-document. Can span up to 4 pages. Page boundaries do NOT end values.
- **Duplicate labels are valid**: Same label can appear multiple times with different values

## Coding Constraints

### Extraction Logic (existing — DO NOT modify)
- Never use OpenAI Python library — `aiohttp`/`requests` only for AI API calls
- Never nest label values — always flat strings
- Never add `print()` — use `logging` module only
- Never hardcode credentials — load from `.env`
- Never rewrite entire prompt files — make surgical additions
- Output JSON schema is defined in `Brainstorm/PHASE4_SPEC.md` — do not change its structure
- 18 test PDFs in `test_docs/` — all are Part 1 (Contract Details) HISCOX MRC slips

### Container App Integration (new code)
- **Separation rule**: All new integration code goes in dedicated modules (`blob_io.py`, `queue_trigger.py`, `app.py`). Never add blob/queue/table logic into `phase4_extract.py`
- **Do not modify** `phase4_extract.py`, `pdf_section_finder.py`, or `output_from_riskdetails_examination_function.py` — call their public APIs from `app.py`
- Use `azure-storage-blob` SDK for blob operations (not raw REST)
- Use `azure-storage-queue` SDK for queue operations (not raw REST)
- Use `DefaultAzureCredential` for prod auth, connection string for local dev — never both in the same code path, use env var to switch
- Temp files for downloaded PDFs must be cleaned up after processing (use `tempfile` module)
- Queue messages must be deleted only after successful processing (upload JSON + move PDF)
- Failed PDFs must always be moved to `json-unprocessed-pdf/` — never left in input path

## Model QC Results (2026-04-10)

### Models Tested
- **GPT4.1** (`gpt-4.1-522004`) — deployed on `ais-aipoc-hub` endpoint
- **GPT5.4** (`gpt-5.4-mini`) — deployed on `rg-proai-pdfextract-dev-ai` endpoint

### Verdict: GPT4.1 is the recommended model (9.1/10 vs 8.3/10)

Tested across all 17 PDFs (CARLSBERG excluded — missing from both outputs).

| Criterion | GPT4.1 | GPT5.4 |
|---|---|---|
| Completeness | 8.8 | 7.7 |
| Accuracy | 8.8 | 7.8 |
| Structure | 9.5 | 8.5 |
| UNVERIFIED | 10.0 | 9.9 |
| Null/Empty | 8.6 | 7.5 |

### GPT5.4 Weaknesses
- Over-extracts schedule sub-items as separate labels with null values (Victoria: 38 nulls vs 8)
- Misses entire sections (Whitney SUBSCRIPTION AGREEMENT = 0 fields, Vanliner INFORMATION = 0)
- Label boundary errors (merges PRINCIPAL ADDRESS into INSURED, DEDUCTIBLE into SUB LIMITS)
- Collapses multi-line values into flat text (loses newline formatting)
- Fails on non-Aon cover pages (Saudi/Marsh layout: 6 null PRE_DOCUMENT fields)

### Prompt Improvements Made (2026-04-10)
1. `SECTION_PRE_DOCUMENT.txt` — Added broker layout variant guidance (Marsh, Willis, etc.)
2. `SECTION_RISK_DETAILS.txt` — Added anti-over-extraction rules (no schedule sub-items as labels)
3. `SECTION_INFORMATION.txt` — Broadened beyond sub-limits tables to cover all content types
4. `SECTION_SECURITY_DETAILS.txt` — Added rules to prevent underwriter data as top-level labels
5. `POST_JSON_ANALYSIS.txt` — Strengthened null resolution and added phantom label removal

### Code Improvements Made (2026-04-10)
1. `phase4_extract.py` — Added `_filter_phantom_labels()` to remove null labels whose label text doesn't exist in raw text (catches over-extraction artifacts)

### Known Remaining Issues
- INFORMATION section extraction is inconsistent across both models — section boundary detection may need tuning
- Both models occasionally produce nulls for labels that have values in the PDF (post-JSON analysis catches most)
- Output directories are model-specific (`output_GPT4.1_model/`, `output_GPT5.4_model/`)

## End-to-End Architecture (Hiscox AI Pipeline)

### Full Pipeline Flow
```
User → Blob Storage (PDF-Folder)
  → Event Grid Trigger → Azure Function App (Phase 1-3: split, validate, route)
    → SUCCESS: PDF-Reviewed/{Contract-Details|Security-Details} + Processed-PDF
    → FAILURE: Unprocessed-PDF (logged)
    → TIMEOUT: Stale File Watchdog (hourly sweep, >30 min → Unprocessed-PDF)
  → Logging: Azure Table Storage (per-PDF status)

PDF-Reviewed/Contract-Details
  → Azure Container App (Phase 4: extract JSON from Part1 MRC PDFs)
    → AI Foundry Content Understanding → AI Search (chunked sections)
    → AI Foundry Model (GPT4.1) → structured JSON extraction
    → Output JSON → Dataverse → ProFlow (QC display)

PDF-Reviewed/Security-Details
  → AI Foundry Finetuned Model (separate pipeline for security section)
```

### Azure Infrastructure Layers
1. **Event Trigger Layer** — Blob Event Grid triggers Function App on PDF upload to `PDF-Folder`
2. **Processing Layer** — Azure Function App (Python 3.11, Consumption): split PDFs, validate dupes, route to containers
3. **Blob Storage Layer** — 4 containers: `PDF-Folder` (input), `PDF-Reviewed` (split output), `Processed-PDF` (success archive), `Unprocessed-PDF` (failures)
4. **Logging Layer** — Azure Table Storage tracks per-PDF processing status
5. **AI Layer** — AI Foundry + AI Search for Contract Details; Finetuned Model for Security Details
6. **Output Layer** — Dataverse storage, ProFlow for prompt management and QC display

### Phase 4 Deployment Decision (2026-04-11)
- **Chosen: Azure Container App** over Function App
- **Why**: Batch processing ~100 PDFs at a time. ~13s avg per PDF. Function App would spawn 100 concurrent instances each making 8+ AI calls = rate-limit pressure on AI Foundry endpoint. Container App processes the batch as a single unit with semaphore-controlled concurrency across all PDFs.
- **Trigger**: Event Grid on blob created in `PDF-Reviewed/Contract-Details` → Container App
- **Performance baseline**: 18 PDFs in 231s (17/18 success, ~13s avg per PDF)

### Container App Integration Pattern
```
Storage Queue (pdf-extract-queue)
  → Container App polls queue
    → Downloads PDF from blob (pdf-reviewed/...)
    → extract_pdf() per PDF (8 parallel section calls each)
    → Uploads JSON immediately on completion (no waiting for full batch)
    → Moves PDF to json-processed-pdf/ (success) or json-unprocessed-pdf/ (failure)
    → Writes deadletter to deadletter-events/phase4/ on failure
    → Duplicate PDFs: JSON is overwritten (overwrite=True)
```

## Container App Development (Phase 4 — Next Stage)

### Azure Resources (all in `rg-proai-pdfextract-dev`, UK South)

| Resource | Name | Type |
|---|---|---|
| Storage Account | `stproaipdfextractdev` | Blob + Queue + Table |
| Managed Identity | `rg-proai-pdfextract-dev-mi` | System-assigned MI |
| Key Vault | `kv-proai-pdfextract-dev` | Secrets store |
| App Insights | `appi-proai-pdfextract-dev` | Monitoring |
| Log Analytics | `law-proai-pdfextract-dev` | Log workspace |
| AI Foundry | `rg-proai-pdfextract-dev-ai` | GPT4.1 endpoint |
| Foundry Project | `proj-pdfextract-ai` | AI project |
| Function App | `func-proai-pdfextract-dev` | Phase 1-3 (existing) |
| Event Grid Topic | `stproaipdfextractdev-5ff...` | Phase 1-3 (existing) |
| Container App | `ca-proai-pdfextract-dev` | Phase 4 runtime |
| Container Registry | `crproaipdfextract` | Docker image store |
| Container App Env | `cae-proai-pdfextract-dev` | Hosting environment |

### Blob Containers (all exist in `stproaipdfextractdev`)

| Container | Purpose | Phase |
|---|---|---|
| `pdf-folder` | User uploads | 1-3 input |
| `pdf-reviewed` | Split output with subfolders | 4 input |
| `pdf-json-output` | Extracted JSON files | 4 output |
| `pdf-processed` | Successfully processed PDFs | 1-3 archive |
| `pdf-unprocessed` | Failed PDFs | 1-3 failures |
| `pdf-logs-unprocessed` | Logs for unprocessed | 1-3 logs |
| `deadletter-events` | Deadletter for failed extractions | 1-3 + 4 |
| `build-artifacts` | Docker build source files | 4 build |

### Phase 4 Blob Paths (all within `pdf-reviewed` container)

```
pdf-reviewed/
├── split-output/
│   └── key-detail-files/        ← PRIMARY INPUT (PDFs from Phase 1-3 split)
├── retry-output/
│   └── key-detail-files/        ← RETRY INPUT (PDFs from Phase 1-3 retry)
├── json-processed-pdf/          ← SUCCESS ARCHIVE (move PDF here after JSON created)
└── json-unprocessed-pdf/        ← FAILURE ARCHIVE (move PDF here if extraction fails)

pdf-json-output/                 ← JSON OUTPUT (upload extracted JSON here)
```

### Trigger: Storage Queue Pattern

```
Phase 1-3 Function App writes PDF to pdf-reviewed/split-output/key-detail-files/
  → Event Grid fires on blob created
    → Event Grid subscription pushes message to Storage Queue ("pdf-extract-queue")
      → Container App polls queue continuously
        → Collects messages for 5-minute batch window
          → Processes batch (up to MAX_CONCURRENT_PDFS in parallel)
            → On success: upload JSON + move PDF to json-processed-pdf/
            → On failure: move PDF to json-unprocessed-pdf/ + log error
            → Deadletter: poison queue (native Azure Storage Queue, 5 dequeue attempts)
```

### Auth Strategy

| Environment | Blob/Queue/Table Auth | AI Foundry Auth |
|---|---|---|
| Local dev | `AZURE_STORAGE_CONNECTION_STRING` env var | `AZURE_AI_API_KEY` env var |
| Container App (prod) | `DefaultAzureCredential` (MI name: `rg-proai-pdfextract-dev-mi`, client ID: `d8dda6c4-307d-412a-97f7-ac06acbd7e1d`) | Key Vault secret via MI |

### New Environment Variables (Container App)

```bash
# Blob Storage
AZURE_STORAGE_CONNECTION_STRING=""   # Local dev only — prod uses Managed Identity
AZURE_STORAGE_ACCOUNT_NAME="stproaipdfextractdev"  # Used with DefaultAzureCredential

# Queue
AZURE_STORAGE_QUEUE_NAME="pdf-extract-queue"
QUEUE_BATCH_WINDOW_SECONDS="300"     # 5-minute collection window before processing

# Concurrency
MAX_CONCURRENT_PDFS="20"             # Configurable, default 20
MAX_CONCURRENT_API_CALLS="20"        # AI Foundry API call concurrency

# Table Storage (deferred — placeholder)
# AZURE_TABLE_NAME="Phase4Logs"

# Application Insights
APPLICATIONINSIGHTS_CONNECTION_STRING=""  # InstrumentationKey=ec33fa16-...;IngestionEndpoint=https://uksouth-1.in.applicationinsights.azure.com/
APPINSIGHTS_INSTRUMENTATIONKEY=""         # ec33fa16-fbbe-4667-b76a-b246f7a97ac6

# Managed Identity (prod only)
AZURE_CLIENT_ID="d8dda6c4-307d-412a-97f7-ac06acbd7e1d"  # MI client ID for DefaultAzureCredential

# AI Foundry (existing)
AZURE_AI_ENDPOINT=""
AZURE_AI_MODEL_NAME=""
AZURE_AI_API_KEY=""                  # Local dev only — prod uses Key Vault
```

## Development Roadmap (Build Order)

### Step 1: `blob_io.py` — Blob Storage I/O Module ✅ BUILT (2026-04-11, hardened 2026-04-14)
- `BlobIO` class: download PDF, upload JSON, move blob (download+upload+delete)
- Auth: connection string (local) or `DefaultAzureCredential` (prod)
- `move_to_success()` / `move_to_failure()` convenience methods
- `write_deadletter()` — writes failure records to `deadletter-events/phase4/` container
- `cleanup_temp_files()` static method for temp file removal
- `ExponentialRetry` policy on `BlobServiceClient` (initial_backoff=2, increment_base=3, retry_total=5)
- **Fixed**: `move_blob()` uses download+upload instead of `start_copy_from_url` (which fails with Managed Identity)

### Step 2: `queue_trigger.py` — Queue Listener Module ✅ BUILT (2026-04-11, hardened 2026-04-14)
- `QueueListener` class: polls `pdf-extract-queue` via `azure-storage-queue` SDK
- Parses Event Grid schema messages (base64 + JSON)
- Batch collection over configurable window (`QUEUE_BATCH_WINDOW_SECONDS`)
- Visibility timeout extension during processing (10 min default)
- Poison queue routing after 5 failed dequeue attempts
- `poll_forever(callback, on_tick)` for continuous operation with health heartbeat
- `ExponentialRetry` policy on all `QueueClient` instances
- Deduplication by `blob_path` in `collect_batch()` (Event Grid at-least-once delivery)
- `MAX_BATCH_SIZE` cap (default 100) prevents unbounded batch collection
- `max_messages=32` per poll to control memory usage

### Step 3: `app.py` — Container App Entry Point ✅ BUILT (2026-04-11, hardened 2026-04-14)
- **Queue mode** (default): `python app.py` — polls queue, processes batches
- **Local mode**: `python app.py --local test_docs/` — skips queue/blob, processes local PDFs
- Uses `extract_pdf()` per PDF (not `extract_batch()`) — uploads JSON immediately as each completes
- Deadletter written to `deadletter-events/phase4/` on extraction failure
- Azure SDK log suppression (azure.core, azure.identity, azure.monitor)
- Graceful shutdown on SIGTERM/SIGINT
- Windows async compatibility (`WindowsSelectorEventLoopPolicy`)
- Optional Application Insights via `azure-monitor-opentelemetry`
- `CircuitBreaker` class: trips after 3 consecutive AI Foundry failures, auto-resets after 300s. Skipped PDFs return to queue via visibility timeout.
- `_touch_health()`: writes timestamp to `/tmp/phase4_health` each poll iteration for liveness probe

### Step 4: Dockerfile + Requirements ✅ BUILT (2026-04-11, hardened 2026-04-14)
- Base: `python:3.11-slim` with minimal system deps
- Non-root `appuser` for security
- `.dockerignore` excludes test_docs, .venv, output dirs
- New pip packages: `azure-storage-blob`, `azure-storage-queue`, `azure-identity`, `azure-monitor-opentelemetry`
- `HEALTHCHECK` reads `/tmp/phase4_health` timestamp, fails if stale >900s (real liveness, not always-pass)

### Step 5: Application Insights Integration ✅ BUILT (2026-04-11)
- Auto-configures via `APPLICATIONINSIGHTS_CONNECTION_STRING` env var
- Uses `azure-monitor-opentelemetry` (graceful fallback if not installed)
- All Python `logging` output routed to App Insights when configured
- Connect to existing: `appi-proai-pdfextract-dev` (UK South)

### Step 6: Local Pipeline Test ✅ PASSED (2026-04-11)
- `python app.py --local test_docs/` — 17/19 PDFs succeeded, 2 expected failures (CARLSBERG, AEROPUERTO — non-standard format)
- 238.1s total, ~12.5s avg per PDF
- All 17 successful PDFs: 0 errors, 0 unverified labels

### Step 7: Azure Deployment ✅ DEPLOYED (2026-04-13)
- ACR Build via Azure Cloud Shell (no local Docker)
- Full guide: `docs/AZURE_DEPLOYMENT.md`
- Created: ACR (`crproaipdfextract`), Container App Environment (`cae-proai-pdfextract-dev`), Container App (`ca-proai-pdfextract-dev`)
- Config: 2 vCPU / 4 GiB, no ingress, 1 replica, queue-polling mode
- MI roles assigned: Storage Blob Data Contributor, Storage Queue Data Contributor, Storage Queue Data Message Processor
- Image: `crproaipdfextract.azurecr.io/proai-pdf-extract-json:v3` (deployed), needs rebuild as `:v4` with production hardening fixes
- Build files stored in `build-artifacts` blob container or `~/clouddrive/pdf-extract-build/` in Cloud Shell
- Event Grid subscription: `pdf-reviewed-to-queue` (blob created → queue)
- **Note**: Event Grid only fires for NEW blobs. Existing blobs need copy-to-self re-trigger

### Step 7b: Production Hardening ✅ COMPLETE (2026-04-14)
9 fixes across 5 files. Local test verified (1 PDF, 68 labels, 0 unverified, 0 null).
- **CRITICAL**: `blob_io.py` — `start_copy_from_url` replaced with download+upload (MI auth fix)
- **HIGH**: `blob_io.py` — Added `ExponentialRetry` to `BlobServiceClient`
- **HIGH**: `queue_trigger.py` — Added `ExponentialRetry` to all `QueueClient` instances
- **HIGH**: `app.py` — Added `CircuitBreaker` class (3 failures → trip, 300s reset)
- **HIGH**: `app.py` — Added `_touch_health()` file-based liveness probe
- **HIGH**: `Dockerfile` — HEALTHCHECK reads `/tmp/phase4_health` (replaces always-pass probe)
- **MEDIUM**: `queue_trigger.py` — Deduplication by `blob_path` in `collect_batch()`
- **MEDIUM**: `queue_trigger.py` — `MAX_BATCH_SIZE` cap + `max_messages=32` per poll
- **MEDIUM**: `.env.template` — Removed leftover CLI commands, added `HEALTH_STALE_SECONDS` and `MAX_BATCH_SIZE`
- **Next**: Rebuild image as `:v4` via `az acr build --registry crproaipdfextract --image proai-pdf-extract-json:v4 .`

### Step 7c: Duplicate Processing & Performance Fix ✅ COMPLETE (2026-04-15)
Fixed 192-vs-101 duplicate processing and ~60min slow performance for 101 PDFs.
- **Root cause 1**: `move_to_success()`/`move_to_failure()` create blobs in `pdf-reviewed/json-processed-pdf/` → Event Grid fires again → duplicate queue messages → reprocessing
- **Root cause 2**: `MAX_CONCURRENT_API_CALLS=20` bottleneck — 20 PDFs × 8 sections = 160 calls competing for 20 slots
- **CRITICAL**: Event Grid subscription — add `StringNotContains` advanced filter for `json-processed-pdf` and `json-unprocessed-pdf` (see `docs/AZURE_DEPLOYMENT.md` Step 7a)
- **HIGH**: `queue_trigger.py` — Added `SKIP_PREFIXES` filter in `_parse_message()` (defense-in-depth)
- **HIGH**: `app.py` — Added prefix filter in `process_batch()` before download loop (final safety net)
- **CONFIG**: `MAX_CONCURRENT_API_CALLS=60` (env var, was 20) — allows 7-8 PDFs to fully parallelize
- **CONFIG**: `QUEUE_BATCH_WINDOW_SECONDS=60` (env var, was 300) — reduces idle wait time
- **Next**: Update Event Grid filter (Azure CLI), rebuild image as `:v5`, update env vars on Container App

### Step 8: Table Storage Logging (Deferred)
- Per-PDF status logging to Azure Table Storage
- Fields TBD — placeholder for now
- Will use `azure-data-tables` SDK

### VS Code Local Testing ✅ CONFIGURED (2026-04-11)
- `.vscode/launch.json` with 3 debug configurations
- `docs/LOCAL_TESTING.md` — full guide for local/queue/docker testing
- `docs/STORAGE_QUEUE_SETUP.md` — Azure CLI commands for queue creation
- `docs/AZURE_DEPLOYMENT.md` — full 7-step Azure Portal deployment guide

## Key Integration Points

### Functions to Wire (DO NOT modify these — call them from `app.py`)

```python
# phase4_extract.py — Main extraction pipeline
async def extract_batch(pdf_paths: list[Path]) -> dict[str, Path | str]:
    """Process multiple PDFs concurrently. Returns {filename: output_path_or_error}."""

async def extract_pdf(pdf_path: Path, executor: ProcessPoolExecutor | None = None) -> Path:
    """Single PDF 6-step pipeline. Returns path to saved JSON."""

def save_output_json(output_json: dict, source_pdf_path: Path) -> Path:
    """Write JSON to output/ dir. Returns output path."""
```

### Integration Flow
1. `queue_trigger.py` receives blob paths from queue messages
2. `blob_io.py` downloads each PDF to a temp directory
3. `app.py` calls `extract_pdf()` per PDF concurrently via `asyncio.gather`
4. As each PDF completes:
   - Success: upload JSON via `blob_io.upload_json()`, move PDF to `json-processed-pdf/`
   - Failure: move PDF to `json-unprocessed-pdf/`, write deadletter to `deadletter-events/phase4/`
5. Delete processed queue messages


### Zip the entire folder

--Bash
cd "/c/Users/SGOPAL/Documents/ProAI-PdfExtract/Phase 4" && zip -r "../Phase4.zip" . -x "./test_docs/*" "./.venv/*" "./.env" "./__pycache__/*"


--Powershell
Compress-Archive -Path * -DestinationPath ..\Phase4.zip -Force; Remove-Item ..\Phase4.zip; Get-ChildItem -Exclude test_docs,.venv,.env,__pycache__ | Compress-Archive -DestinationPath ..\Phase4.zip

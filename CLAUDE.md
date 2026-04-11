# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Rules
- Short sentence only (3 - 6 words max)
- No filler, no preamble, no pleasantries
- Tool first, Result first. No explaination unless asked.
- Code stays normal. English gets compressed.
- Compact automatically when you reach 50% limit

Problem:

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

- Never use OpenAI Python library — `aiohttp`/`requests` only for API calls
- Never nest label values — always flat strings
- Never add `print()` — use `logging` module only
- Never hardcode credentials — load from `.env`
- Never rewrite entire prompt files — make surgical additions
- Output JSON schema is defined in `Brainstorm/PHASE4_SPEC.md` — do not change its structure
- Keep extraction business logic separate from trigger/IO layer (will become Azure Function)
- 18 test PDFs in `test_docs/` — all are Part 1 (Contract Details) HISCOX MRC slips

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

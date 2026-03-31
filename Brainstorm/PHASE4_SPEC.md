# Phase 4 — Claude AI Extraction Pipeline
# ProAI PDF Extract Project
# READ THIS ENTIRE DOCUMENT BEFORE WRITING ANY CODE

## Project Context
This is Phase 4 of the ProAI PDF Extract pipeline running on Azure.
Phases 1-3 are complete. Phase 1 provisioned infrastructure, Phase 2 split
PDFs into Contract Details (Part 1) and Security Details (Part 2), Phase 3
handled retry logic for unprocessed PDFs.

Phase 4 processes the split PDF files from pdf-reviewed/Contract-Details/
using Claude Vision AI to extract structured JSON.

## What You Are Building
A Python script (phase4_extract.py) that:
1. Takes a PDF file path as input (from pdf-reviewed/Contract-Details/)
2. Renders each page as a high-resolution PNG image
3. Makes TWO passes to a Claude Vision model via Azure AI Foundry
4. Outputs a structured JSON file to an output/ directory locally for testing
5. Later this will be deployed as an Azure Function — keep code modular

---

## DOCUMENT DOMAIN — READ THIS CAREFULLY

These are Lloyd's of London Reinsurance MRC (Market Reform Contract) slips.
They are legal/financial documents with highly variable structure.
The same document type can look completely different across different contracts.
There is NO fixed schema — field names and ordering vary per document.

---

## CRITICAL DOCUMENT STRUCTURE RULES
## YOU MUST ENCODE THESE INTO ALL PROMPTS AND CODE EXACTLY AS WRITTEN

### Rule 1 — Two Element Types Only
Every element in the document is EITHER:
- A LABEL-VALUE pair, OR
- A SECTION-HEADER with nested content
There is no third type.

### Rule 2 — How To Identify A LABEL
A label has ALL of these visual properties:
- Positioned on the LEFT side of the page (left column)
- Text is BOLD
- There is empty / unused whitespace BELOW the label text in the left column
- Its value sits entirely in the RIGHT column
- The value NEVER wraps down into the empty space below the label on the left
- Examples: "UNIQUE MARKET REFERENCE:", "TYPE:", "SUM INSURED:",
  "REINSURANCE CONDITIONS:", "BASIS OF CLAIMS AGREEMENT:",
  "ORIGINAL INSURED:", "PERIOD:", "SITUATION:", "SLIP LEADER:"

### Rule 3 — How To Identify A SECTION HEADER
A section header has these visual properties:
- Centred horizontally on the page OR spans full width
- Often in ALL CAPS
- Often underlined
- Has NO value to its right — it introduces content BELOW it
- Examples: "I. RISK DETAILS", "WRITTEN LINES", "MODE OF EXECUTION CLAUSE",
  "CONTRACT ADMINISTRATION AND ADVISORY SECTIONS",
  "BESPOKE OR AMENDED WORDING AND CLAUSES",
  "Single Claims Agreement Party Arrangements"

### Rule 4 — Label Output Rule (FLAT — NEVER NESTED)
Label values are ALWAYS output as a flat string, no exceptions.
Even if the value contains:
- Sub-items numbered i), ii), iii) or a), b), c)
- References to clauses e.g. NMA 2737, LMA9150
- Continuation across multiple pages
- Complex conditional language

Output format:
  "LABEL NAME": "full value captured as a single continuous string"

WRONG (do not do this):
  "SUM INSURED": {
    "limit": "USD 200,000,000",
    "excess": "USD 50,000,000"
  }

CORRECT:
  "SUM INSURED": "USD 200,000,000 any one Occurrence and in the aggregate
  for the period IN EXCESS OF USD 50,000,000 any one Occurrence and in the
  aggregate for the period Only to pay in excess of DEDUCTIBLES"

### Rule 5 — Section Output Rule (ALWAYS NESTED)
Section headers create nested objects containing everything beneath them.
Sub-headers within a section become nested keys.
Numbered articles (1, 1.1, 1.2) become nested keys.
Lettered items (a), (b), (c) become an "items" array.
Dotted-border notice boxes become a "notices" array.
Any LABELS found inside a section are still FLAT (see Rule 6).

Output format:
  "SECTION HEADER": {
    "SUB HEADER": {
      "intro": "opening prose if any",
      "items": ["(a) text", "(b) text", "(c) text"],
      "notices": ["notice text 1", "notice text 2"],
      "content": "prose content"
    },
    "LABEL INSIDE SECTION": "flat string value"
  }

### Rule 6 — Labels Inside Sections
If a label (bold, left-aligned, whitespace below) appears inside a section,
it is STILL output as a flat key-value pair.
It becomes a flat entry within the parent section object.
It does NOT nest further.

### Rule 7 — THE BOUNDARY RULE (MOST IMPORTANT RULE)
A label's value starts immediately after the label is detected.
A label's value ends ONLY when ONE of these is true:
  - A new LABEL is detected on any subsequent page
  - A new SECTION HEADER is detected on any subsequent page
  - End of document is reached

This means ONE label's value CAN and DOES span up to 4 pages.
Page boundaries do NOT end a label's value.
Do NOT split a label's value at a page boundary.
Capture everything between the label and the next element as one value.

### Rule 8 — Duplicate Labels
The same label name CAN appear multiple times in one document.
Each occurrence has a different value.
This is normal and expected in reinsurance documents
(e.g. multiple reinsurers each have their own REINSURED: block).
Each occurrence is captured as a SEPARATE entry in the content array.
The content array preserves document reading order.

### Rule 9 — Footer Metadata
Some pages have footer content (bottom of page) containing:
- UMR (Unique Market Reference) e.g. B080114957L22
- Broker name e.g. Willis Limited
- Internal reference number e.g. MRCReinsSlip2075606841
- Timestamp e.g. Saved: 14/12/2022 09:29:00
This is captured ONCE at document level, not per page.
It is NOT a label-value pair — it is document metadata.

### Rule 10 — Placeholder / Signature Fields
Some labels have placeholder values rather than real data.
Examples: "Signed and Dated Stamp", "Incorporating Underwriting Reference"
These are valid values — capture them as-is.
Do NOT treat them as null or empty.

---

## TWO-PASS PROCESSING ARCHITECTURE

### Why Two Passes Are Required
A naive page-by-page approach fails because label values can span 4 pages.
If you process page by page, continuation text on pages 2-4 has no label
and cannot be attributed correctly.

Pass 1 establishes WHERE each element starts and ends (boundary detection).
Pass 2 extracts the VALUE of each element using its exact page range.

### Pass 1 — Boundary Detection
Input: ALL page images of the document in one API call
Task: Identify every label and section header, record start and end pages
Output: JSON boundaries list
Token budget: Use max_tokens=2000 (boundaries only, no values)

### Pass 2 — Value Extraction
Input: Only the page images for each specific element's page range
Task: Extract the full value for that specific label or section
Output: JSON with label name and extracted value
Token budget: Use max_tokens=4000 per call (full values can be long)
Loop: One API call per boundary entry from Pass 1

---

## OUTPUT JSON SCHEMA — EXACT FORMAT REQUIRED

{
  "document": {
    "source_file": "HISCOX-#74774456-v1-CELULOSA_ARAUCO.pdf",
    "extracted_at": "2026-03-28T10:30:00.000Z",
    "total_pages_processed": 12,
    "extraction_model": "claude-sonnet-4",
    "extraction_version": "1.0"
  },
  "content": [
    {
      "sequence": 1,
      "type": "label_value",
      "start_page": 1,
      "end_page": 1,
      "label": "UNIQUE MARKET REFERENCE",
      "value": "B080114957L22"
    },
    {
      "sequence": 2,
      "type": "label_value",
      "start_page": 1,
      "end_page": 1,
      "label": "TYPE",
      "value": "Reinsurance of: Terrorism and Sabotage, Strikes, Riots, Civil Commotion and Malicious Damage as Original Policy."
    },
    {
      "sequence": 3,
      "type": "label_value",
      "start_page": 2,
      "end_page": 2,
      "label": "ORIGINAL INSURED",
      "value": "Celulosa Arauco Y Constitucion SA as Original Policy."
    },
    {
      "sequence": 4,
      "type": "label_value",
      "start_page": 3,
      "end_page": 6,
      "label": "REINSURANCE CONDITIONS",
      "value": "All terms, clauses and conditions as Original Policy in so far as may be applicable to this reinsurance. REINSURANCE WORDING, as attached. INTERLOCKING CLAUSE, as attached. PROCEDURE FOR HANDLING AND SETTLEMENT OF CLAIMS: Claims Co-operation Clause - NMA 2737. Maintenance of Primary Policy and Limits Clause, as attached. Drop Down Clause, as attached. THIS CONTRACT IS: Proportional. Nothing in this reinsurance policy shall be construed to be a condition precedent or a warranty unless expressly stated to be one in this reinsurance policy."
    },
    {
      "sequence": 5,
      "type": "section",
      "start_page": 7,
      "end_page": 9,
      "label": "WRITTEN LINES",
      "value": {
        "MODE OF EXECUTION CLAUSE": {
          "intro": "This contract and any changes to it may be executed by:",
          "items": [
            "(a) electronic signature technology employing computer software...",
            "(b) a unique authorisation provided via a secure electronic trading platform",
            "(c) a timed and dated authorisation provided via an electronic message/system",
            "(d) an exchange of facsimile/scanned copies showing the original written ink signature",
            "(e) an original written ink signature of paper documents"
          ],
          "closing": "The use of any one or a combination of these methods of execution shall constitute a legally binding and valid signing of this contract.",
          "notices": [
            "In a co-insurance placement following (re)insurers may, but are not obliged to, follow the premium charged by the lead (re)insurer.",
            "(Re)insurers may not seek to guarantee for themselves terms as favourable as those which others subsequently achieve during the placement.",
            "It is the responsibility of each (Re)insurer subscribing to this contract to ensure that they are appropriately licenced to underwrite this contract."
          ]
        },
        "Written %": "Signed and Dated Stamp / Incorporating Underwriting Reference"
      }
    }
  ]
}

Notes on schema:
- "sequence" starts at 1 and increments for every element in document order
- "type" is always exactly "label_value" or "section"
- "label" is the exact text as it appears in the document (strip trailing colon)
- "value" for label_value is always a string or null (never an object)
- "value" for section is always an object (never a string)
- start_page and end_page are 1-indexed

---

## ERROR HANDLING REQUIREMENTS

1. Pass 1 invalid JSON → raise ValueError, fail entire document
2. Pass 2 invalid JSON for one entry → log warning, set value to null, CONTINUE
3. API call failure → retry exactly 3 times with 5 second delay between retries
4. After 3 retries still failing → log error, set value to null, continue
5. PDF rendering failure → raise exception, fail entire document
6. All errors logged with: timestamp, function name, error message, page range

---

## ENVIRONMENT VARIABLES (loaded from .env file)

AZURE_AI_ENDPOINT=      # Full Azure AI Foundry endpoint URL
AZURE_AI_MODEL_NAME=    # Deployed model name
AZURE_AI_API_KEY=       # Temporary API key for local testing only

---

## WHAT NOT TO DO

- Do NOT hardcode any credentials anywhere
- Do NOT use the OpenAI Python library — use requests directly
- Do NOT add dependencies beyond what is listed in requirements.txt
- Do NOT process pages one at a time in Pass 1 — all pages go in one call
- Do NOT nest label values — they are ALWAYS flat strings
- Do NOT break label values at page boundaries
- Do NOT assume a fixed set of field names — the schema is freeform
- Do NOT add any print() statements — use logging module only
- Do NOT catch and silently swallow exceptions without logging them

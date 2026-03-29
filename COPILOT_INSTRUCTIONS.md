# Copilot Instructions — Phase 4 ProAI PDF Extract
# READ ALL REFERENCED FILES BEFORE WRITING OR MODIFYING ANY CODE

---

## Context

You are working on Phase 4 of the ProAI PDF Extract project.
Phases 1-3 are complete and running on Azure.
Phase 4 adds Claude Vision AI extraction of structured JSON from reinsurance PDFs.

The core script `phase4_extract.py` has already been written.
The prompt files PASS1_PROMPT.txt, PASS2_LABEL_PROMPT.txt, PASS2_SECTION_PROMPT.txt
contain the exact prompts that must be sent to the AI model — do not change them.

Before making ANY changes or additions, read:
1. PHASE4_SPEC.md  — complete specification including all document rules
2. phase4_extract.py  — the existing implementation
3. The three PASS prompt files — the exact prompts used

---

## How To Run The Script

### Setup (first time only)
```bash
cd C:\ProAI-PdfExtract\Phase4
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.template .env
# Then fill in .env with your Azure AI Foundry credentials
```

### Run extraction on a test PDF
```bash
python phase4_extract.py "path\to\your\test.pdf"
```

Output JSON will be saved to: `output\<filename>.json`

---

## If You Are Asked To Fix Or Improve The Script

### Common tasks and how to approach them:

**Task: The model is wrapping JSON in markdown code blocks**
→ The `_clean_json_response()` function already handles this.
→ If still failing, check the raw response in the logs and adjust the cleaning logic.

**Task: Pass 1 is missing some labels**
→ The issue is in PASS1_PROMPT.txt — add more examples to the label examples list.
→ Do NOT change the code logic, only improve the prompt.

**Task: A label value is being cut short**
→ Increase PASS2_MAX_TOKENS in the constants section (currently 4000, max 8000).
→ Check that the boundary detection correctly identified the end_page.

**Task: The script is too slow**
→ Pass 2 makes one API call per element — this is intentional for accuracy.
→ Do NOT attempt to batch Pass 2 calls — boundary context will be lost.
→ Option: add concurrent.futures for parallel Pass 2 calls with a semaphore limit of 3.

**Task: Add support for local PDF files without Azure**
→ Do NOT add a fallback model — the Azure AI Foundry endpoint is required.
→ Add a dry-run mode that renders pages and runs Pass 1 only, saving boundaries to JSON.

**Task: Improve JSON output**
→ The output schema is defined in PHASE4_SPEC.md — do not change the schema structure.
→ You may add optional fields to the "document" metadata block if needed.

---

## Rules You Must Never Break

1. Do NOT change the structure of the output JSON schema
2. Do NOT nest label values — they are always flat strings (see PHASE4_SPEC.md Rule 4)
3. Do NOT break label values at page boundaries (see PHASE4_SPEC.md Rule 7)
4. Do NOT add hardcoded credentials anywhere
5. Do NOT use the OpenAI Python library — use requests directly
6. Do NOT add print() statements — use logging module only
7. Do NOT change the prompt files without being explicitly asked to
8. Do NOT assume a fixed set of field names — the schema is freeform

---

## If You Are Asked To Extend To Azure Function

When the local testing is complete and the script is validated, it will be
deployed as an Azure Function. At that point:

1. The entry point changes from `main()` to an Azure Function trigger handler
2. PDF input changes from local file path to Azure Blob Storage download
3. JSON output changes from local file to Azure Blob Storage upload (pdf-ai-output container)
4. API key auth changes from .env to Managed Identity (DefaultAzureCredential)
5. The queue pattern from Phase 2/3 is reused — BlobCreated event → queue → worker

Keep the business logic (extract_pdf function and everything it calls) completely
separate from the trigger/IO layer so it can be reused in the Azure Function without
modification.

---

## Key Files Reference

| File | Purpose |
|---|---|
| phase4_extract.py | Main extraction script — orchestration + API calls |
| PHASE4_SPEC.md | Complete specification — document rules + schema |
| PASS1_PROMPT.txt | Exact prompt for boundary detection (Pass 1) |
| PASS2_LABEL_PROMPT.txt | Exact prompt for label value extraction (Pass 2) |
| PASS2_SECTION_PROMPT.txt | Exact prompt for section content extraction (Pass 2) |
| requirements.txt | Python dependencies |
| .env.template | Environment variable template |
| .env | Your local credentials — never commit this |
| output/ | JSON output files are saved here |

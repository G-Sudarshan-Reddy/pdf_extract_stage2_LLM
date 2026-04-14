# Copilot Instructions — Phase 4 Container App Development

Use this as a system prompt or instruction file for GitHub Copilot (or any AI assistant) if Claude Code hits token limits.

---

## Project Context

You are building the **Azure Container App integration layer** for Phase 4 of the ProAI PDF Extract pipeline. The extraction engine (`phase4_extract.py`, ~2600 lines) already works — it takes PDF file paths and outputs structured JSON. Your job is to wire it to Azure infrastructure: Storage Queue → Blob download → extraction → JSON upload → blob move.

**DO NOT modify** these existing files:
- `phase4_extract.py` — Main extraction (call `extract_batch()` and `extract_pdf()`)
- `pdf_section_finder.py` — Section boundary detection
- `output_from_riskdetails_examination_function.py` — Risk details wording parser

---

## What to Build (3 files + Dockerfile)

### File 1: `blob_io.py`

```
Purpose: All Azure Blob Storage operations
SDK: azure-storage-blob (BlobServiceClient)
Auth: Connection string (local) OR DefaultAzureCredential (prod) — switch via AZURE_STORAGE_CONNECTION_STRING env var presence
```

**Class: `BlobIO`**
- `__init__()` — Create BlobServiceClient. If `AZURE_STORAGE_CONNECTION_STRING` env var exists, use it. Otherwise use `DefaultAzureCredential` with `AZURE_STORAGE_ACCOUNT_NAME`.
- `async download_pdf(blob_url_or_path: str, temp_dir: Path) -> Path` — Download PDF from `pdf-reviewed` container to local temp directory. Return local Path.
- `async upload_json(local_json_path: Path, blob_name: str) -> str` — Upload JSON to `pdf-json-output` container. Return blob URL.
- `async move_blob(source_url: str, dest_path: str)` — Copy blob to destination within `pdf-reviewed` container, then delete source. Used for moving PDFs to `json-processed-pdf/` or `json-unprocessed-pdf/`.
- `async close()` — Cleanup client.

**Key rules:**
- Container names: `pdf-reviewed` (input/archive), `pdf-json-output` (output)
- Success archive path: `json-processed-pdf/{filename}`
- Failure archive path: `json-unprocessed-pdf/{filename}`
- Use `aiohttp` or `azure.storage.blob.aio` for async operations
- Parse blob path from Event Grid message subject: `/blobServices/default/containers/pdf-reviewed/blobs/split-output/key-detail-files/file.pdf` → container=`pdf-reviewed`, blob=`split-output/key-detail-files/file.pdf`

### File 2: `queue_trigger.py`

```
Purpose: Poll Azure Storage Queue, collect messages into batches
SDK: azure-storage-queue (QueueClient)
Auth: Same pattern as blob_io — connection string or DefaultAzureCredential
```

**Class: `QueueTrigger`**
- `__init__(queue_name: str, batch_window_seconds: int = 300)` — Create QueueClient.
- `async collect_batch() -> list[QueueMessage]` — Poll queue for `batch_window_seconds`, accumulate messages. Return list when window expires or max batch size reached.
- `async delete_message(message: QueueMessage)` — Delete after successful processing.
- `async move_to_poison(message: QueueMessage)` — If `dequeue_count >= 5`, move to `{queue_name}-poison` queue.
- `parse_blob_path(message: QueueMessage) -> str` — Decode base64 message body, parse Event Grid JSON, extract blob path from `data.url` or `subject`.
- `async close()` — Cleanup client.

**Key rules:**
- Queue name: `pdf-extract-queue` (from `AZURE_STORAGE_QUEUE_NAME` env var)
- Messages are base64-encoded Event Grid JSON — always decode
- Set visibility_timeout to `batch_window_seconds + 600` (processing time buffer)
- Poll interval: 10 seconds when queue is empty, immediate when messages found
- Max messages per receive: 32 (Azure limit)

### File 3: `app.py`

```
Purpose: Main entry point — continuous loop wiring queue → blob → extraction → upload
Imports: blob_io.BlobIO, queue_trigger.QueueTrigger, phase4_extract.extract_batch
```

**Flow (runs forever until SIGTERM):**
```python
async def main():
    blob = BlobIO()
    queue = QueueTrigger(queue_name=os.getenv("AZURE_STORAGE_QUEUE_NAME", "pdf-extract-queue"))
    
    while not shutdown_event.is_set():
        # 1. Collect batch from queue (blocks for batch_window_seconds)
        messages = await queue.collect_batch()
        if not messages:
            continue
        
        # 2. Download PDFs to temp dir
        with tempfile.TemporaryDirectory() as temp_dir:
            pdf_paths = []
            message_map = {}  # {filename: QueueMessage}
            for msg in messages:
                blob_path = queue.parse_blob_path(msg)
                if msg.dequeue_count >= 5:
                    await queue.move_to_poison(msg)
                    continue
                local_path = await blob.download_pdf(blob_path, Path(temp_dir))
                pdf_paths.append(local_path)
                message_map[local_path.name] = (msg, blob_path)
            
            # 3. Run extraction
            results = await extract_batch(pdf_paths)
            
            # 4. Handle results
            for filename, result in results.items():
                msg, blob_path = message_map[filename]
                if isinstance(result, Path):
                    # Success: upload JSON, move PDF to processed, delete message
                    await blob.upload_json(result, f"{filename}.json")
                    await blob.move_blob(blob_path, f"json-processed-pdf/{filename}")
                    await queue.delete_message(msg)
                else:
                    # Failure: move PDF to unprocessed, delete message
                    await blob.move_blob(blob_path, f"json-unprocessed-pdf/{filename}")
                    await queue.delete_message(msg)
                    logging.error(f"Failed: {filename}: {result}")

# SIGTERM handler for Container App graceful shutdown
shutdown_event = asyncio.Event()
signal.signal(signal.SIGTERM, lambda *_: shutdown_event.set())
```

**Key rules:**
- Use `logging` module only — never `print()`
- Load all config from env vars via `python-dotenv`
- Temp files cleaned up automatically via `TemporaryDirectory` context manager
- Never import blob/queue logic into `phase4_extract.py`
- `extract_batch()` is async — call with `await`

### File 4: `Dockerfile`

```dockerfile
FROM python:3.11-slim
WORKDIR /app

# System deps for PyMuPDF
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1-mesa-glx libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Health check (if you add HTTP endpoint)
# HEALTHCHECK CMD curl -f http://localhost:8080/health || exit 1

CMD ["python", "app.py"]
```

---

## Environment Variables

```bash
# Required — Blob/Queue auth (local dev)
AZURE_STORAGE_CONNECTION_STRING="DefaultEndpointsProtocol=https;AccountName=stproaipdfextractdev;..."

# Required — Blob/Queue auth (prod, when no connection string)
AZURE_STORAGE_ACCOUNT_NAME="stproaipdfextractdev"
AZURE_CLIENT_ID="d8dda6c4-307d-412a-97f7-ac06acbd7e1d"

# Required — Queue config
AZURE_STORAGE_QUEUE_NAME="pdf-extract-queue"
QUEUE_BATCH_WINDOW_SECONDS="300"

# Required — AI Foundry
AZURE_AI_ENDPOINT="https://rg-proai-pdfextract-dev-ai.services.ai.azure.com"
AZURE_AI_MODEL_NAME="gpt-4.1-522004"
AZURE_AI_API_KEY=""  # Local only — prod uses Key Vault

# Required — Concurrency
MAX_CONCURRENT_PDFS="20"
MAX_CONCURRENT_API_CALLS="20"

# Optional — App Insights
APPLICATIONINSIGHTS_CONNECTION_STRING=""
```

---

## New pip Packages (add to requirements.txt)

```
azure-storage-blob>=12.19.0
azure-storage-queue>=12.9.0
azure-identity>=1.15.0
```

---

## Coding Rules (MUST follow)

1. **Never modify** `phase4_extract.py`, `pdf_section_finder.py`, or `output_from_riskdetails_examination_function.py`
2. **Never use** OpenAI Python SDK — existing code uses `aiohttp` for AI calls
3. **Never use** `print()` — use `logging` module only
4. **Never hardcode** credentials — all from env vars
5. **Auth switching**: If `AZURE_STORAGE_CONNECTION_STRING` exists → use connection string. Otherwise → use `DefaultAzureCredential`. Never both in same code path.
6. **Temp files**: Always use `tempfile.TemporaryDirectory()` — clean up after processing
7. **Queue messages**: Delete ONLY after successful processing (JSON uploaded + PDF moved)
8. **Failed PDFs**: ALWAYS move to `json-unprocessed-pdf/` — never leave in input path
9. **Async throughout**: Use `async/await` — the extraction pipeline is async
10. **Separation**: All new integration code in `blob_io.py`, `queue_trigger.py`, `app.py` only

---

## Testing Approach

### Local dev test (no queue):
```python
# In app.py, add a CLI mode for direct testing:
if __name__ == "__main__":
    if sys.argv[1:]:
        # Direct mode: process local PDFs (bypass queue)
        asyncio.run(extract_batch([Path(p) for p in sys.argv[1:]]))
    else:
        # Queue mode: poll and process
        asyncio.run(main())
```

### Queue test:
```bash
# Send test message to queue
az storage message put \
  --queue-name pdf-extract-queue \
  --content '{"data":{"url":"https://stproaipdfextractdev.blob.core.windows.net/pdf-reviewed/split-output/key-detail-files/test.pdf"}}' \
  --connection-string "$CONN_STR"

# Run app
python app.py
```

---

## Architecture Reference

```
Storage Queue (pdf-extract-queue)
  → Container App polls queue (app.py)
    → Collects messages for 5min batch window (queue_trigger.py)
      → Downloads PDFs from blob (blob_io.py)
        → extract_batch() — 8 parallel AI calls per PDF (phase4_extract.py)
          → Uploads JSON to pdf-json-output/ (blob_io.py)
          → Moves PDF to json-processed-pdf/ or json-unprocessed-pdf/ (blob_io.py)
          → Deletes queue message (queue_trigger.py)
```

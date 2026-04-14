# Local Testing Guide — PDF Extract JSON Container App

## Option 1: Local Mode (No Azure — Fastest)

Processes local PDFs directly. No queue, no blob, no Azure credentials needed.
Uses the same extraction pipeline as production.

```bash
cd "Phase 4"
source .venv/Scripts/activate

# Single PDF
python app.py --local "test_docs/HISCOX-#67756485-v1-TOUR_DES_FINANCES_NV_GVBF_Part1.pdf"

# Entire directory
python app.py --local test_docs/
```

Output JSON saved to `output/` as usual.

**Required .env variables:**
- `AZURE_AI_ENDPOINT`
- `AZURE_AI_MODEL_NAME`
- `AZURE_AI_API_KEY`

---

## Option 2: Queue Mode (Full Integration — Requires Azure Storage)

Tests the full queue → blob → extract → upload pipeline locally.

### Prerequisites
1. Azure Storage Queue created (see `docs/STORAGE_QUEUE_SETUP.md`)
2. `.env` populated with `AZURE_STORAGE_CONNECTION_STRING`
3. Test PDF uploaded to `pdf-reviewed/split-output/key-detail-files/` in blob

### Setup .env
```bash
# Copy template and fill in values
cp .env.template .env

# Required for queue mode:
AZURE_STORAGE_CONNECTION_STRING="DefaultEndpointsProtocol=https;AccountName=stproaipdfextractdev;AccountKey=YOUR_KEY;EndpointSuffix=core.windows.net"
AZURE_STORAGE_QUEUE_NAME="pdf-extract-queue"
QUEUE_BATCH_WINDOW_SECONDS="30"   # Use 30s for testing (not 300s)
AZURE_AI_ENDPOINT="https://your-endpoint.openai.azure.com"
AZURE_AI_MODEL_NAME="gpt-4.1-522004"
AZURE_AI_API_KEY="your-key"
```

### Send a Test Queue Message
```bash
# Using Azure CLI
az storage message put \
  --queue-name pdf-extract-queue \
  --content '{"subject":"/blobServices/default/containers/pdf-reviewed/blobs/split-output/key-detail-files/YOUR_TEST.pdf","eventType":"Microsoft.Storage.BlobCreated","id":"test-001","data":{"url":"https://stproaipdfextractdev.blob.core.windows.net/pdf-reviewed/split-output/key-detail-files/YOUR_TEST.pdf"}}' \
  --connection-string "$AZURE_STORAGE_CONNECTION_STRING"
```

### Run Queue Mode
```bash
python app.py
```

The app will:
1. Poll the queue for messages (30s window for testing)
2. Download PDFs from blob storage
3. Run extraction pipeline
4. Upload JSON to `pdf-json-output/`
5. Move PDF to `json-processed-pdf/`
6. Delete the queue message

Press `Ctrl+C` to stop.

---

## Option 3: Docker (Container Simulation)

```bash
# Build image
docker build -t proai-pdf-extract-json .

# Run with .env file (queue mode)
docker run --env-file .env proai-pdf-extract-json

# Run local mode (mount test_docs)
docker run --env-file .env -v "$(pwd)/test_docs:/app/test_docs" proai-pdf-extract-json --local /app/test_docs/
```

---

## VS Code Debug Configuration

Add to `.vscode/launch.json`:

```json
{
  "version": "0.2.0",
  "configurations": [
    {
      "name": "PDF Extract: Local Mode",
      "type": "debugpy",
      "request": "launch",
      "program": "${workspaceFolder}/app.py",
      "args": ["--local", "test_docs/"],
      "console": "integratedTerminal",
      "envFile": "${workspaceFolder}/.env"
    },
    {
      "name": "PDF Extract: Queue Mode",
      "type": "debugpy",
      "request": "launch",
      "program": "${workspaceFolder}/app.py",
      "console": "integratedTerminal",
      "envFile": "${workspaceFolder}/.env"
    }
  ]
}
```

---

## Troubleshooting

| Issue | Fix |
|---|---|
| `ModuleNotFoundError: azure.storage` | `pip install -r requirements.txt` |
| `AuthorizationFailed` on blob/queue | Check `AZURE_STORAGE_CONNECTION_STRING` in `.env` |
| Queue mode exits immediately | Ensure queue has messages or wait for batch window |
| Extraction returns errors | Check `AZURE_AI_ENDPOINT` and `AZURE_AI_API_KEY` |
| Windows async error | `app.py` auto-sets `WindowsSelectorEventLoopPolicy` |

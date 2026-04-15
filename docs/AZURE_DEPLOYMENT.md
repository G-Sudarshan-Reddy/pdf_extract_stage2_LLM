# Azure Deployment Guide — PDF Extract JSON Container App

Deploy the PDF Extract JSON pipeline to Azure Container Apps using ACR Build (no local Docker required).

---

## Prerequisites

- Azure Portal access (`portal.azure.com`)
- Resource group: `rg-proai-pdfextract-dev` (UK South)
- Storage account: `stproaipdfextractdev` (already exists)
- Managed Identity: `rg-proai-pdfextract-dev-mi` (client ID: `d8dda6c4-307d-412a-97f7-ac06acbd7e1d`)
- Queue: `pdf-extract-queue` (already created)

---

## Step 1: Create Azure Container Registry (ACR)

1. Go to **Azure Portal** → **Create a resource** → search **Container Registry**
2. Click **Create** with these settings:

| Setting | Value |
|---|---|
| Subscription | *(your subscription)* |
| Resource group | `rg-proai-pdfextract-dev` |
| Registry name | `crproaipdfextract` |
| Location | **UK South** |
| SKU | **Basic** ($5/month, sufficient) |

3. Click **Review + Create** → **Create**
4. Wait for deployment to complete (~1 min)

### Enable Admin Access (needed for Container Apps)

1. Go to your new ACR → **Settings** → **Access keys**
2. Toggle **Admin user** to **Enabled**
3. Note down:
   - **Login server**: `crproaipdfextract.azurecr.io`
   - **Username**: `crproaipdfextract`
   - **Password**: *(copy one of the passwords)*

---

## Step 2: Upload Code & Build Image in ACR (Cloud Build)

Since Docker is not installed locally, we build the image directly in Azure using **ACR Tasks**.

### Option A: Azure Cloud Shell (Recommended)

1. Open **Azure Portal** → click the **Cloud Shell** icon (top-right toolbar, `>_` icon)
2. Select **Bash** if prompted
3. Upload your project files:

```bash
# In Cloud Shell, create a working directory
mkdir -p ~/pdf-extract-build && cd ~/pdf-extract-build

# Upload files using the Cloud Shell upload button (top toolbar)
# Upload these files one by one:
#   - Dockerfile
#   - requirements.txt
#   - phase4_extract.py
#   - pdf_section_finder.py
#   - output_from_riskdetails_examination_function.py
#   - blob_io.py
#   - queue_trigger.py
#   - app.py
```

4. Upload the `prompts/` folder — zip it first locally, then upload and unzip:

```bash
# On your local machine (PowerShell), zip the prompts folder:
# Compress-Archive -Path "Phase 4\prompts\*" -DestinationPath "Phase 4\prompts.zip"

# In Cloud Shell after uploading prompts.zip:
mkdir -p prompts && cd prompts
unzip ~/prompts.zip
cd ..
```

5. Build the image:

```bash
az acr build \
  --registry crproaipdfextract \
  --image proai-pdf-extract-json:v1 \
  --file Dockerfile \
  .
```

6. Wait for build to complete (~3-5 min). You should see `Run ID: xxxx was successful`.

### Option B: Push from Local Git (Alternative)

If you install Azure CLI locally later:

```bash
az login
az acr build --registry crproaipdfextract --image proai-pdf-extract-json:v1 --file Dockerfile "Phase 4/"
```

### Verify Image

```bash
az acr repository list --name crproaipdfextract --output table
# Should show: proai-pdf-extract-json

az acr repository show-tags --name crproaipdfextract --repository proai-pdf-extract-json
# Should show: v1
```

---

## Step 3: Create Container App Environment

1. Go to **Azure Portal** → **Create a resource** → search **Container Apps Environment**
2. Click **Create** with these settings:

### Basics tab

| Setting | Value |
|---|---|
| Subscription | *(your subscription)* |
| Resource group | `rg-proai-pdfextract-dev` |
| Environment name | `cae-proai-pdfextract-dev` |
| Region | **UK South** |
| Environment type | **Consumption only** |

### Monitoring tab

| Setting | Value |
|---|---|
| Log Analytics workspace | `law-proai-pdfextract-dev` (select existing) |

3. Click **Review + Create** → **Create**

---

### Using CLI Commands

LOG_ID=$(az monitor log-analytics workspace show \
  --resource-group rg-proai-pdfextract-dev \
  --workspace-name law-proai-pdfextract-dev \
  --query customerId -o tsv)

LOG_KEY=$(az monitor log-analytics workspace get-shared-keys \
  --resource-group rg-proai-pdfextract-dev \
  --workspace-name law-proai-pdfextract-dev \
  --query primarySharedKey -o tsv)

az containerapp env create \
  --name cae-proai-pdfextract-dev \
  --resource-group rg-proai-pdfextract-dev \
  --location uksouth \
  --logs-destination log-analytics \
  --logs-workspace-id "$LOG_ID" \
  --logs-workspace-key "$LOG_KEY"


## Step 4: Create Container App

1. Go to **Azure Portal** → **Create a resource** → search **Container App**
2. Click **Create** with these settings:

### Basics tab

| Setting | Value |
|---|---|
| Subscription | *(your subscription)* |
| Resource group | `rg-proai-pdfextract-dev` |
| Container app name | `ca-proai-pdfextract-dev` |
| Region | **UK South** |
| Container Apps Environment | `cae-proai-pdfextract-dev` (created in Step 3) |

### Container tab

| Setting | Value |
|---|---|
| Image source | **Azure Container Registry** |
| Registry | `crproaipdfextract.azurecr.io` |
| Image | `proai-pdf-extract-json` |
| Image tag | `v1` |
| CPU and Memory | **2 vCPU, 4 GiB** (PDF rendering needs memory) |

### Environment variables (Container tab → Env variables)

Add these environment variables:
Also can be found in: Container app > Application > Containers > Environment variables

| Name | Source | Value |
|---|---|---|
| `AZURE_STORAGE_ACCOUNT_NAME` | Manual | `stproaipdfextractdev` |
| `AZURE_STORAGE_QUEUE_NAME` | Manual | `pdf-extract-queue` |
| `QUEUE_BATCH_WINDOW_SECONDS` | Manual | `300` |
| `MAX_CONCURRENT_PDFS` | Manual | `20` |
| `MAX_CONCURRENT_API_CALLS` | Manual | `20` |
| `AZURE_CLIENT_ID` | Manual | `d8dda6c4-307d-412a-97f7-ac06acbd7e1d` |
| `AZURE_AI_ENDPOINT` | Manual | *(your AI Foundry endpoint URL)* |
| `AZURE_AI_MODEL_NAME` | Manual | *(your deployed model name)* |
| `AZURE_AI_API_KEY` | Secret ref | *(see Step 5 for Key Vault)* |
| `LOG_LEVEL` | Manual | `INFO` |
| `APPLICATIONINSIGHTS_CONNECTION_STRING` | Manual | *(from App Insights resource)* |

> **Note**: For initial testing, you can put `AZURE_AI_API_KEY` as a manual value. For production, use Key Vault reference (Step 5).

### Ingress tab

| Setting | Value |
|---|---|
| Ingress | **Disabled** (this app polls a queue, no HTTP needed) |

### Scale tab

| Setting | Value |
|---|---|
| Min replicas | `1` |
| Max replicas | `1` |

> Keep at 1 replica — the app handles concurrency internally via semaphore. Multiple replicas would cause duplicate queue message processing.

4. Click **Review + Create** → **Create**

---

## Step 5: Assign Managed Identity Permissions

The Container App needs access to Storage (blob/queue) and optionally Key Vault.

### 5a. Enable System-Assigned or User-Assigned MI

1. Go to **Container App** → **Security** → **Identity**
2. Choose **User assigned** tab → **Add** → select `rg-proai-pdfextract-dev-mi`
3. Click **Save**

### 5b. Grant Storage Permissions

Go to **Storage Account** (`stproaipdfextractdev`) → **Access Control (IAM)** → **Add role assignment**:

| Role | Assignee |
|---|---|
| **Storage Blob Data Contributor** | `rg-proai-pdfextract-dev-mi` |
| **Storage Queue Data Contributor** | `rg-proai-pdfextract-dev-mi` |
| **Storage Queue Data Message Processor** | `rg-proai-pdfextract-dev-mi` |

> You need all 3 roles. The queue message processor role is required to receive/delete messages.

### 5c. Grant Key Vault Access (for AI API key)

Go to **Key Vault** (`kv-proai-pdfextract-dev`) → **Access Control (IAM)** → **Add role assignment**:

| Role | Assignee |
|---|---|
| **Key Vault Secrets User** | `rg-proai-pdfextract-dev-mi` |

Then store the AI API key as a secret:

1. Go to Key Vault → **Secrets** → **Generate/Import**
2. Name: `azure-ai-api-key`, Value: *(your API key)*

---

## Step 6: Test the Deployment

### 6a. Check Container Logs

1. Go to **Container App** → **Monitoring** → **Log stream**
2. You should see:
   ```
   PDF Extract JSON started — polling queue
   ```
3. If there are errors, check env vars are set correctly.

### 6b. Send a Test PDF

1. Go to **Storage Account** → **Containers** → `pdf-reviewed`
2. Navigate to `split-output/key-detail-files/`
3. Upload a test PDF (e.g., `HISCOX-#67756485-v1-TOUR_DES_FINANCES_NV_GVBF_Part1.pdf`)
4. This should trigger Event Grid → Queue → Container App picks it up

### 6c. Verify Results

Check these locations after ~30-60 seconds:

| Location | What to see |
|---|---|
| **Container App → Log stream** | Processing logs, extraction output |
| **Storage → `pdf-json-output`** | Extracted JSON file |
| **Storage → `pdf-reviewed/json-processed-pdf/`** | PDF moved here on success |
| **Storage → `pdf-reviewed/json-unprocessed-pdf/`** | PDF moved here on failure |

### 6d. Manual Queue Test (without Event Grid)

If Event Grid isn't wired yet, manually add a queue message:

1. Go to **Storage Account** → **Queues** → `pdf-extract-queue`
2. Click **Add message**
3. Paste this JSON (base64 encode the blob path):

```json
{
  "subject": "/blobServices/default/containers/pdf-reviewed/blobs/split-output/key-detail-files/test.pdf",
  "data": {
    "url": "https://stproaipdfextractdev.blob.core.windows.net/pdf-reviewed/split-output/key-detail-files/test.pdf"
  }
}
```

---

## Step 7: Wire Event Grid (Production Trigger)

Create an Event Grid subscription so new PDFs auto-trigger processing:

1. Go to **Storage Account** (`stproaipdfextractdev`) → **Events** → **+ Event Subscription**
2. Settings:

| Setting | Value |
|---|---|
| Name | `pdf-reviewed-to-queue` |
| Event Schema | **Event Grid Schema** |
| Filter to Event Types | **Blob Created** only |
| Endpoint Type | **Storage Queue** |
| Endpoint | `pdf-extract-queue` on `stproaipdfextractdev` |

3. Go to **Filters** tab → **Enable subject filtering**:

| Setting | Value |
|---|---|
| Subject Begins With | `/blobServices/default/containers/pdf-reviewed/blobs/split-output/key-detail-files/` |
| Subject Ends With | `.pdf` |

4. Click **Create**

---

## Step 7a: Event Grid Advanced Filter (Prevent Duplicate Processing)

**Why this is needed**: When a PDF is successfully processed, `move_to_success()` copies it to `json-processed-pdf/` inside the same `pdf-reviewed` container. This blob creation triggers Event Grid again, creating a duplicate queue message that causes the PDF to be reprocessed. The same applies to `move_to_failure()` → `json-unprocessed-pdf/`.

### Option A: Azure CLI (Recommended)

```bash
# 1. Check current subscription settings
az eventgrid event-subscription show \
  --name pdf-reviewed-to-queue \
  --source-resource-id "/subscriptions/<SUB_ID>/resourceGroups/rg-proai-pdfextract-dev/providers/Microsoft.Storage/storageAccounts/stproaipdfextractdev" \
  --output yaml

# 2. Add advanced filter to exclude post-processing paths
az eventgrid event-subscription update \
  --name pdf-reviewed-to-queue \
  --source-resource-id "/subscriptions/<SUB_ID>/resourceGroups/rg-proai-pdfextract-dev/providers/Microsoft.Storage/storageAccounts/stproaipdfextractdev" \
  --advanced-filter subject StringNotContains "json-processed-pdf" "json-unprocessed-pdf" \
  --subject-ends-with ".pdf"

# 3. Verify the filter was applied
az eventgrid event-subscription show \
  --name pdf-reviewed-to-queue \
  --source-resource-id "/subscriptions/<SUB_ID>/resourceGroups/rg-proai-pdfextract-dev/providers/Microsoft.Storage/storageAccounts/stproaipdfextractdev" \
  --query "filter" --output yaml
```

Replace `<SUB_ID>` with your Azure subscription ID.

### Option B: Azure Portal

1. Go to **Storage Account** (`stproaipdfextractdev`) → **Events** → click `pdf-reviewed-to-queue`
2. Go to **Filters** tab
3. Under **Advanced Filters**, click **Add new filter**:

| Key | Operator | Value |
|---|---|---|
| `subject` | **String does not contain** | `json-processed-pdf` |

4. Click **Add new filter** again:

| Key | Operator | Value |
|---|---|---|
| `subject` | **String does not contain** | `json-unprocessed-pdf` |

5. Click **Save**

### Defense-in-depth

The code also filters these paths in `queue_trigger.py` (`SKIP_PREFIXES`) and `app.py` (`process_batch`), so even if the Event Grid filter is misconfigured, duplicates are caught at the application layer.

---

## Test the Existing ones without upload

# In Cloud Shell — copy each blob to itself to trigger a new "created" event
az storage blob list \
  --account-name stproaipdfextractdev \
  --container-name pdf-reviewed \
  --prefix "split-output/key-detail-files/" \
  --auth-mode login \
  --query "[].name" -o tsv | while read blob; do
    az storage blob copy start \
      --account-name stproaipdfextractdev \
      --destination-container pdf-reviewed \
      --destination-blob "$blob" \
      --source-account-name stproaipdfextractdev \
      --source-container pdf-reviewed \
      --source-blob "$blob" \
      --auth-mode login
done


If that didnt work use the below:
az storage blob list \
  --account-name stproaipdfextractdev \
  --container-name pdf-reviewed \
  --prefix "split-output/key-detail-files/" \
  --query "[].name" -o tsv | while read blob; do
    az storage blob download \
      --account-name stproaipdfextractdev \
      --container-name pdf-reviewed \
      --name "$blob" \
      --auth-mode login \
      --file /tmp/retrigger.pdf --overwrite
    az storage blob upload \
      --account-name stproaipdfextractdev \
      --container-name pdf-reviewed \
      --name "$blob" \
      --file /tmp/retrigger.pdf --overwrite
done


## Updating the Image (Future Deployments)

# Delete old zip if exists
Remove-Item "C:\Users\SGOPAL\Documents\ProAI-PdfExtract\Phase 4\build.zip" -ErrorAction SilentlyContinue

# Zip all source files + Dockerfile + .dockerignore
Compress-Archive -Path `
"C:\Users\SGOPAL\Documents\ProAI-PdfExtract\Phase 4\Dockerfile",`
"C:\Users\SGOPAL\Documents\ProAI-PdfExtract\Phase 4\.dockerignore",`
"C:\Users\SGOPAL\Documents\ProAI-PdfExtract\Phase 4\requirements.txt",`
"C:\Users\SGOPAL\Documents\ProAI-PdfExtract\Phase 4\app.py",`
"C:\Users\SGOPAL\Documents\ProAI-PdfExtract\Phase 4\blob_io.py",`
"C:\Users\SGOPAL\Documents\ProAI-PdfExtract\Phase 4\queue_trigger.py",`
"C:\Users\SGOPAL\Documents\ProAI-PdfExtract\Phase 4\phase4_extract.py",`
"C:\Users\SGOPAL\Documents\ProAI-PdfExtract\Phase 4\pdf_section_finder.py",`
"C:\Users\SGOPAL\Documents\ProAI-PdfExtract\Phase 4\output_from_riskdetails_examination_function.py" `
-DestinationPath "C:\Users\SGOPAL\Documents\ProAI-PdfExtract\Phase 4\build_5.zip" -Force

# Add prompts folder
Compress-Archive -Path "C:\Users\SGOPAL\Documents\ProAI-PdfExtract\Phase 4\prompts" `
-Update -DestinationPath "C:\Users\SGOPAL\Documents\ProAI-PdfExtract\Phase 4\build_5.zip"

# Upload to Blob container

```bash
# Create a container for build files
az storage container create \
  --account-name stproaipdfextractdev \
  --name build-artifacts
```

# Use the below command to unzip and create image

```bash
# Download and extract
mkdir -p ~/pdf-extract-build && cd ~/pdf-extract-build
az storage blob download \
  --account-name stproaipdfextractdev \
  --container-name build-artifacts \
  --name build_5.zip \
  --file build_5.zip
unzip -o build_5.zip

ls -R ~/pdf-extract-build

# Build image
# In Azure Cloud Shell (after uploading updated files):
az acr build \
  --registry crproaipdfextract \
  --image proai-pdf-extract-json:v7 \
  .

# Update the Container App to use new image:
az containerapp update \
  --name ca-proai-pdfextract-dev \
  --resource-group rg-proai-pdfextract-dev \
  --image crproaipdfextract.azurecr.io/proai-pdf-extract-json:v7

```

When you make code changes:
Upload the changed file to cloud Shell and move them

Example
```
cd ~/pdf-extract-build
ls -R ~/pdf-extract-build
mv ~/app.py ~/pdf-extract-build/
```

```bash
# In Azure Cloud Shell (after uploading updated files):
az acr build \
  --registry crproaipdfextract \
  --image proai-pdf-extract-json:v3 \
  .

# Update the Container App to use new image:
az containerapp update \
  --name ca-proai-pdfextract-dev \
  --resource-group rg-proai-pdfextract-dev \
  --image crproaipdfextract.azurecr.io/proai-pdf-extract-json:v3
```

Or via Portal: Container App → **Containers** → **Edit and deploy** → change image tag to `v3`.

---

## Queue Trigger Architecture — Deep Dive

This section explains the complete message flow from PDF upload to JSON output, how each module works, and how the safety mechanisms protect the pipeline.

---

### End-to-End Message Flow

```
USER UPLOADS PDF
       │
       ▼
┌─────────────────────────────────────────────────────────┐
│  Azure Blob Storage (stproaipdfextractdev)               │
│  Container: pdf-reviewed/split-output/key-detail-files/  │
└────────────────────────┬────────────────────────────────┘
                         │ Blob Created event
                         ▼
┌─────────────────────────────────────────────────────────┐
│  Event Grid Subscription (pdf-reviewed-to-queue)         │
│  Filter: subject begins with .../key-detail-files/       │
│  Filter: subject ends with .pdf                          │
│  Delivery: at-least-once (may send duplicates)           │
└────────────────────────┬────────────────────────────────┘
                         │ Base64-encoded JSON message
                         ▼
┌─────────────────────────────────────────────────────────┐
│  Storage Queue (pdf-extract-queue)                       │
│  Messages sit here until Container App polls them        │
│  Each message contains: subject (blob path), data (URL)  │
└────────────────────────┬────────────────────────────────┘
                         │ QueueListener polls every 10s
                         ▼
┌─────────────────────────────────────────────────────────┐
│  Container App (ca-proai-pdfextract-dev)                 │
│                                                          │
│  ┌─────────────────────────────────────────────────┐     │
│  │  queue_trigger.py — QueueListener               │     │
│  │  • collect_batch(): 5-min window, polls queue   │     │
│  │  • Parses Event Grid messages (base64 + JSON)   │     │
│  │  • Deduplicates by blob_path                    │     │
│  │  • Routes poison messages (>5 dequeue attempts) │     │
│  │  • Caps batch at MAX_BATCH_SIZE (100)           │     │
│  └──────────────────────┬──────────────────────────┘     │
│                         │ list[QueueMessage]              │
│                         ▼                                │
│  ┌─────────────────────────────────────────────────┐     │
│  │  app.py — process_batch()                       │     │
│  │  • Downloads all PDFs from blob (blob_io.py)    │     │
│  │  • Runs extract_pdf() per PDF concurrently      │     │
│  │  • Circuit breaker: skips if AI endpoint down   │     │
│  │  • Uploads JSON immediately as each completes   │     │
│  └──────────────────────┬──────────────────────────┘     │
│                         │                                │
│                    ┌────┴────┐                            │
│                    ▼         ▼                            │
│               SUCCESS     FAILURE                        │
│   ┌───────────────────┐ ┌──────────────────────┐         │
│   │ Upload JSON to    │ │ Move PDF to           │         │
│   │ pdf-json-output/  │ │ json-unprocessed-pdf/ │         │
│   │ Move PDF to       │ │ Write deadletter to   │         │
│   │ json-processed-pdf│ │ deadletter-events/    │         │
│   │ Delete queue msg  │ │ Delete queue msg      │         │
│   └───────────────────┘ └──────────────────────┘         │
└─────────────────────────────────────────────────────────┘
```

---

### Module Breakdown

#### 1. `queue_trigger.py` — QueueListener

**Purpose**: Polls Azure Storage Queue and collects messages into batches for processing.

**Authentication** (lines 53-82):
- **Local dev**: Uses `AZURE_STORAGE_CONNECTION_STRING` env var (connection string)
- **Production**: Uses `DefaultAzureCredential` with Managed Identity (`AZURE_CLIENT_ID`)
- Both main queue (`pdf-extract-queue`) and poison queue (`pdf-extract-queue-poison`) use the same auth

**Message Parsing** (`_parse_message`, lines 92-139):
- Event Grid base64-encodes queue messages. The parser tries base64 decode first, falls back to plain JSON
- Extracts blob path from the Event Grid `subject` field: `/blobServices/default/containers/pdf-reviewed/blobs/<blob_path>`
- Fallback: extracts path from the `data.url` field if subject parsing fails
- Returns `None` for unparseable messages (they get deleted to prevent infinite loops)

**Batch Collection** (`collect_batch`, lines 196-267):
```
Window opens (time = 0)
  │
  ├── Poll 1: receive_messages(max=32, visibility_timeout=600)
  │   └── Got 5 messages → parse, dedup, add to batch
  │   └── Sleep 1s
  │
  ├── Poll 2: receive_messages(max=32, visibility_timeout=600)
  │   └── Got 0 messages → sleep 10s
  │
  ├── Poll 3: receive_messages(max=32, visibility_timeout=600)
  │   └── Got 70 messages → parse, dedup, add to batch
  │   └── Sleep 1s
  │
  ├── ... (continues polling every 1-10s)
  │
  Window closes (time = 300s)
  └── Returns all 75 messages as one batch
```

Key parameters:
| Parameter | Value | Purpose |
|---|---|---|
| `BATCH_WINDOW_SECONDS` | 300 (5 min) | How long to collect messages before processing |
| `VISIBILITY_TIMEOUT_SECONDS` | 300 (5 min) | How long a received message stays invisible to other consumers |
| `POLL_INTERVAL_SECONDS` | 10 | Sleep between polls when queue is empty |
| `MAX_MESSAGES_PER_POLL` | 32 | Azure Queue SDK max per `receive_messages` call |
| `MAX_BATCH_SIZE` | 100 | Hard cap on batch size (closes window early if reached) |

**Visibility Timeout Explained**:
When `receive_messages()` is called, each returned message becomes **invisible** to all other consumers for `VISIBILITY_TIMEOUT_SECONDS` (300s). This prevents duplicate processing. The message is only truly removed when `delete_message()` is called after successful processing. If the app crashes, messages automatically reappear after the visibility timeout expires.

**Message Lifecycle**:
| State | What happens | Message outcome |
|---|---|---|
| Received by `collect_batch` | Message becomes invisible for 600s | In batch list |
| Processed successfully | `delete_message()` called | Permanently removed |
| Processing failed | `delete_message()` called, PDF moved to failure | Permanently removed |
| Circuit breaker skip | `release_message()` sets visibility to 0 | Immediately visible again |
| App crashes mid-processing | Visibility timeout expires after 600s | Reappears in queue |
| Dequeue count > 5 | Moved to poison queue | In `pdf-extract-queue-poison` |
| Unparseable message | Deleted immediately | Permanently removed |
| Duplicate blob_path | Deleted immediately | Permanently removed |

**Deduplication** (lines 236-242):
Event Grid guarantees at-least-once delivery, meaning the same PDF upload can produce multiple queue messages. `collect_batch` tracks `seen_paths: set[str]` and deletes duplicate messages for the same blob path within a batch.

**Poison Queue** (`_send_to_poison`, lines 143-159):
After 5 failed dequeue attempts (`MAX_DEQUEUE_COUNT`), a message is moved to `pdf-extract-queue-poison` with metadata (original event, blob path, dequeue count, reason). The original message is deleted. Check the poison queue in Azure Portal to investigate persistent failures.

**Continuous Polling** (`poll_forever`, lines 271-294):
```
┌──────────────────────────────────────────────┐
│              poll_forever loop                │
│                                              │
│  ┌─► on_tick() — write health timestamp      │
│  │                                           │
│  ├─► collect_batch() — 5 min window          │
│  │                                           │
│  ├─► if batch not empty:                     │
│  │     process_callback(batch)               │
│  │                                           │
│  └── loop back ◄─────────────────────────────│
│                                              │
│  Exits when: stop() called (SIGTERM/SIGINT)  │
└──────────────────────────────────────────────┘
```

---

#### 2. `blob_io.py` — BlobIO

**Purpose**: All Azure Blob Storage read/write operations for the pipeline.

**Operations**:
| Method | What it does |
|---|---|
| `download_pdf(blob_path)` | Downloads PDF from `pdf-reviewed/<blob_path>` to local temp file |
| `upload_json(local_path)` | Uploads extracted JSON to `pdf-json-output/` container |
| `move_to_success(blob_path)` | Moves PDF to `pdf-reviewed/json-processed-pdf/` |
| `move_to_failure(blob_path)` | Moves PDF to `pdf-reviewed/json-unprocessed-pdf/` |
| `write_deadletter(blob_path, error)` | Writes failure record to `deadletter-events/phase4/` |

**Move = Download + Upload + Delete** (lines 119-147):
Azure Blob `start_copy_from_url` fails with Managed Identity because it passes an unauthenticated source URL. Instead, `move_blob()` downloads the blob content into memory, uploads it to the destination, then deletes the source. This works with both connection string and MI auth. PDFs are 1-5 MB so memory usage is minimal.

**Retry Policy** (lines 40-42):
`ExponentialRetry(initial_backoff=2, increment_base=3, retry_total=5)` on the `BlobServiceClient`. Automatically retries transient Storage failures (network glitches, throttling) with exponential backoff.

---

#### 3. `app.py` — Container App Entry Point

**Purpose**: Orchestrates the full pipeline — connects queue messages to PDF extraction to blob output.

**Two Modes**:
- `python app.py` — **Queue mode** (production): polls queue forever, processes batches
- `python app.py --local test_docs/` — **Local mode** (dev): processes local PDFs, skips queue/blob

**Batch Processing Flow** (`process_batch`, lines 147-249):
```
process_batch(messages: list[QueueMessage])
│
├── Step 1: Download all PDFs from blob
│   for each message:
│     ├── extend_visibility(msg) — reset the 10-min clock
│     ├── download_pdf(msg.blob_path) → local temp file
│     └── on failure: move_to_failure() + delete_message()
│
├── Step 2: Extract + upload concurrently
│   asyncio.gather(all PDFs):
│     for each PDF:
│       ├── Check circuit breaker → if OPEN: release_message(), skip
│       ├── extract_pdf(local_path) — AI Foundry calls (8 sections parallel)
│       ├── on success:
│       │   ├── upload_json() to pdf-json-output/
│       │   ├── move_to_success() → json-processed-pdf/
│       │   ├── delete_message()
│       │   └── circuit breaker: record_success()
│       └── on failure:
│           ├── move_to_failure() → json-unprocessed-pdf/
│           ├── write_deadletter()
│           ├── delete_message()
│           └── circuit breaker: record_failure()
│
└── Cleanup: remove temp files + log stats
```

**Concurrency Control** (line 160):
`asyncio.Semaphore(MAX_CONCURRENT_PDFS)` limits how many PDFs are processed simultaneously (default: 20). Each PDF makes 8 parallel AI API calls internally, so 20 PDFs = up to 160 concurrent API calls (controlled separately by `MAX_CONCURRENT_API_CALLS` in `phase4_extract.py`).

---

### Safety Mechanisms

#### Circuit Breaker (`app.py`, lines 83-115)

Protects against AI Foundry outages. Without it, if the AI endpoint is down, every PDF wastes 3 retries x 8 sections = 24 failed API calls before giving up.

```
State: CLOSED (normal)
  │
  ├── PDF fails → failure_count++
  ├── PDF fails → failure_count++
  ├── PDF fails → failure_count++ (= threshold 3)
  │
  ▼
State: OPEN (tripped)
  │
  ├── All subsequent PDFs: skip + release_message()
  │   (messages return to queue immediately)
  │
  ├── Wait 300 seconds...
  │
  ▼
State: CLOSED (auto-reset)
  │
  └── Next PDF attempted normally
      ├── Success → stays CLOSED
      └── Failure → counting starts again
```

**Important**: When the circuit breaker skips a PDF, it calls `release_message()` which sets the message visibility timeout to 0. This makes the message immediately visible in the queue again, so the next batch window picks it up instead of waiting 10 minutes for the visibility timeout to expire.

#### Health Probe (`app.py`, lines 69-78 + `Dockerfile` HEALTHCHECK)

The Container App has no HTTP endpoint (ingress disabled), so a file-based liveness probe is used:
1. `_touch_health()` writes the current Unix timestamp to `/tmp/phase4_health` every poll iteration
2. Docker HEALTHCHECK reads this file every 30s and fails if the timestamp is older than 900s (15 min)
3. If the app hangs (e.g., deadlock in extraction), the health check fails → Azure restarts the container

#### Retry Policy (all modules)

Both `BlobServiceClient` and `QueueClient` have `ExponentialRetry` configured:
- `initial_backoff=2` — first retry after 2 seconds
- `increment_base=3` — each subsequent retry waits 3x longer
- `retry_total=5` — up to 5 retries before raising an exception
- Covers: network timeouts, HTTP 429 (throttling), HTTP 500/503 (transient Azure errors)

#### Graceful Shutdown (`app.py`, lines 258-265)

When Azure Container Apps scales down or restarts a container, it sends `SIGTERM`. The signal handler calls `listener.stop()`, which sets `_running = False`. The current batch finishes processing, then the app exits cleanly. Messages for unfinished PDFs are NOT deleted, so they reappear in the queue after the visibility timeout.

---

### Timing and Throughput

**Per-PDF processing**: ~13 seconds average (8 parallel AI API calls)

**Batch cycle timeline**:
```
0:00 ──── Batch window opens, polling queue every 10s
          Messages arrive from Event Grid during this window
5:00 ──── Batch window closes, batch sent to process_batch()
5:00 ──── All PDFs downloaded from blob
5:10 ──── Extraction starts (up to 20 PDFs concurrent)
          Each PDF: ~13s (AI calls) + upload JSON + move blob
7:30 ──── Batch complete (~2.5 min for 20 PDFs)
7:30 ──── Next batch window opens immediately
          ...repeats
```

**Worst case for a single PDF**: 5 min (arrived just after window opened) + 5 min (batch window) + 13s (extraction) = ~10 min from upload to JSON output.

**Best case**: 0s wait (arrived during window) + 13s extraction = ~13s from window close to JSON.

---

### Configuration Reference

All configurable via environment variables on the Container App:

| Variable | Default | Set In | Purpose |
|---|---|---|---|
| `QUEUE_BATCH_WINDOW_SECONDS` | 300 | `queue_trigger.py` | Batch collection window (seconds) |
| `MAX_BATCH_SIZE` | 100 | `queue_trigger.py` | Max messages per batch |
| `MAX_CONCURRENT_PDFS` | 20 | `app.py` | Concurrent PDF processing limit |
| `MAX_CONCURRENT_API_CALLS` | 20 | `phase4_extract.py` | Concurrent AI API calls limit |
| `HEALTH_STALE_SECONDS` | 900 | `app.py` | Health file staleness threshold (seconds) |
| `LOG_LEVEL` | INFO | `app.py` | Logging verbosity (DEBUG/INFO/WARNING/ERROR) |

**Not configurable via env** (change in code):
| Constant | Value | File | Purpose |
|---|---|---|---|
| `VISIBILITY_TIMEOUT_SECONDS` | 600 | `queue_trigger.py:32` | Message invisibility window |
| `POLL_INTERVAL_SECONDS` | 10 | `queue_trigger.py:33` | Sleep between empty polls |
| `MAX_DEQUEUE_COUNT` | 5 | `queue_trigger.py:31` | Poison queue threshold |
| `CircuitBreaker threshold` | 3 | `app.py:115` | Consecutive failures to trip |
| `CircuitBreaker reset` | 300s | `app.py:115` | Seconds before auto-reset |

---

### Blob Container Map

```
stproaipdfextractdev
│
├── pdf-reviewed/                          (INPUT_CONTAINER)
│   ├── split-output/key-detail-files/     ← PDFs arrive here from Phase 1-3
│   ├── retry-output/key-detail-files/     ← Retried PDFs from Phase 1-3
│   ├── json-processed-pdf/                ← SUCCESS: PDFs moved here after JSON extracted
│   └── json-unprocessed-pdf/              ← FAILURE: PDFs moved here on extraction error
│
├── pdf-json-output/                       (OUTPUT_CONTAINER)
│   └── <filename>.json                    ← Extracted JSON files (one per PDF)
│
├── deadletter-events/                     (DEADLETTER_CONTAINER)
│   └── phase4/                            ← Failure records with error details + timestamp
│
├── pdf-extract-queue                      (QUEUE — not a blob container)
│   └── Messages: Event Grid blob-created events
│
└── pdf-extract-queue-poison               (POISON QUEUE)
    └── Messages: Failed after 5 dequeue attempts
```

---

## Troubleshooting

| Issue | Fix |
|---|---|
| Container keeps restarting | Check **Log stream** for errors. Usually missing env vars. |
| `No module named 'azure'` | Image build failed — check ACR build logs |
| Queue messages not picked up | Verify MI has `Storage Queue Data Message Processor` role |
| PDF download fails | Verify MI has `Storage Blob Data Contributor` role |
| AI API returns 401 | Check `AZURE_AI_API_KEY` env var or Key Vault access |
| Container exits immediately | This is normal if no `--local` flag and queue auth fails |

---

## Resource Summary

| Resource | Name | Purpose |
|---|---|---|
| Container Registry | `crproaipdfextract` | Docker image store |
| Container App Environment | `cae-proai-pdfextract-dev` | Hosting environment |
| Container App | `ca-proai-pdfextract-dev` | PDF Extract JSON runtime |
| Storage Account | `stproaipdfextractdev` | Blob + Queue + Table |
| Managed Identity | `rg-proai-pdfextract-dev-mi` | Auth for all Azure services |
| Key Vault | `kv-proai-pdfextract-dev` | AI API key storage |
| App Insights | `appi-proai-pdfextract-dev` | Monitoring + logs |

# Storage Queue Setup Guide (No Admin Access)

## Prerequisites
- Azure CLI installed (`az --version`)
- Logged in (`az login`)
- Contributor role on `rg-proai-pdfextract-dev` (or ask admin for Storage Queue Data Contributor on storage account)

---

## Option A: Azure CLI Commands (Copy-Paste Ready)

### Step 1: Verify Access & Set Variables

```bash
# Login and set subscription
az login
az account show --query "{name:name, id:id}" -o table

# Set variables (reuse throughout)
RG="rg-proai-pdfextract-dev"
STORAGE="stproaipdfextractdev"
QUEUE_NAME="pdf-extract-queue"
LOCATION="uksouth"
```

### Step 2: Verify Storage Account Exists

```bash
az storage account show \
  --name $STORAGE \
  --resource-group $RG \
  --query "{name:name, location:primaryLocation, kind:kind}" \
  -o table
```

> If this fails with AuthorizationFailed, you need your admin to grant you **Storage Account Contributor** or **Storage Queue Data Contributor** role on `stproaipdfextractdev`.

### Step 3: Get Storage Account Key (for CLI operations)

```bash
# Get connection string (needed for queue creation via CLI)
CONN_STR=$(az storage account show-connection-string \
  --name $STORAGE \
  --resource-group $RG \
  --query connectionString -o tsv)

echo $CONN_STR
# Save this — you'll need it for .env file too
```

> **No access to keys?** Ask admin to run this and share the connection string, OR ask admin to assign you the role:
> ```bash
> # Admin runs this to grant you queue access
> az role assignment create \
>   --assignee YOUR_EMAIL@domain.com \
>   --role "Storage Queue Data Contributor" \
>   --scope /subscriptions/{sub-id}/resourceGroups/rg-proai-pdfextract-dev/providers/Microsoft.Storage/storageAccounts/stproaipdfextractdev
> ```

### Step 4: Create the Queue

```bash
az storage queue create \
  --name $QUEUE_NAME \
  --connection-string "$CONN_STR"
```

Expected output: `{ "created": true }`

### Step 5: Create the Poison Queue (Deadletter)

```bash
az storage queue create \
  --name "${QUEUE_NAME}-poison" \
  --connection-string "$CONN_STR"
```

> Azure Storage Queues don't have native poison queues — you handle this in code. But creating a dedicated queue now means your `queue_trigger.py` can move messages there after 5 failed dequeue attempts.

### Step 6: Verify Queues Exist

```bash
az storage queue list \
  --connection-string "$CONN_STR" \
  --query "[?contains(name,'pdf')]" \
  -o table
```

Expected output:
```
Name
--------------------------
pdf-extract-queue
pdf-extract-queue-poison
```

### Step 7: Test — Send a Message

```bash
# Send test message (base64 encoded by default)
az storage message put \
  --queue-name $QUEUE_NAME \
  --content '{"blob_path": "pdf-reviewed/split-output/key-detail-files/test.pdf", "source": "manual-test"}' \
  --connection-string "$CONN_STR"
```

### Step 8: Test — Peek at Messages (Non-Destructive)

```bash
az storage message peek \
  --queue-name $QUEUE_NAME \
  --num-messages 5 \
  --connection-string "$CONN_STR" \
  -o table
```

### Step 9: Test — Receive and Delete a Message

```bash
# Receive (makes message invisible for 30s)
az storage message get \
  --queue-name $QUEUE_NAME \
  --connection-string "$CONN_STR" \
  -o json

# Delete (use id and popReceipt from above output)
az storage message delete \
  --queue-name $QUEUE_NAME \
  --id "MESSAGE_ID_HERE" \
  --pop-receipt "POP_RECEIPT_HERE" \
  --connection-string "$CONN_STR"
```

### Step 10: Create Event Grid Subscription (Queue as Endpoint)

This wires Phase 1-3 blob events → Storage Queue so your Container App gets triggered.

```bash
# Get storage account resource ID
STORAGE_ID=$(az storage account show \
  --name $STORAGE \
  --resource-group $RG \
  --query id -o tsv)

# Create Event Grid subscription: blob created in pdf-reviewed → queue message
az eventgrid event-subscription create \
  --name "pdf-to-json-queue" \
  --source-resource-id "$STORAGE_ID" \
  --endpoint-type storagequeue \
  --endpoint "${STORAGE_ID}/queueservices/default/queues/${QUEUE_NAME}" \
  --included-event-types Microsoft.Storage.BlobCreated \
  --subject-begins-with "/blobServices/default/containers/pdf-reviewed/blobs/split-output/key-detail-files/" \
  --subject-ends-with ".pdf"
```

> **Explanation**: This subscription filters for `.pdf` files created in `pdf-reviewed/split-output/key-detail-files/` and pushes a message to `pdf-extract-queue`. The message body is the Event Grid event schema containing the blob URL.

> **No Event Grid access?** Ask admin to run this command. The `--subject-begins-with` and `--subject-ends-with` filters are critical to avoid triggering on non-PDF or wrong-folder uploads.

### Step 11: Also Subscribe to Retry Path

```bash
az eventgrid event-subscription create \
  --name "phase4-pdf-retry-to-queue" \
  --source-resource-id "$STORAGE_ID" \
  --endpoint-type storagequeue \
  --endpoint "${STORAGE_ID}/queueservices/default/queues/${QUEUE_NAME}" \
  --included-event-types Microsoft.Storage.BlobCreated \
  --subject-begins-with "/blobServices/default/containers/pdf-reviewed/blobs/retry-output/key-detail-files/" \
  --subject-ends-with ".pdf"
```

### Step 12: Verify Event Grid Subscriptions

```bash
az eventgrid event-subscription list \
  --source-resource-id "$STORAGE_ID" \
  --query "[].{name:name, destination:destination.endpointType}" \
  -o table
```

### Step 13: Update .env File

Add to your local `.env`:
```bash
AZURE_STORAGE_CONNECTION_STRING="DefaultEndpointsProtocol=https;AccountName=stproaipdfextractdev;AccountKey=XXXXX;EndpointSuffix=core.windows.net"
AZURE_STORAGE_ACCOUNT_NAME="stproaipdfextractdev"
AZURE_STORAGE_QUEUE_NAME="pdf-extract-queue"
QUEUE_BATCH_WINDOW_SECONDS="300"
MAX_CONCURRENT_PDFS="20"
```

---

## Option B: Portal Steps (If CLI Fails Due to Permissions)

1. Go to **Azure Portal** → `stproaipdfextractdev` storage account
2. Left menu → **Queues** → **+ Queue** → Name: `pdf-extract-queue` → Create
3. Repeat for `pdf-extract-queue-poison`
4. Left menu → **Events** → **+ Event Subscription**:
   - Name: `pdf-to-json-queue`
   - Event Schema: Event Grid Schema
   - Filter to Event Types: **Blob Created** only
   - Endpoint Type: **Storage Queue**
   - Endpoint: select `pdf-extract-queue`
   - Filters tab → Enable subject filtering:
     - Subject Begins With: `/blobServices/default/containers/pdf-reviewed/blobs/split-output/key-detail-files/`
     - Subject Ends With: `.pdf`
5. Repeat step 4 for retry path (`retry-output/key-detail-files/`)

---

## Queue Message Format (Event Grid Schema)

When Event Grid pushes to the queue, the message body looks like this:

```json
{
  "topic": "/subscriptions/.../storageAccounts/stproaipdfextractdev",
  "subject": "/blobServices/default/containers/pdf-reviewed/blobs/split-output/key-detail-files/HISCOX-sample-Part1.pdf",
  "eventType": "Microsoft.Storage.BlobCreated",
  "id": "unique-event-id",
  "data": {
    "api": "PutBlob",
    "contentType": "application/pdf",
    "contentLength": 245760,
    "blobType": "BlockBlob",
    "url": "https://stproaipdfextractdev.blob.core.windows.net/pdf-reviewed/split-output/key-detail-files/HISCOX-sample-Part1.pdf"
  },
  "eventTime": "2026-04-11T10:30:00Z"
}
```

Your `queue_trigger.py` should parse `data.url` or `subject` to get the blob path.

---

## Troubleshooting

| Issue | Fix |
|---|---|
| `AuthorizationFailed` on queue create | Need **Storage Queue Data Contributor** role on storage account |
| `AuthorizationFailed` on Event Grid | Need **EventGrid EventSubscription Contributor** role on storage account |
| Queue exists but no messages arrive | Check Event Grid subscription filters match blob path exactly |
| Messages arrive but are garbled | Event Grid sends base64-encoded JSON — decode in `queue_trigger.py` |
| Messages reappear after processing | You must explicitly delete messages after processing — visibility timeout just hides them temporarily |

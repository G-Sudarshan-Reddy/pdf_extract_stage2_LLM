# Docker & Container Apps — Beginner's Complete Guide

A comprehensive reference for understanding Docker, our Dockerfile, and how it all connects to Azure Container Apps. No prior Docker knowledge required.

---

## Table of Contents

1. [What is Docker? (The Basics)](#1-what-is-docker-the-basics)
2. [Key Docker Concepts](#2-key-docker-concepts)
3. [Our Dockerfile — Line-by-Line Explanation](#3-our-dockerfile--line-by-line-explanation)
4. [How the Application Starts — Entry Point & Call Hierarchy](#4-how-the-application-starts--entry-point--call-hierarchy)
5. [The .dockerignore File](#5-the-dockerignore-file)
6. [What is Azure Container Apps?](#6-what-is-azure-container-apps)
7. [How Docker Integrates with Azure](#7-how-docker-integrates-with-azure)
8. [Docker Best Practices](#8-docker-best-practices)
9. [Common Docker Commands](#9-common-docker-commands)
10. [Glossary](#10-glossary)

---

## 1. What is Docker? (The Basics)

### The Problem Docker Solves

Imagine you build a Python app on your Windows laptop. It works perfectly. You hand it to a colleague on a Mac — it breaks. Different Python version, missing libraries, different OS paths. Docker solves this by packaging your app **and its entire environment** into a single portable unit called a **container**.

### The Analogy

Think of Docker like a **shipping container** in the real world:

```
Without Docker:                          With Docker:
┌─────────────────────┐                  ┌─────────────────────┐
│  Your Laptop        │                  │  Shipping Container  │
│  - Python 3.11      │                  │  ┌─────────────────┐│
│  - Windows 11       │   "Works on      │  │ Python 3.11     ││
│  - pip packages     │    my machine!"  │  │ Linux (Debian)   ││
│  - your code        │                  │  │ All pip packages ││
│                     │                  │  │ Your code        ││
└─────────────────────┘                  │  │ Prompt files     ││
                                         │  └─────────────────┘│
        ↓ Different OS?                  └─────────────────────┘
        ↓ Missing packages?                      ↓
        ✗ BREAKS                          ✓ Runs ANYWHERE
                                           (any cloud, any OS)
```

### Three Core Pieces

| Piece | What It Is | Real-World Analogy |
|---|---|---|
| **Dockerfile** | A recipe (text file) that tells Docker how to build your container | A blueprint for building a house |
| **Image** | The built result of a Dockerfile — a frozen snapshot of your app + environment | A finished house blueprint (read-only template) |
| **Container** | A running instance of an image — your app actually executing | A house someone is living in (running instance) |

The flow is always: **Dockerfile** → (build) → **Image** → (run) → **Container**

---

## 2. Key Docker Concepts

### Layers

Every instruction in a Dockerfile creates a **layer**. Docker caches layers. If a layer hasn't changed, Docker reuses the cached version instead of rebuilding it. This is why the order of instructions matters.

```
Layer 1:  FROM python:3.11-slim          ← Base OS + Python (cached, rarely changes)
Layer 2:  RUN apt-get install ...        ← System libraries (cached)
Layer 3:  COPY requirements.txt + pip    ← Python packages (cached unless requirements.txt changes)
Layer 4:  COPY *.py files               ← Your code (rebuilt every time code changes)
Layer 5:  COPY prompts/                  ← Prompt files (rebuilt if prompts change)
```

**Why this matters**: If you only change your Python code, Docker skips layers 1-3 (cached) and only rebuilds layers 4-5. This makes builds fast.

### Volumes vs. COPY

| Method | When to Use | Example |
|---|---|---|
| `COPY` | Files baked INTO the image at build time | Code, requirements, prompts |
| Volume | Files mounted FROM the host at run time | `.env` files, test data |

We use `COPY` for our code (it must be inside the image) and `--env-file` for secrets (never baked into images).

### Port Mapping

Our Container App does NOT use port mapping because it polls a queue (no HTTP server). But if it did:
- `EXPOSE 8080` in the Dockerfile tells Docker the container listens on port 8080
- `-p 8080:8080` when running maps host port → container port

---

## 3. Our Dockerfile — Line-by-Line Explanation

Here is our complete Dockerfile with detailed annotations:

```dockerfile
# ─── LINE 1: Base Image ──────────────────────────────────────────────────────
FROM python:3.11-slim
```

**What it does**: Pulls the official Python 3.11 image from Docker Hub (a public image registry). The `slim` variant is a minimal Debian Linux image (~120MB vs ~900MB for the full version). It includes Python 3.11, pip, and basic OS tools — nothing else.

**Why `slim`**: Smaller image = faster downloads, faster deployments, smaller attack surface. We only add what we actually need.

**Why `3.11`**: Matches our development Python version. Using a specific version (not `latest`) ensures consistent behavior.

```dockerfile
# ─── LINES 3-7: System Dependencies ──────────────────────────────────────────
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        libgl1 \
        libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*
```

**What it does**: Installs two Linux system libraries that **PyMuPDF** (our PDF rendering library) needs. These are C libraries that Python packages can't install themselves.

| Library | Purpose |
|---|---|
| `libgl1` | OpenGL graphics library — PyMuPDF uses it for rendering PDF pages to images |
| `libglib2.0-0` | GLib utility library — low-level dependency required by PyMuPDF's C bindings |

**Breaking down the command**:
- `apt-get update` — refreshes the package index (like "check for available packages")
- `apt-get install -y` — install packages, `-y` means "yes" to all prompts (no interactive input in Docker)
- `--no-install-recommends` — only install the package itself, skip optional "recommended" extras (keeps image small)
- `&&` — chain commands so they run in a single layer (fewer layers = smaller image)
- `rm -rf /var/lib/apt/lists/*` — deletes the package index cache after installing (saves ~30MB)

```dockerfile
# ─── LINE 9: Working Directory ────────────────────────────────────────────────
WORKDIR /app
```

**What it does**: Creates the `/app` directory inside the container and sets it as the current working directory. All subsequent `COPY`, `RUN`, and `CMD` instructions execute relative to `/app`. Like running `mkdir /app && cd /app`.

```dockerfile
# ─── LINES 11-12: Install Python Dependencies ────────────────────────────────
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
```

**What it does**: Copies `requirements.txt` into the container, then installs all Python packages.

**Why copy requirements.txt FIRST (before code)?** This is a **layer caching optimization**:
- If `requirements.txt` hasn't changed, Docker uses the cached layer with all packages already installed
- Your code changes frequently, but packages rarely change
- Without this trick, every code change would re-install all pip packages (~2-3 minutes wasted)

| Flag | Purpose |
|---|---|
| `--no-cache-dir` | Don't save pip's download cache inside the image (saves ~50-100MB) |
| `-r requirements.txt` | Install from the requirements file |

**Packages installed** (from our `requirements.txt`):
| Package | Purpose |
|---|---|
| `pymupdf` | PDF rendering — converts pages to images for AI vision |
| `aiohttp` | Async HTTP — makes parallel API calls to Azure AI Foundry |
| `python-dotenv` | Loads `.env` file for local development |
| `pdfplumber` | PDF text extraction for validation |
| `azure-storage-blob` | Download PDFs from / upload JSONs to Azure Blob Storage |
| `azure-storage-queue` | Poll Azure Storage Queue for processing messages |
| `azure-identity` | Authenticate with Azure via Managed Identity (prod) |
| `azure-monitor-opentelemetry` | Send logs/metrics to Application Insights |

```dockerfile
# ─── LINES 14-20: Copy Application Code ──────────────────────────────────────
COPY phase4_extract.py .
COPY pdf_section_finder.py .
COPY output_from_riskdetails_examination_function.py .
COPY blob_io.py .
COPY queue_trigger.py .
COPY app.py .
```

**What it does**: Copies each Python module into `/app/` inside the container. We copy files individually (not `COPY . .`) to:
1. Have explicit control over what goes into the image
2. Avoid accidentally copying `.env`, test data, or other sensitive files
3. Make the Dockerfile self-documenting — you can see exactly which files are included

**The 6 files and their roles**:

| File | Role | Called By |
|---|---|---|
| `app.py` | **Entry point** — starts the application | Docker ENTRYPOINT |
| `queue_trigger.py` | Polls Azure Queue for new PDF messages | `app.py` |
| `blob_io.py` | Downloads PDFs from / uploads JSONs to blob storage | `app.py` |
| `phase4_extract.py` | Core extraction pipeline (AI calls, validation) | `app.py` via `extract_batch()` |
| `pdf_section_finder.py` | Detects section boundaries in PDFs (no AI) | `phase4_extract.py` |
| `output_from_riskdetails_examination_function.py` | Extracts RISK DETAILS wording | `phase4_extract.py` |

```dockerfile
# ─── LINE 22: Copy Prompts Directory ─────────────────────────────────────────
COPY prompts/ prompts/
```

**What it does**: Copies the entire `prompts/` folder into `/app/prompts/` inside the container. This folder contains the AI prompt templates for each of the 8 MRC document sections. Without these files, the extraction pipeline would fail — it reads prompt text from these files at runtime.

```dockerfile
# ─── LINES 24-25: Non-Root User ──────────────────────────────────────────────
RUN useradd -m appuser && chown -R appuser:appuser /app
USER appuser
```

**What it does**: Creates a new Linux user called `appuser` and switches to it. From this point forward, the container runs as `appuser`, NOT as `root`.

**Why this matters (security)**:
- By default, Docker containers run as `root` (administrator)
- If an attacker exploits a vulnerability in your app, they'd have root access to the container
- Running as a non-root user limits the damage — `appuser` can only access `/app`
- This is a **security best practice** required by most cloud platforms

```dockerfile
# ─── LINE 27: Create Output Directory ────────────────────────────────────────
RUN mkdir -p /app/output
```

**What it does**: Creates the `output/` directory where the extraction pipeline writes JSON files. The `-p` flag means "create parent directories if needed" and "don't error if it already exists". This runs as `appuser` (since we switched to that user above), so `appuser` owns this directory and can write to it.

```dockerfile
# ─── LINES 29-30: Health Check ────────────────────────────────────────────────
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD python -c "import sys; sys.exit(0)"
```

**What it does**: Tells Docker (and Azure) how to check if the container is still alive and healthy.

| Parameter | Meaning |
|---|---|
| `--interval=30s` | Check every 30 seconds |
| `--timeout=5s` | If the check takes longer than 5 seconds, count it as failed |
| `--retries=3` | After 3 consecutive failures, mark the container as "unhealthy" |
| `CMD python -c "import sys; sys.exit(0)"` | The check itself — run Python and exit cleanly |

**Why so simple?** Our app is a queue-poller (no HTTP endpoint to ping). The health check just verifies that the Python process can still start. If the container has crashed or is out of memory, this check will fail. Azure Container Apps uses this to decide whether to restart the container.

```dockerfile
# ─── LINE 32: Entry Point ─────────────────────────────────────────────────────
ENTRYPOINT ["python", "app.py"]
```

**What it does**: Defines the command that runs when the container starts. When Azure (or Docker locally) starts this container, it executes `python app.py` as the main process.

**ENTRYPOINT vs CMD**:
| Instruction | Behavior | When to Use |
|---|---|---|
| `ENTRYPOINT` | Always runs, can't be easily overridden | When the container IS the application |
| `CMD` | Default command, easily overridden at runtime | When you want flexible defaults |

We use `ENTRYPOINT` because this container has exactly one purpose: run `app.py`.

---

## 4. How the Application Starts — Entry Point & Call Hierarchy

When the container starts, here is the exact sequence of function calls:

### Startup Sequence (Queue Mode — Production)

```
Docker starts container
  │
  ▼
ENTRYPOINT: python app.py
  │
  ▼
app.py: main()                          ← Python entry point (__name__ == "__main__")
  │
  ├─ argparse checks for --local flag
  │  (no flag in production → queue mode)
  │
  ├─ Windows check: sets event loop policy if win32
  │  (not needed in Linux container, but harmless)
  │
  ▼
app.py: asyncio.run(run_queue_mode())   ← Starts the async event loop
  │
  ├─ Creates QueueListener instance
  │    └─ QueueListener.__init__()
  │         ├─ If AZURE_STORAGE_CONNECTION_STRING set → connection string auth
  │         └─ If not set → DefaultAzureCredential (Managed Identity)
  │
  ├─ Registers SIGTERM/SIGINT handlers for graceful shutdown
  │
  ▼
queue_trigger.py: listener.poll_forever(process_batch)
  │                                      ← Infinite loop starts here
  │
  ├─── listener.collect_batch()          ← Opens 5-minute batch window
  │     │
  │     ├─ Polls queue every 10 seconds
  │     ├─ Parses Event Grid messages (base64 → JSON → blob path)
  │     ├─ Routes poison messages (>5 dequeue attempts) to poison queue
  │     └─ Returns list[QueueMessage] after window closes
  │
  │   (if batch is empty → loops back to collect_batch)
  │   (if batch has messages ↓)
  │
  ▼
app.py: process_batch(messages)          ← Core processing function
  │
  │  ┌─── STEP 1: Download PDFs ────────────────────────────────────┐
  │  │                                                               │
  │  │  For each message:                                           │
  │  │    blob_io.py: BlobIO.download_pdf(blob_path, temp_dir)     │
  │  │      └─ Downloads from Azure Blob Storage → local temp file  │
  │  │                                                               │
  │  └───────────────────────────────────────────────────────────────┘
  │
  │  ┌─── STEP 2: Extract (AI Pipeline) ────────────────────────────┐
  │  │                                                               │
  │  │  phase4_extract.py: extract_batch(local_paths)               │
  │  │    │                                                          │
  │  │    ├─ For each PDF (up to 20 in parallel):                   │
  │  │    │   extract_pdf(pdf_path)                                  │
  │  │    │     │                                                    │
  │  │    │     ├─ Step 1: pdf_section_finder.get_section_boundaries │
  │  │    │     │          (finds 8 MRC sections using font analysis)│
  │  │    │     │                                                    │
  │  │    │     ├─ Step 2: Extract raw text per section (PyMuPDF)   │
  │  │    │     │                                                    │
  │  │    │     ├─ Step 3: AI extraction (8 parallel API calls)     │
  │  │    │     │          (one call per section, uses prompts/)     │
  │  │    │     │                                                    │
  │  │    │     ├─ Step 4: Validate against raw text                │
  │  │    │     │                                                    │
  │  │    │     ├─ Step 5: Assemble final JSON                      │
  │  │    │     │                                                    │
  │  │    │     └─ Step 6: Post-JSON analysis (AI correction pass)  │
  │  │    │                                                          │
  │  │    └─ Returns {filename: Path (success) | str (error)}       │
  │  │                                                               │
  │  └───────────────────────────────────────────────────────────────┘
  │
  │  ┌─── STEP 3: Upload Results ───────────────────────────────────┐
  │  │                                                               │
  │  │  For each result:                                            │
  │  │    If success (Path):                                        │
  │  │      blob_io.py: BlobIO.upload_json(json_path)              │
  │  │      blob_io.py: BlobIO.move_to_success(source_blob_path)   │
  │  │      queue_trigger.py: listener.delete_message(msg)         │
  │  │                                                               │
  │  │    If failure (str error):                                   │
  │  │      blob_io.py: BlobIO.move_to_failure(source_blob_path)   │
  │  │      queue_trigger.py: listener.delete_message(msg)         │
  │  │                                                               │
  │  └───────────────────────────────────────────────────────────────┘
  │
  │  ┌─── STEP 4: Cleanup ─────────────────────────────────────────┐
  │  │                                                               │
  │  │  BlobIO.cleanup_temp_files(temp_files)                       │
  │  │  os.rmdir(temp_dir)                                          │
  │  │                                                               │
  │  └───────────────────────────────────────────────────────────────┘
  │
  └─── Loops back to collect_batch() ──────────────────────────────────
```

### Local Test Mode (Development)

```
python app.py --local test_docs/
  │
  ▼
app.py: main()
  │
  ├─ argparse detects --local flag
  │
  ▼
app.py: asyncio.run(run_local_mode("test_docs/"))
  │
  ├─ Finds all *.pdf files in the directory
  │
  ├─ phase4_extract.py: extract_batch(pdf_files)
  │   └─ (same 6-step pipeline as above)
  │
  └─ Prints results table (no blob/queue operations)
```

### Module Dependency Map

```
                    ┌─────────────┐
                    │   Docker     │
                    │ ENTRYPOINT   │
                    └──────┬──────┘
                           │
                           ▼
                    ┌─────────────┐
                    │   app.py    │ ← Orchestrator (entry point)
                    └──┬───┬───┬─┘
                       │   │   │
          ┌────────────┘   │   └────────────┐
          ▼                ▼                 ▼
   ┌──────────────┐ ┌───────────────┐ ┌──────────────────┐
   │queue_trigger │ │   blob_io     │ │ phase4_extract   │
   │    .py       │ │     .py       │ │      .py         │
   └──────────────┘ └───────────────┘ └────┬────────┬────┘
                                           │        │
                                           ▼        ▼
                                    ┌──────────┐ ┌──────────────────┐
                                    │pdf_sec-  │ │output_from_risk- │
                                    │tion_     │ │details_exami-    │
                                    │finder.py │ │nation_function.py│
                                    └──────────┘ └──────────────────┘
```

Each arrow means "imports and calls functions from". `app.py` never calls `pdf_section_finder.py` directly — it only calls `extract_batch()` in `phase4_extract.py`, which internally handles the rest.

---

## 5. The .dockerignore File

The `.dockerignore` file tells Docker which files to **exclude** when building the image. It works like `.gitignore`.

```
.venv/                    # Python virtual environment (~500MB) — packages are installed fresh via pip
.env                      # Secrets! NEVER bake API keys into an image
.git/                     # Git history — not needed at runtime (~50MB+)
__pycache__/              # Python bytecode cache — regenerated automatically
*.pyc                     # Compiled Python files
test_docs/                # 18 test PDFs (~50MB) — not needed in production
output/                   # Local extraction output
output_GPT4.1_model/      # Model-specific output directories
output_GPT5.4_model/
Brainstorm/               # Planning documents
docs/                     # Documentation (like this file!)
*.md                      # Markdown files (README, CLAUDE.md, etc.)
!requirements.txt         # EXCEPTION: requirements.txt IS needed (even though it's .txt-like)
.dockerignore             # This file itself
Dockerfile                # The Dockerfile itself (already being read by Docker)
```

**Why it matters**:
- Without `.dockerignore`, `docker build` sends ALL files to the Docker daemon as "build context"
- Test PDFs alone are ~50MB — why upload them to Azure when they're never used in production?
- `.env` files contain API keys — if baked into an image, anyone who gets the image gets your secrets

---

## 6. What is Azure Container Apps?

### The Spectrum of Azure Compute

Azure offers many ways to run code. Here's where Container Apps fits:

```
Less Control / Less Effort                    More Control / More Effort
◄──────────────────────────────────────────────────────────────────────►

Azure Functions    Container Apps    App Service    AKS (Kubernetes)    VMs
(serverless,       (our choice)     (web apps)     (full orchestration) (raw servers)
per-execution)

  "Run this         "Run this        "Run this      "I'll manage        "Give me
   function          container        web app"       everything          a server"
   when X happens"   continuously"                   myself"
```

### Why We Chose Container Apps (Not Functions)

| Factor | Azure Functions | Container Apps (Our Choice) |
|---|---|---|
| Execution model | One function per trigger event | Long-running container process |
| Concurrency | 100 PDFs = 100 separate instances | 100 PDFs = 1 container, internal concurrency |
| AI API pressure | 100 instances x 8 calls = 800 simultaneous AI calls | Semaphore-controlled: max 20 concurrent calls |
| Cost | Per-execution billing | Per-second billing (more predictable) |
| Startup time | Cold start per invocation | Already running, immediate processing |

Our pipeline processes ~100 PDFs in batches. Each PDF makes 8+ AI API calls. If we used Functions, 100 concurrent instances would each make 8 calls = 800 simultaneous calls to Azure AI Foundry, hitting rate limits. Container Apps lets us control concurrency with a single semaphore.

### How Container Apps Works

```
┌─────────────────────────────────────────────────────────────┐
│                 Azure Container Apps                        │
│                                                             │
│  ┌───────────────────────────────────────────────────────┐  │
│  │          Container App Environment                    │  │
│  │          (cae-proai-pdfextract-dev)                   │  │
│  │                                                       │  │
│  │  ┌─────────────────────────────────────────────────┐  │  │
│  │  │        Container App                            │  │  │
│  │  │        (ca-proai-pdfextract-dev)                │  │  │
│  │  │                                                 │  │  │
│  │  │  ┌───────────────────────────────────────────┐  │  │  │
│  │  │  │           Container (Replica)             │  │  │  │
│  │  │  │                                           │  │  │  │
│  │  │  │  python app.py                            │  │  │  │
│  │  │  │    ├── polls queue                        │  │  │  │
│  │  │  │    ├── downloads PDFs from blob           │  │  │  │
│  │  │  │    ├── runs AI extraction                 │  │  │  │
│  │  │  │    └── uploads JSON results               │  │  │  │
│  │  │  │                                           │  │  │  │
│  │  │  │  Resources: 2 vCPU, 4 GiB RAM            │  │  │  │
│  │  │  └───────────────────────────────────────────┘  │  │  │
│  │  │                                                 │  │  │
│  │  │  Replicas: min 1, max 1                         │  │  │
│  │  │  Ingress: disabled (no HTTP — queue-only)       │  │  │
│  │  └─────────────────────────────────────────────────┘  │  │
│  │                                                       │  │
│  │  Shared: Log Analytics, networking, DNS               │  │
│  └───────────────────────────────────────────────────────┘  │
│                                                             │
└─────────────────────────────────────────────────────────────┘
```

**Environment**: A shared boundary that groups Container Apps. Provides shared networking and logging. Like a "neighbourhood" for your containers.

**Container App**: Your actual application definition — which image to run, environment variables, scaling rules.

**Replica**: A running instance of your container. We use exactly 1 replica because our app handles concurrency internally. Multiple replicas would cause duplicate queue message processing.

---

## 7. How Docker Integrates with Azure

### The Full Journey: Code → Cloud

```
YOUR MACHINE                        AZURE CLOUD
─────────────                       ───────────

 Phase 4/                           ┌──────────────────────┐
 ├── Dockerfile                     │  Azure Container     │
 ├── app.py          ──upload──►    │  Registry (ACR)      │
 ├── blob_io.py        files        │  crproaipdfextract   │
 ├── queue_trigger.py               │                      │
 ├── phase4_extract.py  ──build──►  │  Image: proai-pdf-   │
 ├── pdf_section_finder.py          │  extract-json:v1     │
 ├── output_from_risk...py          └──────────┬───────────┘
 ├── prompts/                                  │
 └── requirements.txt                     (pull image)
                                               │
                                               ▼
                                    ┌──────────────────────┐
                                    │  Container App       │
                                    │  ca-proai-pdfextract │
                                    │                      │
                                    │  Runs: python app.py │
                                    │  + env vars from     │
                                    │    Azure Portal      │
                                    │  + MI credentials    │
                                    └──────────────────────┘
```

### Step-by-Step: What Happens

**1. Upload code to Azure Cloud Shell**

Since Docker is not installed locally, we use Azure's **ACR Build** service (builds the image in the cloud).

**2. ACR Build creates the image**

```bash
az acr build --registry crproaipdfextract --image proai-pdf-extract-json:v1 .
```

This command:
- Uploads the build context (all files except `.dockerignore` exclusions) to Azure
- Azure reads the `Dockerfile` and executes each instruction
- The resulting image is stored in Azure Container Registry (ACR)

**3. Container App pulls the image**

When you create (or update) the Container App, you tell it: "Use image `crproaipdfextract.azurecr.io/proai-pdf-extract-json:v1`". Azure pulls this image and starts a container from it.

**4. Container starts with environment variables**

The container doesn't have a `.env` file. Instead, environment variables are set in the Azure Portal (Container App → Settings → Environment Variables). These include:

| Variable | Source |
|---|---|
| `AZURE_STORAGE_ACCOUNT_NAME` | Set in Portal |
| `AZURE_CLIENT_ID` | Managed Identity client ID |
| `AZURE_AI_ENDPOINT` | AI Foundry endpoint URL |
| `AZURE_AI_API_KEY` | Key Vault secret reference |

**5. Authentication via Managed Identity**

In production, the container does NOT use connection strings or API keys stored in env vars. Instead:
- Azure assigns a **Managed Identity** to the Container App
- The `DefaultAzureCredential` in our code automatically detects this identity
- Azure grants permissions (blob read/write, queue read/delete) to the identity via RBAC roles
- No secrets are stored anywhere in the container

```
Local Dev:                              Production (Azure):
┌──────────────────┐                    ┌──────────────────┐
│ .env file        │                    │ Managed Identity │
│ CONNECTION_STRING │                    │ (automatic)      │
│ API_KEY          │                    │                  │
└──────────────────┘                    │ "I am ca-proai-  │
                                        │  pdfextract-dev" │
                                        │                  │
   Code checks:                         │ Azure says:      │
   if CONNECTION_STRING:                │ "OK, you can     │
     use it (local dev)                 │  access blob,    │
   else:                                │  queue, keyvault"│
     use DefaultAzureCredential (prod)  └──────────────────┘
```

### ACR vs Docker Hub

| Feature | Docker Hub | Azure Container Registry (ACR) |
|---|---|---|
| Location | Public internet | Inside your Azure subscription |
| Privacy | Public by default | Private by default |
| Speed | Depends on internet | Fast (same Azure region) |
| Cost | Free tier available | ~$5/month (Basic SKU) |
| Integration | Manual | Native Azure integration |

We use ACR because our image contains proprietary code and must stay private within our Azure tenant.

---

## 8. Docker Best Practices

### Best Practices Applied in Our Dockerfile

| Practice | How We Apply It | Why |
|---|---|---|
| **Use slim base images** | `python:3.11-slim` not `python:3.11` | 120MB vs 900MB — faster builds, smaller attack surface |
| **Layer caching** | `COPY requirements.txt` before code | Pip install is cached unless dependencies change |
| **Non-root user** | `USER appuser` | Security — limits damage from container escape |
| **Explicit file copies** | Individual `COPY` per file, not `COPY . .` | Control exactly what enters the image |
| **Clean up package caches** | `rm -rf /var/lib/apt/lists/*` | Saves 30MB per image |
| **No pip cache** | `pip install --no-cache-dir` | Saves 50-100MB per image |
| **Health check** | `HEALTHCHECK` instruction | Azure knows when to restart unhealthy containers |
| **`.dockerignore`** | Excludes tests, docs, secrets | Smaller build context, no secrets in image |
| **Pin versions** | `python:3.11`, not `python:latest` | Reproducible builds — same result every time |
| **ENTRYPOINT not CMD** | `ENTRYPOINT ["python", "app.py"]` | Container has one clear purpose |

### Common Anti-Patterns to Avoid

| Anti-Pattern | Problem | Correct Approach |
|---|---|---|
| `COPY .env .` | Secrets baked into image forever | Use env vars or Key Vault at runtime |
| `FROM python:latest` | Image changes unpredictably | Pin to `python:3.11-slim` |
| Running as root | Security vulnerability | `USER appuser` |
| `pip install` without `--no-cache-dir` | Bloated image | Always use `--no-cache-dir` |
| `COPY . .` | Everything goes in, including tests | Copy specific files only |
| One `RUN` per command | Too many layers, bigger image | Chain with `&&` |
| Installing dev tools in prod | Attack surface + image bloat | Only install runtime dependencies |

### Image Size Optimisation

Our image size breakdown (approximate):

```
python:3.11-slim base    ~120 MB
System libraries          ~15 MB
Python packages          ~250 MB   (PyMuPDF is large)
Application code           ~1 MB
Prompts                    ~1 MB
─────────────────────────────────
Total                    ~387 MB
```

For comparison, without `slim` and without cleanup: ~1.2 GB. Our optimisations save ~800MB.

---

## 9. Common Docker Commands

### Building Images

```bash
# Build an image from a Dockerfile in the current directory
docker build -t proai-pdf-extract-json .
#           -t = tag (name) the image
#           .  = build context (current directory)

# Build with a specific tag/version
docker build -t proai-pdf-extract-json:v2 .

# Build in Azure (no local Docker needed — this is what we use)
az acr build --registry crproaipdfextract --image proai-pdf-extract-json:v1 .
```

### Running Containers

```bash
# Run the container with environment variables from .env file
docker run --env-file .env proai-pdf-extract-json

# Run in the background (detached mode)
docker run -d --env-file .env proai-pdf-extract-json

# Run with a specific environment variable
docker run -e LOG_LEVEL=DEBUG proai-pdf-extract-json

# Run with local test mode (override entrypoint args)
docker run --env-file .env -v ./test_docs:/app/test_docs proai-pdf-extract-json --local test_docs/
#                          -v = mount local folder into container
```

### Inspecting & Debugging

```bash
# List running containers
docker ps

# List all containers (including stopped)
docker ps -a

# View container logs
docker logs <container_id>

# Follow logs in real-time
docker logs -f <container_id>

# Open a shell inside a running container
docker exec -it <container_id> /bin/bash

# Inspect image layers and size
docker image inspect proai-pdf-extract-json

# List all images
docker images
```

### Cleanup

```bash
# Stop a running container
docker stop <container_id>

# Remove a stopped container
docker rm <container_id>

# Remove an image
docker rmi proai-pdf-extract-json

# Remove all stopped containers + unused images (careful!)
docker system prune
```

---

## 10. Glossary

| Term | Definition |
|---|---|
| **Image** | A read-only template containing your app, dependencies, and OS. Built from a Dockerfile. |
| **Container** | A running instance of an image. Has its own filesystem, network, and process space. |
| **Dockerfile** | A text file with instructions to build an image (FROM, COPY, RUN, etc.). |
| **Layer** | Each Dockerfile instruction creates a layer. Layers are cached for fast rebuilds. |
| **Registry** | A storage service for Docker images (Docker Hub, Azure Container Registry). |
| **Tag** | A version label for an image (e.g., `v1`, `v2`, `latest`). |
| **Build context** | The files sent to Docker during `docker build`. Controlled by `.dockerignore`. |
| **ENTRYPOINT** | The command that runs when a container starts. Our app's ENTRYPOINT is `python app.py`. |
| **Volume** | A way to share files between your machine and a container at runtime. |
| **HEALTHCHECK** | A command Docker runs periodically to check if the container is healthy. |
| **ACR** | Azure Container Registry — private Docker registry inside your Azure subscription. |
| **ACR Build** | Azure service that builds Docker images in the cloud (no local Docker needed). |
| **Container App** | Azure service for running containers with built-in scaling, networking, and monitoring. |
| **Container App Environment** | A shared boundary grouping Container Apps (shared networking and logging). |
| **Replica** | A running instance of a Container App. We use 1 replica. |
| **Managed Identity** | Azure's passwordless auth — Azure assigns an identity to your container, no secrets needed. |
| **DefaultAzureCredential** | Python class that auto-detects the best auth method (MI in Azure, connection string locally). |
| **Event Grid** | Azure service that fires events when something happens (e.g., new blob created). |
| **Storage Queue** | Azure queue service — Event Grid pushes messages here, our container polls them. |
| **Poison Queue** | A secondary queue for messages that fail processing too many times (>5 attempts). |
| **Visibility Timeout** | How long a queue message stays hidden after being read (prevents duplicate processing). |
| **SIGTERM** | A signal sent by Azure when stopping/restarting a container. Our app handles it for graceful shutdown. |

---

## Quick Reference Card

```
BUILD:    az acr build --registry crproaipdfextract --image proai-pdf-extract-json:v1 .
RUN:      docker run --env-file .env proai-pdf-extract-json
TEST:     docker run --env-file .env -v ./test_docs:/app/test_docs proai-pdf-extract-json --local test_docs/
LOGS:     docker logs -f <container_id>
DEBUG:    docker exec -it <container_id> /bin/bash
UPDATE:   az containerapp update --name ca-proai-pdfextract-dev --resource-group rg-proai-pdfextract-dev --image crproaipdfextract.azurecr.io/proai-pdf-extract-json:v2
```

"""
Phase 4 Container App — Entry Point.

Continuously polls Azure Storage Queue for PDF extraction messages,
downloads PDFs from blob, runs the extraction pipeline, uploads JSON
results, and moves PDFs to success/failure folders.

Usage:
    python app.py                    # Normal mode — poll queue continuously
    python app.py --local <pdf_dir>  # Local test mode — process local PDFs, skip queue/blob
"""

import argparse
import asyncio
import logging
import os
import signal
import sys
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

# ── Logging Setup ────────────────────────────────────────────────────────────

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("phase4.app")

# Suppress noisy Azure SDK HTTP logs
logging.getLogger("azure.core.pipeline.policies.http_logging_policy").setLevel(logging.WARNING)
logging.getLogger("azure.monitor.opentelemetry").setLevel(logging.WARNING)
logging.getLogger("azure.identity").setLevel(logging.WARNING)

# ── Application Insights (optional) ─────────────────────────────────────────

APPINSIGHTS_CONN_STR = os.getenv("APPLICATIONINSIGHTS_CONNECTION_STRING", "")
if APPINSIGHTS_CONN_STR:
    try:
        from azure.monitor.opentelemetry import configure_azure_monitor
        configure_azure_monitor(connection_string=APPINSIGHTS_CONN_STR)
        logger.info("Application Insights telemetry enabled")
    except ImportError:
        logger.warning(
            "azure-monitor-opentelemetry not installed — "
            "App Insights disabled. Install with: pip install azure-monitor-opentelemetry"
        )
    except Exception as e:
        logger.warning("Failed to configure App Insights: %s", e)

# ── Imports (after logging configured) ───────────────────────────────────────

from blob_io import BlobIO
from queue_trigger import QueueListener, QueueMessage
from phase4_extract import extract_pdf


# ── Configuration ────────────────────────────────────────────────────────────

MAX_CONCURRENT_PDFS = int(os.getenv("MAX_CONCURRENT_PDFS", "20"))
RENDER_MAX_WORKERS = int(os.getenv("RENDER_MAX_WORKERS", str(min(4, os.cpu_count() or 2))))
HEALTH_FILE = Path("/tmp/phase4_health")
HEALTH_STALE_SECONDS = int(os.getenv("HEALTH_STALE_SECONDS", "900"))  # 15 min


def _touch_health():
    """Write current timestamp to health file for liveness probe."""
    try:
        HEALTH_FILE.write_text(str(time.time()))
    except Exception:
        pass


# ── Circuit Breaker ─────────────────────────────────────────────────────────

class CircuitBreaker:
    """Trips after consecutive AI Foundry failures to avoid wasting API calls."""

    def __init__(self, failure_threshold: int = 3, reset_timeout: float = 300.0):
        self._failure_count = 0
        self._failure_threshold = failure_threshold
        self._reset_timeout = reset_timeout
        self._last_failure_time: float = 0.0
        self._open = False

    def record_success(self):
        self._failure_count = 0
        self._open = False

    def record_failure(self):
        self._failure_count += 1
        self._last_failure_time = time.time()
        if self._failure_count >= self._failure_threshold:
            self._open = True
            logger.warning(
                "Circuit breaker TRIPPED after %d consecutive failures", self._failure_count,
            )

    @property
    def is_open(self) -> bool:
        if self._open and (time.time() - self._last_failure_time) > self._reset_timeout:
            logger.info("Circuit breaker RESET — allowing retry")
            self._open = False
            self._failure_count = 0
        return self._open


_ai_breaker = CircuitBreaker(failure_threshold=3, reset_timeout=300)


# ── Cumulative Stats ───────────────────────────────────────────────────────

class _CumulativeStats:
    """Tracks total PDFs processed across all batches for lifetime logging."""

    def __init__(self):
        self.total_processed = 0
        self.total_success = 0
        self.total_failed = 0
        self.start_time = time.perf_counter()

    def record_batch(self, success: int, failed: int):
        self.total_success += success
        self.total_failed += failed
        self.total_processed += success + failed

    def log_summary(self):
        elapsed = time.perf_counter() - self.start_time
        logger.info(
            "CUMULATIVE: %d PDFs processed (%d success, %d failed) in %.1fs total uptime",
            self.total_processed, self.total_success, self.total_failed, elapsed,
        )


_stats = _CumulativeStats()


# ── Batch Processor ─────────────────────────────────────────────────────────

async def process_batch(messages: list[QueueMessage]) -> None:
    """
    Download PDFs → extract each → upload JSON immediately on completion → move PDFs → delete messages.
    Results are uploaded as each PDF finishes, not after the entire batch.
    """
    _touch_health()
    blob_io = BlobIO()
    queue_listener = QueueListener()
    temp_dir = tempfile.mkdtemp(prefix="phase4_batch_")

    batch_start = time.perf_counter()
    success_count = 0
    failure_count = 0
    semaphore = asyncio.Semaphore(MAX_CONCURRENT_PDFS)
    executor = ProcessPoolExecutor(max_workers=RENDER_MAX_WORKERS)

    logger.info("=" * 60)
    logger.info("PROCESSING BATCH: %d PDFs", len(messages))
    logger.info("=" * 60)

    # ── Filter out post-processing paths (defense-in-depth) ────────────
    _SKIP_PREFIXES = ("json-processed-pdf/", "json-unprocessed-pdf/")
    original_count = len(messages)
    messages = [m for m in messages if not any(m.blob_path.startswith(p) for p in _SKIP_PREFIXES)]
    if len(messages) < original_count:
        logger.warning("Filtered %d post-processing messages from batch", original_count - len(messages))

    # ── Step 1: Download all PDFs from blob (parallel) ────────────────────
    download_start = time.perf_counter()
    download_tasks: list[tuple[Path, QueueMessage, str]] = []  # (local_path, msg, blob_path)
    loop = asyncio.get_running_loop()

    async def _download_one(msg: QueueMessage) -> tuple[Path, QueueMessage, str] | None:
        try:
            queue_listener.extend_visibility(msg)
            local_path = await loop.run_in_executor(
                None, blob_io.download_pdf, msg.blob_path, temp_dir,
            )
            logger.info("Downloaded: %s", local_path.name)
            return (local_path, msg, msg.blob_path)
        except Exception as e:
            logger.error("Failed to download %s: %s", msg.blob_path, e)
            try:
                blob_io.move_to_failure(msg.blob_path)
            except Exception as move_err:
                logger.error("Failed to move %s to failure: %s", msg.blob_path, move_err)
            queue_listener.delete_message(msg)
            return None

    results = await asyncio.gather(*[_download_one(m) for m in messages])
    download_tasks = [r for r in results if r is not None]

    download_elapsed = time.perf_counter() - download_start
    logger.info("STAGE download: %d PDFs in %.1fs", len(download_tasks), download_elapsed)

    if not download_tasks:
        logger.warning("No PDFs downloaded — batch empty")
        return

    logger.info("Running extraction on %d PDFs (uploading results as each completes)...", len(download_tasks))

    extract_start = time.perf_counter()
    # ── Step 2: Extract + upload each PDF independently ──────────────────
    async def _process_one(local_path: Path, msg: QueueMessage, source_blob_path: str) -> None:
        nonlocal success_count, failure_count
        async with semaphore:
            filename = local_path.name

            # Circuit breaker — skip if AI Foundry is down, release message immediately
            if _ai_breaker.is_open:
                logger.warning("Circuit breaker OPEN — skipping %s (releasing back to queue)", filename)
                queue_listener.release_message(msg)
                return

            try:
                # Extract
                output_path = await extract_pdf(local_path, executor=executor)

                # Upload JSON immediately
                json_blob_name = output_path.name
                blob_io.upload_json(output_path, blob_name=json_blob_name)
                blob_io.move_to_success(source_blob_path)
                queue_listener.delete_message(msg)
                _ai_breaker.record_success()
                success_count += 1
                logger.info("SUCCESS: %s -> %s (uploaded immediately)", filename, json_blob_name)

            except Exception as exc:
                logger.error("FAILED: %s — %s", filename, exc)
                _ai_breaker.record_failure()
                try:
                    blob_io.move_to_failure(source_blob_path)
                except Exception as move_err:
                    logger.error("Failed to move %s to failure: %s", filename, move_err)
                blob_io.write_deadletter(source_blob_path, str(exc))
                queue_listener.delete_message(msg)
                failure_count += 1
            finally:
                # Cleanup temp file immediately
                try:
                    local_path.unlink(missing_ok=True)
                except Exception:
                    pass

    try:
        await asyncio.gather(*[
            _process_one(lp, msg, bp) for lp, msg, bp in download_tasks
        ])
    finally:
        executor.shutdown(wait=False)

    # ── Cleanup temp dir ─────────────────────────────────────────────────
    try:
        os.rmdir(temp_dir)
    except OSError:
        pass

    extract_elapsed = time.perf_counter() - extract_start
    elapsed = time.perf_counter() - batch_start
    _stats.record_batch(success_count, failure_count)
    logger.info("=" * 60)
    logger.info(
        "STAGE extraction: %d PDFs in %.1fs (%.1fs avg)",
        len(download_tasks), extract_elapsed,
        extract_elapsed / max(len(download_tasks), 1),
    )
    logger.info(
        "BATCH COMPLETE: %d success, %d failed, %.1fs elapsed (download %.1fs + extraction %.1fs)",
        success_count, failure_count, elapsed, download_elapsed, extract_elapsed,
    )
    _stats.log_summary()
    logger.info("=" * 60)


# ── Queue Mode (Production) ─────────────────────────────────────────────────

async def run_queue_mode() -> None:
    """Run the container app in queue-polling mode."""
    listener = QueueListener()

    # Graceful shutdown on SIGTERM (Container App scaling / restart)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, listener.stop)
        except NotImplementedError:
            # Windows doesn't support add_signal_handler
            pass

    _touch_health()  # Signal alive before first poll
    logger.info("PDF Extract JSON started — polling queue")
    await listener.poll_forever(process_callback=process_batch, on_tick=_touch_health)
    logger.info("PDF Extract JSON shutting down")


# ── Local Test Mode ──────────────────────────────────────────────────────────

async def run_local_mode(pdf_dir: str) -> None:
    """
    Local test mode: process PDFs from a local directory.
    Skips queue/blob — calls extract_batch directly.
    Useful for testing the pipeline from VS Code before deploying.
    """
    pdf_path = Path(pdf_dir)
    if pdf_path.is_file():
        pdf_files = [pdf_path]
    elif pdf_path.is_dir():
        pdf_files = sorted(pdf_path.glob("*.pdf"))
    else:
        logger.error("Path does not exist: %s", pdf_dir)
        sys.exit(1)

    if not pdf_files:
        logger.error("No PDF files found in %s", pdf_dir)
        sys.exit(1)

    logger.info("Local mode: processing %d PDFs from %s", len(pdf_files), pdf_dir)

    results: dict[str, Path | str] = {}
    semaphore = asyncio.Semaphore(MAX_CONCURRENT_PDFS)
    executor = ProcessPoolExecutor(max_workers=RENDER_MAX_WORKERS)
    local_start = time.perf_counter()

    async def _process_one(pdf_path: Path) -> None:
        async with semaphore:
            try:
                output_path = await extract_pdf(pdf_path, executor=executor)
                results[pdf_path.name] = output_path
                logger.info("  %s — OK -> %s", pdf_path.name, output_path.name)
            except Exception as exc:
                results[pdf_path.name] = f"ERROR: {exc}"
                logger.error("  %s — FAIL: %s", pdf_path.name, exc)

    try:
        await asyncio.gather(*[_process_one(p) for p in pdf_files])
    finally:
        executor.shutdown(wait=False)

    elapsed = time.perf_counter() - local_start
    total = len(results)
    success = sum(1 for v in results.values() if isinstance(v, Path))
    failed = total - success
    logger.info("=" * 60)
    logger.info(
        "LOCAL COMPLETE: %d/%d PDFs processed (%d success, %d failed) in %.1fs",
        total, len(pdf_files), success, failed, elapsed,
    )
    logger.info("=" * 60)


# ── Entry Point ──────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description="Phase 4 PDF Extract Container App")
    parser.add_argument(
        "--local", type=str, default=None,
        help="Local test mode: path to PDF file or directory (skips queue/blob)",
    )
    args = parser.parse_args()

    if args.local:
        asyncio.run(run_local_mode(args.local))
    else:
        # Windows compatibility: use WindowsSelectorEventLoopPolicy if needed
        if sys.platform == "win32":
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        asyncio.run(run_queue_mode())


if __name__ == "__main__":
    main()

"""
Blob Storage I/O module for Phase 4 Container App.

Handles PDF download, JSON upload, and PDF move operations
against Azure Blob Storage. Supports both connection string (local dev)
and DefaultAzureCredential (prod via Managed Identity).
"""

import json
import logging
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from azure.storage.blob import BlobServiceClient, BlobClient, ExponentialRetry
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)

# ── Configuration ────────────────────────────────────────────────────────────

STORAGE_CONNECTION_STRING = os.getenv("AZURE_STORAGE_CONNECTION_STRING", "")
STORAGE_ACCOUNT_NAME = os.getenv("AZURE_STORAGE_ACCOUNT_NAME", "stproaipdfextractdev")
AZURE_CLIENT_ID = os.getenv("AZURE_CLIENT_ID", "")

# Blob containers / paths
INPUT_CONTAINER = "pdf-reviewed"
OUTPUT_CONTAINER = "pdf-json-output"
DEADLETTER_CONTAINER = "deadletter-events"
SUCCESS_PREFIX = "json-processed-pdf"
FAILURE_PREFIX = "json-unprocessed-pdf"


class BlobIO:
    """Azure Blob Storage operations for Phase 4 pipeline."""

    def __init__(self) -> None:
        retry_policy = ExponentialRetry(
            initial_backoff=2, increment_base=3, retry_total=5,
        )
        if STORAGE_CONNECTION_STRING:
            logger.info("BlobIO: using connection string auth (local dev)")
            self._client = BlobServiceClient.from_connection_string(
                STORAGE_CONNECTION_STRING, retry_policy=retry_policy,
            )
        else:
            from azure.identity import DefaultAzureCredential
            logger.info("BlobIO: using DefaultAzureCredential (prod)")
            credential = DefaultAzureCredential(
                managed_identity_client_id=AZURE_CLIENT_ID or None,
            )
            account_url = f"https://{STORAGE_ACCOUNT_NAME}.blob.core.windows.net"
            self._client = BlobServiceClient(
                account_url, credential=credential, retry_policy=retry_policy,
            )

    # ── Download PDF ─────────────────────────────────────────────────────

    def download_pdf(self, blob_path: str, temp_dir: str | None = None) -> Path:
        """
        Download a PDF blob to a local temp file.

        Args:
            blob_path: Full blob path within INPUT_CONTAINER
                       e.g. "split-output/key-detail-files/HISCOX-sample.pdf"
            temp_dir: Optional temp directory path. Created if None.

        Returns:
            Path to the downloaded local PDF file.
        """
        blob_name = blob_path.lstrip("/")
        filename = Path(blob_name).name

        if temp_dir is None:
            temp_dir = tempfile.mkdtemp(prefix="phase4_")
        local_path = Path(temp_dir) / filename

        blob_client = self._client.get_blob_client(
            container=INPUT_CONTAINER, blob=blob_name,
        )
        logger.info("Downloading blob: %s/%s -> %s", INPUT_CONTAINER, blob_name, local_path)
        with open(local_path, "wb") as f:
            stream = blob_client.download_blob()
            stream.readinto(f)

        logger.info("Downloaded %s (%.1f KB)", filename, local_path.stat().st_size / 1024)
        return local_path

    # ── Upload JSON ──────────────────────────────────────────────────────

    def upload_json(self, local_json_path: Path, blob_name: str | None = None) -> str:
        """
        Upload extracted JSON to pdf-json-output container.

        Args:
            local_json_path: Local path to the JSON file.
            blob_name: Optional custom blob name. Defaults to filename.

        Returns:
            Full blob URL of the uploaded JSON.
        """
        if blob_name is None:
            blob_name = local_json_path.name

        blob_client = self._client.get_blob_client(
            container=OUTPUT_CONTAINER, blob=blob_name,
        )
        logger.info("Uploading JSON: %s -> %s/%s", local_json_path.name, OUTPUT_CONTAINER, blob_name)
        with open(local_json_path, "rb") as f:
            blob_client.upload_blob(f, overwrite=True)

        logger.info("Uploaded %s", blob_name)
        return blob_client.url

    # ── Move PDF (copy + delete) ─────────────────────────────────────────

    def move_blob(self, source_blob_path: str, dest_prefix: str) -> str:
        """
        Move a blob within INPUT_CONTAINER by copying then deleting source.

        Args:
            source_blob_path: Source blob path within INPUT_CONTAINER.
            dest_prefix: Destination folder prefix (e.g. "json-processed-pdf").

        Returns:
            Destination blob path.
        """
        source_blob_path = source_blob_path.lstrip("/")
        filename = Path(source_blob_path).name
        dest_blob_path = f"{dest_prefix}/{filename}"

        source_client = self._client.get_blob_client(
            container=INPUT_CONTAINER, blob=source_blob_path,
        )
        dest_client = self._client.get_blob_client(
            container=INPUT_CONTAINER, blob=dest_blob_path,
        )

        logger.info("Moving blob: %s -> %s", source_blob_path, dest_blob_path)
        stream = source_client.download_blob()
        dest_client.upload_blob(stream.readall(), overwrite=True)
        source_client.delete_blob()

        logger.info("Moved %s to %s/", filename, dest_prefix)
        return dest_blob_path

    def move_to_success(self, source_blob_path: str) -> str:
        """Move PDF to json-processed-pdf/ after successful extraction."""
        return self.move_blob(source_blob_path, SUCCESS_PREFIX)

    def move_to_failure(self, source_blob_path: str) -> str:
        """Move PDF to json-unprocessed-pdf/ after failed extraction."""
        return self.move_blob(source_blob_path, FAILURE_PREFIX)

    # ── Deadletter ───────────────────────────────────────────────────────

    def write_deadletter(self, blob_path: str, error: str) -> None:
        """Write a failure record to the deadletter-events container."""
        try:
            filename = Path(blob_path).stem
            timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            deadletter_blob = f"phase4/{filename}_{timestamp}.json"

            record = json.dumps({
                "source": "phase4-pdf-extract",
                "blob_path": blob_path,
                "error": str(error),
                "timestamp": timestamp,
            }, indent=2)

            blob_client = self._client.get_blob_client(
                container=DEADLETTER_CONTAINER, blob=deadletter_blob,
            )
            blob_client.upload_blob(record, overwrite=True)
            logger.info("Deadletter written: %s", deadletter_blob)
        except Exception as e:
            logger.error("Failed to write deadletter for %s: %s", blob_path, e)

    # ── Cleanup ──────────────────────────────────────────────────────────

    @staticmethod
    def cleanup_temp_files(paths: list[Path]) -> None:
        """Remove temporary local files after processing."""
        for p in paths:
            try:
                if p.exists():
                    p.unlink()
                    logger.debug("Cleaned up temp file: %s", p)
            except OSError as e:
                logger.warning("Failed to clean up %s: %s", p, e)

"""
Queue Listener module for Phase 4 Container App.

Polls Azure Storage Queue for PDF extraction messages pushed by Event Grid.
Collects messages into batches within a configurable time window.
Handles visibility timeout, deletion, and poison queue routing.
"""

import asyncio
import base64
import json
import logging
import os
import time
from dataclasses import dataclass, field

from azure.storage.queue import QueueClient, ExponentialRetry
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)

# ── Configuration ────────────────────────────────────────────────────────────

STORAGE_CONNECTION_STRING = os.getenv("AZURE_STORAGE_CONNECTION_STRING", "")
STORAGE_ACCOUNT_NAME = os.getenv("AZURE_STORAGE_ACCOUNT_NAME", "stproaipdfextractdev")
AZURE_CLIENT_ID = os.getenv("AZURE_CLIENT_ID", "")
QUEUE_NAME = os.getenv("AZURE_STORAGE_QUEUE_NAME", "pdf-extract-queue")
POISON_QUEUE_NAME = f"{QUEUE_NAME}-poison"
BATCH_WINDOW_SECONDS = int(os.getenv("QUEUE_BATCH_WINDOW_SECONDS", "300"))
MAX_DEQUEUE_COUNT = 5  # Move to poison queue after this many attempts
VISIBILITY_TIMEOUT_SECONDS = 300  # 5 min — must exceed max single-PDF processing time
POLL_INTERVAL_SECONDS = 10  # How often to check for new messages
MAX_MESSAGES_PER_POLL = 32  # Max messages per receive call
MAX_BATCH_SIZE = int(os.getenv("MAX_BATCH_SIZE", "100"))  # Cap total batch size

# Blob path prefixes to SKIP — these are post-processing destinations, not input
SKIP_PREFIXES = ("json-processed-pdf/", "json-unprocessed-pdf/")


@dataclass
class QueueMessage:
    """Parsed queue message with blob path and metadata."""
    blob_path: str  # e.g. "split-output/key-detail-files/HISCOX-sample.pdf"
    blob_url: str   # Full blob URL
    event_id: str   # Event Grid event ID
    message_id: str  # Azure Queue message ID (for deletion)
    pop_receipt: str  # Azure Queue pop receipt (for deletion)
    dequeue_count: int = 0
    raw_body: dict = field(default_factory=dict)


class QueueListener:
    """Polls Azure Storage Queue and collects messages into batches."""

    def __init__(self) -> None:
        retry_policy = ExponentialRetry(
            initial_backoff=2, increment_base=3, retry_total=5,
        )
        if STORAGE_CONNECTION_STRING:
            logger.info("QueueListener: using connection string auth (local dev)")
            self._queue_client = QueueClient.from_connection_string(
                STORAGE_CONNECTION_STRING, queue_name=QUEUE_NAME,
                retry_policy=retry_policy,
            )
            self._poison_client = QueueClient.from_connection_string(
                STORAGE_CONNECTION_STRING, queue_name=POISON_QUEUE_NAME,
                retry_policy=retry_policy,
            )
        else:
            from azure.identity import DefaultAzureCredential
            logger.info("QueueListener: using DefaultAzureCredential (prod)")
            credential = DefaultAzureCredential(
                managed_identity_client_id=AZURE_CLIENT_ID or None,
            )
            account_url = f"https://{STORAGE_ACCOUNT_NAME}.queue.core.windows.net"
            self._queue_client = QueueClient(
                account_url, queue_name=QUEUE_NAME, credential=credential,
                retry_policy=retry_policy,
            )
            self._poison_client = QueueClient(
                account_url, queue_name=POISON_QUEUE_NAME, credential=credential,
                retry_policy=retry_policy,
            )
        self._running = True

    def stop(self) -> None:
        """Signal the listener to stop after current iteration."""
        self._running = False
        logger.info("QueueListener: stop requested")

    # ── Message Parsing ──────────────────────────────────────────────────

    @staticmethod
    def _parse_message(raw_msg) -> QueueMessage | None:
        """
        Parse an Azure Queue message containing an Event Grid event.
        Event Grid base64-encodes the message body.
        """
        try:
            content = raw_msg.content
            # Event Grid may base64-encode the message
            try:
                decoded = base64.b64decode(content).decode("utf-8")
                body = json.loads(decoded)
            except Exception:
                # Already plain JSON
                body = json.loads(content) if isinstance(content, str) else content

            # Extract blob path from Event Grid schema
            # subject: /blobServices/default/containers/pdf-reviewed/blobs/<blob_path>
            subject = body.get("subject", "")
            blob_path = ""
            if "/blobs/" in subject:
                blob_path = subject.split("/blobs/", 1)[1]

            blob_url = body.get("data", {}).get("url", "")
            event_id = body.get("id", "unknown")

            if not blob_path and blob_url:
                # Fallback: extract path from URL
                # https://account.blob.core.windows.net/pdf-reviewed/<blob_path>
                parts = blob_url.split("/pdf-reviewed/", 1)
                if len(parts) == 2:
                    blob_path = parts[1]

            if not blob_path:
                logger.warning("Could not extract blob_path from message: %s", raw_msg.id)
                return None

            # Skip blobs in post-processing folders (defense-in-depth)
            if any(blob_path.startswith(p) for p in SKIP_PREFIXES):
                logger.info("Skipping post-processing path: %s", blob_path)
                return None

            return QueueMessage(
                blob_path=blob_path,
                blob_url=blob_url,
                event_id=event_id,
                message_id=raw_msg.id,
                pop_receipt=raw_msg.pop_receipt,
                dequeue_count=raw_msg.dequeue_count,
                raw_body=body,
            )
        except Exception as e:
            logger.error("Failed to parse queue message %s: %s", raw_msg.id, e)
            return None

    # ── Poison Queue ─────────────────────────────────────────────────────

    def _send_to_poison(self, msg: QueueMessage) -> None:
        """Move a message to the poison queue after max dequeue attempts."""
        try:
            poison_body = json.dumps({
                "original_event": msg.raw_body,
                "blob_path": msg.blob_path,
                "dequeue_count": msg.dequeue_count,
                "reason": f"Exceeded {MAX_DEQUEUE_COUNT} dequeue attempts",
            })
            self._poison_client.send_message(poison_body)
            self._queue_client.delete_message(msg.message_id, msg.pop_receipt)
            logger.warning(
                "Moved message to poison queue: %s (dequeue_count=%d)",
                msg.blob_path, msg.dequeue_count,
            )
        except Exception as e:
            logger.error("Failed to move message to poison queue: %s", e)

    # ── Delete Message ───────────────────────────────────────────────────

    def delete_message(self, msg: QueueMessage) -> None:
        """Delete a message after successful processing."""
        try:
            self._queue_client.delete_message(msg.message_id, msg.pop_receipt)
            logger.info("Deleted queue message: %s", msg.message_id)
        except Exception as e:
            logger.error("Failed to delete message %s: %s", msg.message_id, e)

    # ── Update Visibility ────────────────────────────────────────────────

    def extend_visibility(self, msg: QueueMessage, timeout: int = VISIBILITY_TIMEOUT_SECONDS) -> None:
        """Extend visibility timeout to prevent message reappearing during long processing."""
        try:
            updated = self._queue_client.update_message(
                msg.message_id, msg.pop_receipt, visibility_timeout=timeout,
            )
            msg.pop_receipt = updated.pop_receipt
        except Exception as e:
            logger.warning("Failed to extend visibility for %s: %s", msg.message_id, e)

    def release_message(self, msg: QueueMessage) -> None:
        """Make message immediately visible again (visibility timeout = 0)."""
        try:
            updated = self._queue_client.update_message(
                msg.message_id, msg.pop_receipt, visibility_timeout=0,
            )
            msg.pop_receipt = updated.pop_receipt
            logger.info("Released message back to queue: %s", msg.message_id)
        except Exception as e:
            logger.warning("Failed to release message %s: %s", msg.message_id, e)

    # ── Batch Collection ─────────────────────────────────────────────────

    async def collect_batch(self) -> list[QueueMessage]:
        """
        Poll the queue and collect messages over the batch window.
        Returns a list of parsed, deduplicated messages ready for processing.
        """
        messages: list[QueueMessage] = []
        seen_paths: set[str] = set()
        window_end = time.monotonic() + BATCH_WINDOW_SECONDS
        logger.info(
            "Batch window open: collecting messages for %ds", BATCH_WINDOW_SECONDS,
        )

        while self._running and time.monotonic() < window_end:
            if len(messages) >= MAX_BATCH_SIZE:
                logger.info("Batch size cap reached (%d), closing window early", MAX_BATCH_SIZE)
                break

            try:
                raw_messages = self._queue_client.receive_messages(
                    messages_per_page=MAX_MESSAGES_PER_POLL,
                    max_messages=MAX_MESSAGES_PER_POLL,
                    visibility_timeout=VISIBILITY_TIMEOUT_SECONDS,
                )
                batch_count = 0
                for raw_msg in raw_messages:
                    batch_count += 1
                    parsed = self._parse_message(raw_msg)
                    if parsed is None:
                        # Unparseable — delete to avoid infinite loop
                        try:
                            self._queue_client.delete_message(raw_msg.id, raw_msg.pop_receipt)
                        except Exception:
                            pass
                        continue

                    # Check poison threshold
                    if parsed.dequeue_count > MAX_DEQUEUE_COUNT:
                        self._send_to_poison(parsed)
                        continue

                    # Deduplicate by blob path (Event Grid at-least-once delivery)
                    if parsed.blob_path in seen_paths:
                        logger.info("Duplicate blob path, skipping: %s", parsed.blob_path)
                        try:
                            self._queue_client.delete_message(raw_msg.id, raw_msg.pop_receipt)
                        except Exception:
                            pass
                        continue

                    seen_paths.add(parsed.blob_path)
                    messages.append(parsed)

                if batch_count == 0:
                    # No messages — sleep before next poll
                    remaining = window_end - time.monotonic()
                    sleep_time = min(POLL_INTERVAL_SECONDS, max(0, remaining))
                    if sleep_time > 0:
                        await asyncio.sleep(sleep_time)
                else:
                    logger.info(
                        "Collected %d messages (%d total in batch)",
                        batch_count, len(messages),
                    )
                    # Brief pause before next poll to avoid tight loop
                    await asyncio.sleep(1)

            except Exception as e:
                logger.error("Queue poll error: %s", e)
                await asyncio.sleep(POLL_INTERVAL_SECONDS)

        logger.info("Batch window closed: %d messages collected", len(messages))
        return messages

    # ── Continuous Polling ────────────────────────────────────────────────

    async def poll_forever(self, process_callback, on_tick=None) -> None:
        """
        Continuously poll queue → collect batch → call process_callback.

        Args:
            process_callback: async callable(list[QueueMessage]) -> None
            on_tick: optional callable() invoked each iteration (e.g. health heartbeat)
        """
        logger.info("QueueListener: starting continuous polling")
        while self._running:
            try:
                if on_tick:
                    on_tick()
                batch = await self.collect_batch()
                if batch:
                    logger.info("Processing batch of %d messages", len(batch))
                    await process_callback(batch)
                else:
                    logger.debug("Empty batch — continuing to next window")
            except Exception as e:
                logger.error("Batch processing error: %s", e)
                await asyncio.sleep(POLL_INTERVAL_SECONDS)

        logger.info("QueueListener: polling stopped")

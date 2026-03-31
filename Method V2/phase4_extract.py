"""
Phase 4 — Claude AI Extraction Pipeline
ProAI PDF Extract Project

Extracts structured JSON from reinsurance MRC slip PDFs using GPT-4.1 Vision
via Azure AI Foundry. Uses a two-pass approach:
  Pass 1: Boundary detection (labels, sections, nested_sections + page ranges)
  Pass 2: Value extraction per element using its exact page range

Output schema:
  {
    "document": { metadata },
    "key_fields": [ { label, value, page } ... ],   ← all labels flat with page number
    "sections": [ { name, start_page, end_page, labels, nested_sections } ... ]
  }

Usage:
    python phase4_extract.py <path_to_pdf>

Environment variables (set in .env file):
    AZURE_AI_ENDPOINT      — Azure AI Foundry endpoint URL
    AZURE_AI_MODEL_NAME    — Deployed model name
    AZURE_AI_API_KEY       — API key (local testing only)
"""

from __future__ import annotations

import base64
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import fitz  # pymupdf
import requests
from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
logger = logging.getLogger("Phase4Extract")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
load_dotenv()

AZURE_AI_ENDPOINT: str = os.getenv("AZURE_AI_ENDPOINT", "")
AZURE_AI_MODEL_NAME: str = os.getenv("AZURE_AI_MODEL_NAME", "")
AZURE_AI_API_KEY: str = os.getenv("AZURE_AI_API_KEY", "")

RENDER_DPI: int = 200           # Page render resolution — minimum 200 for accuracy
PASS1_MAX_TOKENS: int = 6000    # Boundary detection — three types now
PASS2_MAX_TOKENS: int = 8000    # Full value extraction — sections can be large
API_RETRY_COUNT: int = 3
API_RETRY_DELAY_SECONDS: int = 5
TEMPERATURE: float = 0.0        # Zero temperature — deterministic extraction

OUTPUT_DIR: Path = Path("output")

# Token tracking
token_tracker: dict[str, int] = {
    "prompt_tokens": 0,
    "completion_tokens": 0,
    "total_tokens": 0,
}

# ---------------------------------------------------------------------------
# Prompt loading
# ---------------------------------------------------------------------------
SCRIPT_DIR = Path(__file__).parent


def _load_prompt(filename: str) -> str:
    """Load a prompt template from file."""
    prompt_path = SCRIPT_DIR / filename
    if not prompt_path.exists():
        raise FileNotFoundError(
            f"Prompt file not found: {prompt_path}. "
            "Ensure PASS1_PROMPT.txt, PASS2_LABEL_PROMPT.txt, "
            "and PASS2_SECTION_PROMPT.txt are in the same directory as this script."
        )
    return prompt_path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# PDF rendering
# ---------------------------------------------------------------------------
def render_pdf_pages_to_base64(pdf_path: Path, dpi: int = RENDER_DPI) -> list[str]:
    """
    Render all pages of a PDF to base64-encoded PNG images.

    Returns:
        List of base64 strings, one per page, in page order (1-indexed access via [i-1])

    Raises:
        ValueError: If the PDF has no pages or cannot be opened
    """
    logger.info("Rendering PDF: %s at %d DPI", pdf_path.name, dpi)

    try:
        doc = fitz.open(str(pdf_path))
    except Exception as exc:
        raise ValueError(f"Cannot open PDF '{pdf_path}': {exc}") from exc

    total_pages = len(doc)
    if total_pages == 0:
        raise ValueError(f"PDF '{pdf_path}' has no pages.")

    logger.info("Total pages: %d", total_pages)
    pages_b64: list[str] = []
    matrix = fitz.Matrix(dpi / 72, dpi / 72)

    for page_num in range(total_pages):
        page = doc[page_num]
        pixmap = page.get_pixmap(matrix=matrix, colorspace=fitz.csRGB, alpha=False)
        png_bytes = pixmap.tobytes("png")
        b64 = base64.b64encode(png_bytes).decode("utf-8")
        pages_b64.append(b64)
        logger.debug("Rendered page %d/%d", page_num + 1, total_pages)

    doc.close()
    logger.info("All %d pages rendered successfully.", total_pages)
    return pages_b64


def get_page_images_for_range(
    pages_b64: list[str],
    start_page: int,
    end_page: int,
) -> list[str]:
    """Return base64 page images for a specific page range (1-indexed, inclusive)."""
    total = len(pages_b64)
    start_idx = max(0, start_page - 1)
    end_idx = min(total, end_page)
    return pages_b64[start_idx:end_idx]


# ---------------------------------------------------------------------------
# Azure AI Foundry API call
# ---------------------------------------------------------------------------
def _build_message_content(prompt: str, page_images_b64: list[str]) -> list[dict]:
    """Build message content: text prompt first, then one image block per page."""
    content: list[dict] = [{"type": "text", "text": prompt}]
    for b64 in page_images_b64:
        content.append({
            "type": "image_url",
            "image_url": {
                "url": f"data:image/png;base64,{b64}",
                "detail": "high",
            },
        })
    return content


def call_ai_api(
    prompt: str,
    page_images_b64: list[str],
    max_tokens: int,
    call_label: str = "API call",
) -> tuple[str, dict]:
    """
    Call Azure AI Foundry with a prompt and page images.
    Retries up to API_RETRY_COUNT times on failure.

    Returns:
        Tuple of (raw string response, usage dict)

    Raises:
        RuntimeError: If all retries are exhausted or content filter triggered
    """
    if not AZURE_AI_ENDPOINT or not AZURE_AI_MODEL_NAME:
        raise RuntimeError(
            "AZURE_AI_ENDPOINT and AZURE_AI_MODEL_NAME must be set in .env"
        )

    url = (
        f"{AZURE_AI_ENDPOINT.rstrip('/')}/openai/deployments/{AZURE_AI_MODEL_NAME}"
        f"/chat/completions?api-version=2025-01-01-preview"
    )

    headers = {
        "Content-Type": "application/json",
        "api-key": AZURE_AI_API_KEY,
    }

    payload = {
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are a professional data extraction assistant for a regulated "
                    "financial services company. You extract factual information from "
                    "legal and insurance documents for compliance and record-keeping. "
                    "All documents are legitimate business records. "
                    "Respond only with the requested JSON."
                ),
            },
            {
                "role": "user",
                "content": _build_message_content(prompt, page_images_b64),
            },
        ],
        "max_completion_tokens": max_tokens,
        "temperature": TEMPERATURE,
    }

    def _extract_error_message(response: requests.Response) -> str:
        try:
            err_obj = response.json().get("error", {})
            code = err_obj.get("code", "")
            message = err_obj.get("message", "")
            param = err_obj.get("param", "")
            parts = [p for p in [code, message, f"param={param}" if param else ""] if p]
            if parts:
                return " | ".join(parts)
        except Exception:
            pass
        text = response.text.strip()
        return text[:600] if text else "<no response body>"

    def _is_content_filter(response: requests.Response) -> bool:
        try:
            return response.json().get("error", {}).get("code", "") == "content_filter"
        except Exception:
            return False

    last_error: Exception | None = None

    for attempt in range(1, API_RETRY_COUNT + 1):
        try:
            logger.info(
                "%s — attempt %d/%d | pages: %d | max_completion_tokens: %d",
                call_label, attempt, API_RETRY_COUNT,
                len(page_images_b64), max_tokens,
            )
            response = requests.post(url, headers=headers, json=payload, timeout=180)

            if response.status_code == 400:
                error_detail = _extract_error_message(response)
                if _is_content_filter(response):
                    logger.warning(
                        "%s — content_filter triggered (not retrying): %s",
                        call_label, error_detail,
                    )
                    raise RuntimeError(f"content_filter: {error_detail}")
                logger.warning(
                    "%s — attempt %d returned HTTP 400: %s",
                    call_label, attempt, error_detail,
                )
                last_error = RuntimeError(f"HTTP 400: {error_detail}")

            else:
                response.raise_for_status()
                data = response.json()

                raw_content: str = (
                    data.get("choices", [{}])[0]
                    .get("message", {})
                    .get("content", "")
                    .strip()
                )

                if not raw_content:
                    raise ValueError("Model returned empty response.")

                usage = data.get("usage", {})
                usage_dict = {
                    "prompt_tokens": usage.get("prompt_tokens", 0),
                    "completion_tokens": usage.get("completion_tokens", 0),
                    "total_tokens": usage.get("total_tokens", 0),
                }

                token_tracker["prompt_tokens"] += usage_dict["prompt_tokens"]
                token_tracker["completion_tokens"] += usage_dict["completion_tokens"]
                token_tracker["total_tokens"] += usage_dict["total_tokens"]

                logger.info("%s — success on attempt %d.", call_label, attempt)
                return raw_content, usage_dict

        except RuntimeError:
            raise
        except requests.HTTPError as exc:
            last_error = exc
            logger.warning("%s — attempt %d HTTP error: %s", call_label, attempt, exc)
        except Exception as exc:
            last_error = exc
            logger.warning("%s — attempt %d failed: %s", call_label, attempt, exc)

        if attempt < API_RETRY_COUNT:
            logger.info("Retrying in %d seconds...", API_RETRY_DELAY_SECONDS)
            time.sleep(API_RETRY_DELAY_SECONDS)

    raise RuntimeError(
        f"{call_label} failed after {API_RETRY_COUNT} attempts. "
        f"Last error: {last_error}"
    )


# ---------------------------------------------------------------------------
# JSON parsing helpers
# ---------------------------------------------------------------------------
def _clean_json_response(raw: str) -> str:
    """Strip markdown code fences if the model wraps its response."""
    raw = raw.strip()
    if raw.startswith("```"):
        lines = raw.splitlines()
        lines = lines[1:] if lines[0].startswith("```") else lines
        lines = lines[:-1] if lines and lines[-1].strip() == "```" else lines
        raw = "\n".join(lines).strip()
    return raw


def parse_json_response(raw: str, call_label: str) -> dict:
    """
    Parse the model's JSON response.

    Raises:
        ValueError: If the response cannot be parsed as valid JSON
    """
    cleaned = _clean_json_response(raw)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"{call_label} — invalid JSON response. "
            f"Parse error: {exc}. Raw response (first 500 chars): {raw[:500]}"
        ) from exc


# ---------------------------------------------------------------------------
# Pass 1 — Boundary detection
# ---------------------------------------------------------------------------
def run_pass1_boundary_detection(pages_b64: list[str]) -> list[dict]:
    """
    Send all pages to the model and identify element boundaries.
    Now returns three types: label, section, nested_section.

    Returns:
        List of boundary dicts: [{type, name, start_page, end_page}, ...]

    Raises:
        ValueError: If Pass 1 returns invalid JSON (fails entire document)
    """
    logger.info("=== PASS 1: Boundary Detection ===")
    logger.info("Sending all %d pages to model.", len(pages_b64))

    prompt_template = _load_prompt("PASS1_PROMPT.txt")

    raw_response, usage = call_ai_api(
        prompt=prompt_template,
        page_images_b64=pages_b64,
        max_tokens=PASS1_MAX_TOKENS,
        call_label="Pass1-BoundaryDetection",
    )
    logger.info(
        "Pass1 API call tokens — prompt: %d, completion: %d, total: %d",
        usage["prompt_tokens"], usage["completion_tokens"], usage["total_tokens"],
    )

    parsed = parse_json_response(raw_response, call_label="Pass1-BoundaryDetection")
    boundaries: list[dict] = parsed.get("boundaries", [])

    if not boundaries:
        raise ValueError(
            "Pass 1 returned no boundaries. "
            "The model did not identify any labels or section headers."
        )

    valid_types = {"label", "section", "nested_section"}
    for i, b in enumerate(boundaries):
        if b.get("type") not in valid_types:
            raise ValueError(
                f"Pass 1 boundary [{i}] has invalid type: {b.get('type')}. "
                f"Expected one of: {valid_types}"
            )
        if not b.get("name"):
            raise ValueError(f"Pass 1 boundary [{i}] is missing 'name' field.")
        if not isinstance(b.get("start_page"), int) or not isinstance(b.get("end_page"), int):
            raise ValueError(
                f"Pass 1 boundary [{i}] '{b.get('name')}' has non-integer page numbers."
            )

    labels = [b for b in boundaries if b["type"] == "label"]
    sections = [b for b in boundaries if b["type"] == "section"]
    nested = [b for b in boundaries if b["type"] == "nested_section"]

    logger.info(
        "Pass 1 complete. Found %d elements: %d labels, %d sections, %d nested sections.",
        len(boundaries), len(labels), len(sections), len(nested),
    )

    for b in boundaries:
        logger.info(
            "  [%s] '%s' — pages %d to %d",
            b["type"].upper(), b["name"], b["start_page"], b["end_page"],
        )

    return boundaries


# ---------------------------------------------------------------------------
# Pass 2 — Value extraction
# ---------------------------------------------------------------------------
def run_pass2_extract_label(
    label_name: str,
    start_page: int,
    end_page: int,
    pages_b64: list[str],
    sequence: int,
) -> dict[str, Any]:
    """Extract the value for a single label element."""
    call_label = f"Pass2-Label[{sequence}]-'{label_name}'-pp{start_page}-{end_page}"

    prompt_template = _load_prompt("PASS2_LABEL_PROMPT.txt")
    prompt = (
        prompt_template
        .replace("{label_name}", label_name)
        .replace("{start_page}", str(start_page))
        .replace("{end_page}", str(end_page))
    )

    page_images = get_page_images_for_range(pages_b64, start_page, end_page)

    try:
        raw_response, usage = call_ai_api(
            prompt=prompt,
            page_images_b64=page_images,
            max_tokens=PASS2_MAX_TOKENS,
            call_label=call_label,
        )
        parsed = parse_json_response(raw_response, call_label=call_label)
        value = parsed.get("value")

        logger.info(
            "  [%d] LABEL '%s' — extracted (value: %s chars) [tokens: %d]",
            sequence, label_name,
            len(str(value)) if value is not None else "null",
            usage["total_tokens"],
        )

    except Exception as exc:
        logger.warning(
            "  [%d] LABEL '%s' — extraction failed, setting null. Error: %s",
            sequence, label_name, exc,
        )
        value = None
        usage = {"total_tokens": 0}

    return {
        "type": "label",
        "sequence": sequence,
        "label": label_name,
        "value": value,
        "start_page": start_page,
        "end_page": end_page,
    }


def run_pass2_extract_section(
    section_name: str,
    start_page: int,
    end_page: int,
    pages_b64: list[str],
    sequence: int,
    section_type: str = "section",
) -> dict[str, Any]:
    """Extract structured content for a section or nested section."""
    call_label = f"Pass2-{section_type.title()}[{sequence}]-'{section_name}'-pp{start_page}-{end_page}"

    prompt_template = _load_prompt("PASS2_SECTION_PROMPT.txt")
    prompt = (
        prompt_template
        .replace("{section_name}", section_name)
        .replace("{start_page}", str(start_page))
        .replace("{end_page}", str(end_page))
    )

    page_images = get_page_images_for_range(pages_b64, start_page, end_page)

    try:
        raw_response, usage = call_ai_api(
            prompt=prompt,
            page_images_b64=page_images,
            max_tokens=PASS2_MAX_TOKENS,
            call_label=call_label,
        )
        parsed = parse_json_response(raw_response, call_label=call_label)
        value = parsed.get("value", {})

        logger.info(
            "  [%d] %s '%s' — extracted (%d top-level keys) [tokens: %d]",
            sequence, section_type.upper(), section_name,
            len(value) if isinstance(value, dict) else 0,
            usage["total_tokens"],
        )

    except Exception as exc:
        logger.warning(
            "  [%d] %s '%s' — extraction failed, setting null. Error: %s",
            sequence, section_type.upper(), section_name, exc,
        )
        value = None
        usage = {"total_tokens": 0}

    return {
        "type": section_type,
        "sequence": sequence,
        "name": section_name,
        "value": value,
        "start_page": start_page,
        "end_page": end_page,
    }


# ---------------------------------------------------------------------------
# Output assembly — two-layer schema
# ---------------------------------------------------------------------------
def assemble_output_json(
    source_file: str,
    total_pages: int,
    raw_blocks: list[dict],
) -> dict:
    """
    Assemble the final two-layer output JSON:
      - key_fields: all labels as a flat array with page number
      - sections: all sections with their nested content
    """
    key_fields: list[dict] = []
    sections: list[dict] = []

    for block in raw_blocks:
        block_type = block.get("type")

        if block_type == "label":
            # Every label goes into key_fields with page number
            key_fields.append({
                "label": block["label"],
                "value": block["value"],
                "page": block["start_page"],
            })

        elif block_type == "section":
            # Top-level sections go into sections array
            section_entry: dict[str, Any] = {
                "name": block["name"],
                "start_page": block["start_page"],
                "end_page": block["end_page"],
                "content": block.get("value") or {},
            }
            sections.append(section_entry)

        elif block_type == "nested_section":
            # Nested sections are attached to their parent section
            # Parent = the last section whose page range contains this nested section
            parent = _find_parent_section(sections, block["start_page"])
            nested_entry: dict[str, Any] = {
                "name": block["name"],
                "start_page": block["start_page"],
                "end_page": block["end_page"],
                "content": block.get("value") or {},
            }
            if parent is not None:
                if "nested_sections" not in parent:
                    parent["nested_sections"] = []
                parent["nested_sections"].append(nested_entry)
            else:
                # No parent found — attach to sections at top level with a flag
                logger.warning(
                    "Nested section '%s' (page %d) has no parent section — "
                    "attaching at top level.",
                    block["name"], block["start_page"],
                )
                sections.append({
                    "name": block["name"],
                    "start_page": block["start_page"],
                    "end_page": block["end_page"],
                    "content": block.get("value") or {},
                    "_note": "orphaned nested section — no parent found",
                })

    return {
        "document": {
            "source_file": source_file,
            "extracted_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "total_pages_processed": total_pages,
            "extraction_model": AZURE_AI_MODEL_NAME,
            "extraction_version": "2.0",
        },
        "key_fields": key_fields,
        "sections": sections,
    }


def _find_parent_section(
    sections: list[dict],
    nested_start_page: int,
) -> dict | None:
    """
    Find the most recent top-level section whose page range contains nested_start_page.
    Returns the section dict (mutable) or None.
    """
    # Walk backwards — most recently added section is most likely parent
    for section in reversed(sections):
        if (
            section.get("start_page", 0) <= nested_start_page
            and section.get("end_page", 0) >= nested_start_page
        ):
            return section
    return None


def save_output_json(output_json: dict, source_pdf_path: Path) -> Path:
    """Save the output JSON to the output directory."""
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    output_filename = source_pdf_path.stem + ".json"
    output_path = OUTPUT_DIR / output_filename
    output_path.write_text(
        json.dumps(output_json, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    logger.info("Output saved: %s", output_path.resolve())
    return output_path


# ---------------------------------------------------------------------------
# Main orchestration
# ---------------------------------------------------------------------------
def extract_pdf(pdf_path: Path) -> Path:
    """
    Full extraction pipeline for a single PDF.

    Args:
        pdf_path: Path to the PDF file to process

    Returns:
        Path to the output JSON file

    Raises:
        ValueError: On PDF rendering failure or Pass 1 failure (dead-letter worthy)
        RuntimeError: On API configuration errors
    """
    if not pdf_path.exists():
        raise FileNotFoundError(f"PDF not found: {pdf_path}")

    logger.info("=" * 60)
    logger.info("Starting extraction: %s", pdf_path.name)
    logger.info("=" * 60)

    start_time = time.perf_counter()

    # Step 1 — Render all pages
    pages_b64 = render_pdf_pages_to_base64(pdf_path)
    total_pages = len(pages_b64)
    logger.info("Processing all %d pages.", total_pages)

    # Step 2 — Pass 1: Boundary detection
    boundaries = run_pass1_boundary_detection(pages_b64)

    # Step 3 — Pass 2: Value extraction for each boundary
    logger.info("=== PASS 2: Value Extraction (%d elements) ===", len(boundaries))
    raw_blocks: list[dict] = []

    for sequence, boundary in enumerate(boundaries, start=1):
        element_type = boundary["type"]
        name = boundary["name"]
        start_page = boundary["start_page"]
        end_page = boundary["end_page"]

        if element_type == "label":
            block = run_pass2_extract_label(
                label_name=name,
                start_page=start_page,
                end_page=end_page,
                pages_b64=pages_b64,
                sequence=sequence,
            )
        elif element_type in ("section", "nested_section"):
            block = run_pass2_extract_section(
                section_name=name,
                start_page=start_page,
                end_page=end_page,
                pages_b64=pages_b64,
                sequence=sequence,
                section_type=element_type,
            )
        else:
            logger.warning(
                "Unknown element type '%s' for '%s' — skipping.",
                element_type, name,
            )
            continue

        raw_blocks.append(block)

    # Step 4 — Assemble two-layer output
    output_json = assemble_output_json(
        source_file=pdf_path.name,
        total_pages=total_pages,
        raw_blocks=raw_blocks,
    )

    output_path = save_output_json(output_json, pdf_path)

    elapsed = time.perf_counter() - start_time
    logger.info("=" * 60)
    logger.info(
        "Extraction complete: %s | %d elements | %.1f seconds",
        pdf_path.name, len(raw_blocks), elapsed,
    )
    logger.info(
        "Output: %d key_fields | %d sections",
        len(output_json["key_fields"]),
        len(output_json["sections"]),
    )
    logger.info("Output file: %s", output_path.resolve())
    logger.info(
        "Token usage — Prompt: %d | Completion: %d | Total: %d",
        token_tracker["prompt_tokens"],
        token_tracker["completion_tokens"],
        token_tracker["total_tokens"],
    )
    logger.info("=" * 60)

    return output_path


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python phase4_extract.py <path_to_pdf>")
        print("Example: python phase4_extract.py test_docs/HISCOX-sample.pdf")
        sys.exit(1)

    pdf_path = Path(sys.argv[1])

    try:
        output_path = extract_pdf(pdf_path)
        print(f"\nSuccess. Output: {output_path.resolve()}")
        sys.exit(0)
    except (ValueError, FileNotFoundError) as exc:
        logger.error("Document-level failure (dead-letter): %s", exc)
        print(f"\nFailed: {exc}")
        sys.exit(2)
    except RuntimeError as exc:
        logger.error("Configuration or API error: %s", exc)
        print(f"\nError: {exc}")
        sys.exit(3)


if __name__ == "__main__":
    main()

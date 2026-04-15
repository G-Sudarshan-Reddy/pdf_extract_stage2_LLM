"""
Phase 4 — Claude AI Extraction Pipeline v4.1
ProAI PDF Extract Project

Architecture:
  Step 1: Code-based section boundary detection (pdf_section_finder.py)
  Step 2: Per section — extract raw text using PyMuPDF (zero AI cost)
  Step 3: Per section — single AI call with raw text + images as ground truth
  Step 4: Per section — validate extracted values against raw text
  Step 5: Assemble 8 section JSONs into final document JSON
  Step 6: Post-JSON analysis — AI fixes nulls/empties and broken key-value pairs

Anti-hallucination strategy:
  - Raw PDF text is injected into every prompt as ground truth
  - Model is explicitly told to only return values found in raw text
  - Every extracted value is cross-checked against raw text
  - Values not found in raw text are flagged UNVERIFIED for human review

Output schema v4.0:
  {
    "document": { metadata + validation_summary },
    "key_fields": [ { label, value, page, section, confidence } ],
    "sections":   [ { name, start_page, end_page, status, content, nested_sections } ],
    "validation_report": [ { label, section, page, status, note } ]
  }

Usage:
    Single PDF:   python phase4_extract.py <path_to_pdf>
    Batch mode:   python phase4_extract.py <pdf1> <pdf2> ... <pdfN>
    Directory:    python phase4_extract.py <directory_of_pdfs>
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, Optional

import aiohttp
import fitz  # pymupdf
import pdfplumber
from collections import defaultdict
from dotenv import load_dotenv

from pdf_section_finder import get_section_boundaries, SectionBoundary
from output_from_riskdetails_examination_function import extract_wording_sections

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
    stream=sys.stdout,
)
logger = logging.getLogger("Phase4Extract")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
load_dotenv()

AZURE_AI_ENDPOINT: str = os.getenv("AZURE_AI_ENDPOINT", "")
AZURE_AI_MODEL_NAME: str = os.getenv("AZURE_AI_MODEL_NAME", "")
AZURE_AI_API_KEY: str = os.getenv("AZURE_AI_API_KEY", "")

RENDER_DPI: int = int(os.getenv("RENDER_DPI", "200"))
SECTION_MAX_TOKENS: int = 16000
API_RETRY_COUNT: int = 3
API_RETRY_DELAY_SECONDS: int = 5
TEMPERATURE: float = 0.0
API_MAX_IMAGES: int = 50
BATCH_OVERLAP_PAGES: int = 5

OUTPUT_DIR: Path = Path("output")
SCRIPT_DIR: Path = Path(__file__).parent
PROMPTS_DIR: Path = SCRIPT_DIR / "prompts"

# Concurrency controls
MAX_CONCURRENT_PDFS: int = int(os.getenv("MAX_CONCURRENT_PDFS", "10"))
MAX_CONCURRENT_API_CALLS: int = int(os.getenv("MAX_CONCURRENT_API_CALLS", "20"))
MAX_MISSING_SECTIONS: int = int(os.getenv("MAX_MISSING_SECTIONS", "4"))
# Semaphore is created at runtime in async context
_api_semaphore: asyncio.Semaphore | None = None


def _get_api_semaphore() -> asyncio.Semaphore:
    """Lazy-init semaphore (must be created inside a running event loop)."""
    global _api_semaphore
    if _api_semaphore is None:
        _api_semaphore = asyncio.Semaphore(MAX_CONCURRENT_API_CALLS)
    return _api_semaphore


class TokenTracker:
    """Thread/task-safe per-PDF token usage tracker."""

    def __init__(self) -> None:
        self.prompt_tokens: int = 0
        self.completion_tokens: int = 0
        self.total_tokens: int = 0
        self._lock = asyncio.Lock()

    async def add(self, usage: dict[str, int]) -> None:
        async with self._lock:
            self.prompt_tokens += usage.get("prompt_tokens", 0)
            self.completion_tokens += usage.get("completion_tokens", 0)
            self.total_tokens += usage.get("total_tokens", 0)

    def to_dict(self) -> dict[str, int]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
        }

# ---------------------------------------------------------------------------
# Section → prompt file mapping
# ---------------------------------------------------------------------------
SECTION_PROMPT_MAP: dict[str, str] = {
    "PRE_DOCUMENT":                    "SECTION_PRE_DOCUMENT.txt",
    "RISK DETAILS":                    "SECTION_RISK_DETAILS.txt",
    "INFORMATION":                     "SECTION_INFORMATION.txt",
    "SECURITY DETAILS":                "SECTION_SECURITY_DETAILS.txt",
    "SUBSCRIPTION AGREEMENT":          "SECTION_SUBSCRIPTION_AGREEMENT.txt",
    "FISCAL AND REGULATORY":           "SECTION_FISCAL_AND_REGULATORY.txt",
    "BROKER REMUNERATION AND DEDUCTIONS": "SECTION_BROKER_REMUNERATION.txt",
    "POST_DOCUMENT":                   "SECTION_POST_DOCUMENT.txt",
}

# Canonical → prompt file for variants
SECTION_PROMPT_ALIASES: dict[str, str] = {
    "CONTRACT ADMINISTRATION AND ADVISORY SECTIONS SUBSCRIPTION AGREEMENT": "SECTION_SUBSCRIPTION_AGREEMENT.txt",
    "CONTRACT ADMINISTRATION AND ADVISORY SECTIONS": "SECTION_SUBSCRIPTION_AGREEMENT.txt",
}


# ---------------------------------------------------------------------------
# Prompt loading
# ---------------------------------------------------------------------------
def _load_section_prompt(canonical_name: str) -> str:
    """Load the section-specific prompt for a given section."""
    filename = SECTION_PROMPT_MAP.get(canonical_name) or SECTION_PROMPT_ALIASES.get(canonical_name)
    if not filename:
        logger.warning(
            "No specific prompt for section '%s' — using POST_DOCUMENT prompt as fallback.",
            canonical_name,
        )
        filename = "SECTION_POST_DOCUMENT.txt"

    prompt_path = PROMPTS_DIR / filename
    if not prompt_path.exists():
        raise FileNotFoundError(f"Prompt file not found: {prompt_path}")
    return prompt_path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# PDF rendering
# ---------------------------------------------------------------------------
def render_pdf_pages_to_base64(pdf_path: Path, dpi: int = RENDER_DPI) -> list[str]:
    """Render all PDF pages to base64-encoded PNG images."""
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
        pages_b64.append(base64.b64encode(pixmap.tobytes("png")).decode("utf-8"))

    doc.close()
    logger.info("All %d pages rendered.", total_pages)
    return pages_b64


def get_page_images_for_range(
    pages_b64: list[str],
    start_page: int,
    end_page: int,
) -> list[str]:
    """Return base64 images for a 1-indexed inclusive page range."""
    total = len(pages_b64)
    return pages_b64[max(0, start_page - 1):min(total, end_page)]


# ---------------------------------------------------------------------------
# Raw text extraction (PyMuPDF — zero AI cost)
# ---------------------------------------------------------------------------
def extract_raw_text_for_pages(pdf_path: Path, start_page: int, end_page: int) -> str:
    """
    Extract plain text from a page range using PyMuPDF.
    This is the ground truth used to detect hallucinations.
    """
    try:
        doc = fitz.open(str(pdf_path))
    except Exception as exc:
        raise ValueError(f"Cannot open PDF: {exc}") from exc

    total_pages = len(doc)
    text_parts: list[str] = []

    for page_idx in range(
        max(0, start_page - 1),
        min(total_pages, end_page)
    ):
        page = doc[page_idx]
        page_text = page.get_text("text")
        text_parts.append(f"[PAGE {page_idx + 1}]\n{page_text}")

    doc.close()
    return "\n\n".join(text_parts)


# ---------------------------------------------------------------------------
# Azure AI Foundry API
# ---------------------------------------------------------------------------
def _build_message_content(prompt: str, page_images_b64: list[str]) -> list[dict]:
    content: list[dict] = [{"type": "text", "text": prompt}]
    for b64 in page_images_b64:
        content.append({
            "type": "image_url",
            "image_url": {"url": f"data:image/png;base64,{b64}", "detail": "high"},
        })
    return content


async def call_ai_api(
    prompt: str,
    page_images_b64: list[str],
    max_tokens: int,
    call_label: str,
    tracker: TokenTracker | None = None,
) -> tuple[str, dict]:
    """Call Azure AI Foundry (async). Returns (raw_response, usage_dict)."""
    if not AZURE_AI_ENDPOINT or not AZURE_AI_MODEL_NAME:
        raise RuntimeError("AZURE_AI_ENDPOINT and AZURE_AI_MODEL_NAME must be set in .env")

    url = (
        f"{AZURE_AI_ENDPOINT.rstrip('/')}/openai/deployments/{AZURE_AI_MODEL_NAME}"
        f"/chat/completions?api-version=2025-01-01-preview"
    )
    headers = {"Content-Type": "application/json", "api-key": AZURE_AI_API_KEY}
    payload = {
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are a professional data extraction assistant for a regulated "
                    "financial services company. You extract factual information from "
                    "legal and insurance documents for compliance purposes. "
                    "You ONLY return values that exist in the provided raw text. "
                    "You NEVER invent, infer, or hallucinate values. "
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

    semaphore = _get_api_semaphore()
    last_error: Exception | None = None

    for attempt in range(1, API_RETRY_COUNT + 1):
        try:
            logger.info(
                "%s — attempt %d/%d | pages: %d | max_tokens: %d",
                call_label, attempt, API_RETRY_COUNT, len(page_images_b64), max_tokens,
            )
            async with semaphore:
                timeout = aiohttp.ClientTimeout(total=180)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.post(url, headers=headers, json=payload) as response:
                        body = await response.json()

                        if response.status == 400:
                            err = body.get("error", {})
                            detail = " | ".join(
                                p for p in [err.get("code", ""), err.get("message", "")] if p
                            ) or str(body)[:400]
                            if err.get("code") == "content_filter":
                                raise RuntimeError(f"content_filter: {detail}")
                            logger.warning("%s — HTTP 400: %s", call_label, detail)
                            last_error = RuntimeError(f"HTTP 400: {detail}")
                            continue

                        if response.status >= 400:
                            raise aiohttp.ClientResponseError(
                                response.request_info,
                                response.history,
                                status=response.status,
                                message=str(body)[:400],
                            )

                        raw = (
                            body.get("choices", [{}])[0]
                            .get("message", {})
                            .get("content", "")
                            .strip()
                        )
                        if not raw:
                            raise ValueError("Model returned empty response.")

                        usage = body.get("usage", {})
                        usage_dict = {
                            "prompt_tokens": usage.get("prompt_tokens", 0),
                            "completion_tokens": usage.get("completion_tokens", 0),
                            "total_tokens": usage.get("total_tokens", 0),
                        }
                        if tracker:
                            await tracker.add(usage_dict)

                        logger.info("%s — success on attempt %d.", call_label, attempt)
                        return raw, usage_dict

        except RuntimeError:
            raise
        except Exception as exc:
            last_error = exc
            logger.warning("%s — attempt %d failed: %s", call_label, attempt, exc)

        if attempt < API_RETRY_COUNT:
            logger.info("Retrying in %d seconds...", API_RETRY_DELAY_SECONDS)
            await asyncio.sleep(API_RETRY_DELAY_SECONDS)

    raise RuntimeError(
        f"{call_label} failed after {API_RETRY_COUNT} attempts. Last error: {last_error}"
    )


# ---------------------------------------------------------------------------
# JSON parsing
# ---------------------------------------------------------------------------
def _clean_json(raw: str) -> str:
    raw = raw.strip()
    if raw.startswith("```"):
        lines = raw.splitlines()
        lines = lines[1:] if lines[0].startswith("```") else lines
        lines = lines[:-1] if lines and lines[-1].strip() == "```" else lines
        raw = "\n".join(lines).strip()
    return raw


def _repair_common_json_issues(text: str) -> str:
    """Repair common LLM JSON formatting mistakes while preserving content."""
    repaired = text

    # Remove trailing commas before object/array close.
    repaired = re.sub(r",\s*([}\]])", r"\1", repaired)

    # Fix line-continuation style backslash+newline into escaped newline.
    repaired = re.sub(r"\\\r?\n", r"\\n", repaired)

    return repaired

def parse_json_response(raw: str, call_label: str) -> dict:
    cleaned = _clean_json(raw)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError as exc:
        repaired = _repair_common_json_issues(cleaned)
        if repaired != cleaned:
            try:
                logger.warning("%s — invalid JSON; repaired common formatting issues.", call_label)
                return json.loads(repaired)
            except json.JSONDecodeError:
                pass

        raise ValueError(
            f"{call_label} — invalid JSON. Error: {exc}. Response (first 500): {raw[:500]}"
        ) from exc


# ---------------------------------------------------------------------------
# Validation — anti-hallucination check
# ---------------------------------------------------------------------------
def _normalise_for_check(text: str) -> str:
    """Normalise text for comparison — lowercase, collapse whitespace."""
    return re.sub(r"\s+", " ", text.lower().strip())


def validate_value_against_raw_text(
    value: Any,
    raw_text: str,
    label: str,
) -> str:
    """
    Check if an extracted value appears in the raw PDF text.

    Returns:
        "VERIFIED"    — value found in raw text
        "UNVERIFIED"  — value not found in raw text (possible hallucination)
        "NULL"        — value is null (may or may not be correct)
        "SKIPPED"     — value is a dict/object (nested, skip string check)
    """
    if value is None:
        return "NULL"

    if isinstance(value, dict):
        return "SKIPPED"

    value_str = str(value).strip()
    if not value_str:
        return "NULL"

    # For very short values (single words, single numbers) — lighter check
    norm_value = _normalise_for_check(value_str)
    norm_raw = _normalise_for_check(raw_text)

    # Check first 80 chars of value against raw text — avoids false negatives
    # on long values where the first meaningful phrase must be present
    check_phrase = norm_value[:80].strip()
    if not check_phrase:
        return "NULL"

    if check_phrase in norm_raw:
        return "VERIFIED"

    # Fallback: check individual key tokens for very short values
    tokens = [t for t in norm_value.split() if len(t) > 3]
    if tokens and all(t in norm_raw for t in tokens[:3]):
        return "VERIFIED"

    return "UNVERIFIED"


def _filter_phantom_labels(
    labels: dict[str, Any],
    raw_text: str,
) -> dict[str, Any]:
    """
    Remove phantom labels — labels with null/empty values whose label text
    does not appear in the raw PDF text.  These are over-extraction artifacts
    where the model created a label entry for text that doesn't exist as a
    real label in the document.

    Conservative approach: only remove labels that are clearly phantom
    (long label text not found at all in raw text).  Short labels or labels
    that could be partial matches are kept.
    """
    norm_raw = _normalise_for_check(raw_text)
    filtered: dict[str, Any] = {}
    removed_count = 0

    for label_name, value in labels.items():
        # Keep labels that have actual values
        if value is not None and value != "" and value != {}:
            filtered[label_name] = value
            continue

        # For null/empty values, check if the label text itself exists in the raw text
        norm_label = _normalise_for_check(label_name)
        # Remove trailing colon for matching
        norm_label_stripped = norm_label.rstrip(":")

        # Keep short labels — they are too common to reliably identify as phantom
        if len(norm_label_stripped) < 8:
            filtered[label_name] = value
            continue

        # Check if any significant word from the label appears in raw text
        # (partial match — more conservative than full-string match)
        words = [w for w in norm_label_stripped.split() if len(w) >= 4]
        word_match = any(w in norm_raw for w in words) if words else True

        if norm_label_stripped and (
            norm_label_stripped in norm_raw or norm_label in norm_raw or word_match
        ):
            # Label exists in raw text — keep it (genuinely empty value)
            filtered[label_name] = value
        else:
            removed_count += 1
            logger.info(
                "  Removed phantom label '%s' (null value, label not in raw text)",
                label_name,
            )

    if removed_count:
        logger.info("  Filtered out %d phantom label(s)", removed_count)
    return filtered


# ---------------------------------------------------------------------------
# Code-based wording boundary detection (fallback for unreliable AI value)
# ---------------------------------------------------------------------------

def _detect_wording_start(pdf_path: Path, start_page: int, end_page: int) -> int | None:
    """
    Detect the page where wording clauses begin using PyMuPDF font analysis.

    MRC label-value pages have multiple short, ALL-CAPS, bold lines ending with
    ':' in the left column (x0 < 200).  Scans pages sequentially from the start
    and returns the first page that does NOT have ≥2 such labels — i.e. the
    first page after the consecutive label pages end.

    Returns the wording start page (1-indexed), or None if detection fails.
    """
    doc = fitz.open(str(pdf_path))

    try:
        for pnum in range(start_page, end_page + 1):
            page = doc[pnum - 1]
            text_dict = page.get_text("dict")
            label_count = 0

            for block in text_dict.get("blocks", []):
                if block.get("type") != 0:
                    continue
                for line in block.get("lines", []):
                    bbox = line.get("bbox", [0, 0, 0, 0])
                    x0 = bbox[0]
                    if x0 > 200:  # not in left column
                        continue

                    spans = line.get("spans", [])
                    if not spans:
                        continue

                    text = "".join(s.get("text", "") for s in spans).strip()
                    if not text or len(text) < 3 or len(text) > 60:
                        continue

                    # Skip numbered clause sub-headings (wording content, not labels)
                    if re.match(r"^\d+[\.\)]\s", text):
                        continue

                    if not text.rstrip().endswith(":"):
                        continue

                    # Check if all spans are bold
                    all_bold = all(
                        s.get("flags", 0) & 16
                        or any(
                            b in s.get("font", "").lower()
                            for b in ("bold", "heavy", "black")
                        )
                        for s in spans
                    )
                    if not all_bold:
                        continue

                    # MRC labels are ALL-CAPS — check uppercase ratio
                    alpha = "".join(c for c in text if c.isalpha())
                    if alpha and sum(1 for c in alpha if c.isupper()) / len(alpha) >= 0.75:
                        label_count += 1

            # First page with <2 matching labels = wording boundary
            if label_count < 2:
                # Sanity: must be past at least the first page
                if pnum > start_page and pnum <= end_page:
                    return pnum
                # If first page itself fails, keep scanning
                continue
    finally:
        doc.close()

    return None


# ---------------------------------------------------------------------------
# Long nested section extraction — pdfplumber-based (no AI cost)
# ---------------------------------------------------------------------------
_BOLD_HINTS = ("bold", "black", "heavy", "semibold", "demi")


def _is_bold_font(fontname: str) -> bool:
    return any(h in (fontname or "").lower() for h in _BOLD_HINTS)


def _is_date_only_text(text: str) -> bool:
    """Return True if every non-empty line in *text* is a date string."""
    lines = [l.strip() for l in text.strip().splitlines() if l.strip()]
    if not lines:
        return False
    date_patterns = [
        r'^\d{1,2}/\d{1,2}/\d{2,4}$',
        r'^\d{4}-\d{1,2}-\d{1,2}$',
        r'^\d{1,2}\s+(January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{4}$',
        r'^\d{1,2}\s+\w+\s+\d{4}$',
    ]
    for line in lines:
        if not any(re.match(p, line, re.IGNORECASE) for p in date_patterns):
            return False
    return True


def _extract_bold_upper_headings(
    pdf_path: Path,
    start_page: int,
    end_page: int,
    footer_height: int = 80,
    y_tolerance: int = 2,
) -> list[dict]:
    """Extract bold uppercase heading lines from a page range using pdfplumber."""
    results: list[dict] = []
    with pdfplumber.open(str(pdf_path)) as pdf:
        total_pages = len(pdf.pages)
        s = max(1, start_page)
        e = min(end_page, total_pages)

        for pnum in range(s, e + 1):
            page = pdf.pages[pnum - 1]
            body = page.within_bbox((0, 0, page.width, page.height - footer_height))
            chars = body.chars

            lines: dict[float, list] = defaultdict(list)
            for ch in chars:
                y_center = (ch["top"] + ch["bottom"]) / 2
                y_key = round(y_center / y_tolerance) * y_tolerance
                lines[y_key].append(ch)

            for _, line_chars in lines.items():
                line_chars = sorted(line_chars, key=lambda c: c["x0"])
                line_text = "".join(c["text"] for c in line_chars).strip()

                if not line_text or not any(ch.isalpha() for ch in line_text):
                    continue

                letters_only = "".join(ch for ch in line_text if ch.isalpha())
                if not letters_only.isupper():
                    continue

                has_nonbold_letter = any(
                    c["text"].isalpha() and not _is_bold_font(c.get("fontname", ""))
                    for c in line_chars
                )
                if has_nonbold_letter:
                    continue

                results.append({"page": pnum, "text": line_text})
    return results


def _extract_sections_between_headings(
    pdf_path: Path,
    headings: list[dict],
    start_page: int,
    end_page: int,
    footer_height: int = 80,
) -> list[dict]:
    """Extract text between consecutive headings, returning list of {from_word, text}."""
    page_start_offset: dict[int, int] = {}
    page_end_offset: dict[int, int] = {}
    combined_text = ""

    with pdfplumber.open(str(pdf_path)) as pdf:
        total_pages = len(pdf.pages)
        for p in range(max(1, start_page), min(end_page, total_pages) + 1):
            page_start_offset[p] = len(combined_text)
            page = pdf.pages[p - 1]
            body = page.within_bbox((0, 0, page.width, page.height - footer_height))
            page_text = body.extract_text() or ""
            combined_text += page_text + "\n"
            page_end_offset[p] = len(combined_text)

    sections: list[dict] = []
    search_cursor = 0

    for i, curr in enumerate(headings):
        curr_word = curr["text"]
        curr_page = curr["page"]

        curr_pos = combined_text.find(curr_word, search_cursor)
        if curr_pos == -1:
            curr_pos = combined_text.find(curr_word, page_start_offset.get(curr_page, 0))

        if curr_pos == -1:
            sections.append({"from_word": curr_word, "text": "null"})
            continue

        content_start = curr_pos + len(curr_word)

        if i + 1 < len(headings):
            next_word = headings[i + 1]["text"]
            next_pos = combined_text.find(next_word, content_start)
            if next_pos == -1:
                extracted = "null"
            else:
                extracted = combined_text[content_start:next_pos].strip()
                if not extracted:
                    extracted = "null"
        else:
            extracted = combined_text[content_start:page_end_offset.get(end_page, len(combined_text))].strip()
            if not extracted:
                extracted = "null"

        sections.append({"from_word": curr_word, "text": extracted})
        search_cursor = content_start

    return sections


def _extract_long_section_content(
    pdf_path: Path,
    start_page: int,
    end_page: int,
    footer_height: int = 80,
) -> str:
    """
    For nested sections spanning many pages, extract full content using
    pdfplumber bold-heading detection and text-between-headings extraction.
    Filters out headings whose extracted text is null, < 20 chars, or date-only.
    Returns a formatted content string: "HEADING\\ntext\\n\\nHEADING\\ntext\\n..."
    """
    logger.info(
        "  Long-section pdfplumber extraction: pages %d–%d", start_page, end_page
    )

    # Step 1: Extract bold uppercase headings
    headings = _extract_bold_upper_headings(pdf_path, start_page, end_page, footer_height)
    if not headings:
        logger.warning("  No bold uppercase headings found in pages %d–%d", start_page, end_page)
        return ""

    logger.info("  Found %d bold uppercase headings", len(headings))

    # Step 2: First pass — extract text between headings to identify exclusions
    raw_sections = _extract_sections_between_headings(
        pdf_path, headings, start_page, end_page, footer_height
    )

    # Step 3: Identify headings to exclude (null, short, or date-only text)
    exclude_keys: set[str] = set()
    for row in raw_sections:
        text = row.get("text", "")
        cleaned = " ".join((text or "").split())
        if text == "null" or len(cleaned) < 20 or _is_date_only_text(text):
            exclude_keys.add(row["from_word"])

    if exclude_keys:
        logger.info("  Excluding %d headings: %s", len(exclude_keys), sorted(exclude_keys))

    # Step 4: Filter headings and re-extract
    filtered_headings = [h for h in headings if h["text"] not in exclude_keys]
    logger.info("  Headings after filtering: %d", len(filtered_headings))

    if not filtered_headings:
        return ""

    sections = _extract_sections_between_headings(
        pdf_path, filtered_headings, start_page, end_page, footer_height
    )

    # Step 5: Format as content string
    parts: list[str] = []
    for sec in sections:
        heading = sec["from_word"]
        text = sec["text"]
        if text and text != "null":
            parts.append(f"{heading}\n{text}")
        else:
            parts.append(heading)

    content = "\n\n".join(parts)
    logger.info("  Extracted %d chars of content from %d sections", len(content), len(sections))
    return content


def _content_to_text(content: Any) -> str:
    """Flatten nested content into text for stub detection and logging."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        return "\n".join(
            part for part in (_content_to_text(value) for value in content.values()) if part.strip()
        )
    if isinstance(content, list):
        return "\n".join(
            part for part in (_content_to_text(value) for value in content) if part.strip()
        )
    return str(content)


def _is_stub_content(content: Any, start_page: int, end_page: int) -> bool:
    """Detect if content is a placeholder/stub rather than actual extracted text."""
    cleaned = _content_to_text(content).strip()
    if not cleaned:
        return True
    # Pattern: "Full clause text as per pages X-Y." or similar AI placeholders
    if re.match(r'(?i)full\s+.{0,40}text\s+as\s+per\s+', cleaned):
        return True
    if re.match(r'(?i)^(see|refer\s+to)\s+(pages?|section|document)', cleaned):
        return True
    # Explicit truncation placeholder returned by model when content is too long
    if re.match(r'(?i)^text\s+too\s+long', cleaned):
        return True
    # Inline continuation placeholder "[...text continues...]" anywhere in content
    # (model ran out of completion tokens and used a bracket-enclosed ellipsis)
    if re.search(r'\[\.{2,}[^\]]{0,300}\]', cleaned, re.IGNORECASE):
        return True
    # Very short content for multi-page sections (< 200 chars for 2+ pages)
    page_span = max(1, (end_page or 0) - (start_page or 0) + 1)
    if len(cleaned) < 200 and page_span >= 2:
        return True
    # For sections spanning 10+ pages, < 300 chars/page suggests significant truncation
    if page_span >= 10 and len(cleaned) < page_span * 300:
        return True
    return False


def _extract_pages_text(
    pdf_path: Path,
    start_page: int,
    end_page: int,
    footer_height: int = 80,
) -> str:
    """Extract full text from a page range using pdfplumber (simple, no heading detection)."""
    parts: list[str] = []
    with pdfplumber.open(str(pdf_path)) as pdf:
        total_pages = len(pdf.pages)
        s = max(1, start_page)
        e = min(end_page, total_pages)
        for pnum in range(s, e + 1):
            page = pdf.pages[pnum - 1]
            body = page.within_bbox((0, 0, page.width, page.height - footer_height))
            text = body.extract_text() or ""
            if text.strip():
                parts.append(text.strip())
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Structured wording extraction — font-size-based heading hierarchy
# ---------------------------------------------------------------------------
def _extract_all_bold_headings_with_sizes(
    pdf_path: Path,
    start_page: int,
    end_page: int,
    footer_height: int = 80,
    y_tolerance: int = 2,
    max_heading_length: int = 120,
) -> list[dict]:
    """
    Extract ALL bold heading lines with font size info (not just uppercase).
    Returns list of {page, text, font_size} sorted by appearance order.
    """
    results: list[dict] = []
    with pdfplumber.open(str(pdf_path)) as pdf:
        total_pages = len(pdf.pages)
        s = max(1, start_page)
        e = min(end_page, total_pages)

        for pnum in range(s, e + 1):
            page = pdf.pages[pnum - 1]
            body = page.within_bbox((0, 0, page.width, page.height - footer_height))
            chars = body.chars

            lines: dict[float, list] = defaultdict(list)
            for ch in chars:
                y_center = (ch["top"] + ch["bottom"]) / 2
                y_key = round(y_center / y_tolerance) * y_tolerance
                lines[y_key].append(ch)

            for y_key in sorted(lines.keys()):
                line_chars = sorted(lines[y_key], key=lambda c: c["x0"])

                # Handle two-column layout: split at large x-gap (>15pt)
                # so left-margin heading labels are checked independently
                heading_chars = line_chars
                for ci in range(1, len(line_chars)):
                    gap = line_chars[ci]["x0"] - line_chars[ci - 1].get(
                        "x1", line_chars[ci - 1]["x0"] + 5
                    )
                    if gap > 15:
                        heading_chars = line_chars[:ci]
                        break

                text = "".join(c["text"] for c in heading_chars).strip()

                if not text or len(text) < 3 or len(text) > max_heading_length:
                    continue
                # Skip numbered/lettered list items, bullets
                if re.match(r'^(\d+\.?\s|[a-z]\.?\s|[•–\-])', text):
                    continue
                # Skip sentence fragments ending with period (not headings)
                if text.rstrip().endswith('.'):
                    continue

                # Must contain at least some letters
                letter_chars = [c for c in heading_chars if c["text"].isalpha()]
                if not letter_chars:
                    continue

                # ALL letter characters must be bold
                if any(not _is_bold_font(c.get("fontname", "")) for c in letter_chars):
                    continue

                sizes = [c["size"] for c in letter_chars]
                avg_size = round(sum(sizes) / len(sizes), 1)

                results.append({
                    "page": pnum,
                    "text": text,
                    "font_size": avg_size,
                    "y": y_key,
                    "y_top": min(c["top"] for c in heading_chars),
                    "y_bottom": max(c["bottom"] for c in heading_chars),
                    "x1": max(c.get("x1", c["x0"] + 5) for c in heading_chars),
                })

    return results


def _merge_multiline_headings(
    headings: list[dict],
    y_gap_threshold: float = 35.0,
) -> list[dict]:
    """
    Merge consecutive bold lines that are part of the same wrapped heading.

    Heuristic: merge when on the same page, same font size, vertically adjacent
    (y gap < threshold), and the first line doesn't end with sentence-ending punctuation.
    """
    if not headings:
        return headings

    _CONTINUATION_WORDS = frozenset({
        "and", "or", "of", "to", "the", "a", "an", "in", "at", "by",
        "for", "on", "as", "with", "under", "not", "its", "is", "–", "-", "—",
    })

    merged: list[dict] = [headings[0].copy()]
    for h in headings[1:]:
        prev = merged[-1]
        y_gap = h["y"] - prev["y"]
        same_page = h["page"] == prev["page"]
        same_size = abs(h["font_size"] - prev["font_size"]) <= 0.5

        if not (same_page and same_size and 0 < y_gap < y_gap_threshold):
            merged.append(h.copy())
            continue

        # Smart continuation check: merge only if the previous line clearly
        # continues (ends with a conjunction/preposition or next starts lowercase)
        last_word = prev["text"].rstrip().split()[-1].lower() if prev["text"].strip() else ""
        next_first = h["text"].strip()[0] if h["text"].strip() else ""
        is_continuation = (
            not prev["text"].rstrip().endswith((".", ";", ":"))
            and (last_word in _CONTINUATION_WORDS or next_first.islower())
        )

        if is_continuation:
            prev["text"] = prev["text"].rstrip() + " " + h["text"]
            prev["y"] = h["y"]  # track last fragment's y for gap calculation
            prev["y_bottom"] = h.get("y_bottom", h["y"])
            prev["x1"] = max(prev.get("x1", 0), h.get("x1", 0))
        else:
            merged.append(h.copy())

    return merged


def _build_structured_wording(
    pdf_path: Path,
    start_page: int,
    end_page: int,
    footer_height: int = 80,
) -> dict | None:
    """
    Build hierarchically structured content from a multi-page policy wording.
    Uses font-size to determine heading hierarchy levels, then builds a nested dict.

    Returns:
        dict like {
            "Section 1 – your own losses": {
                "What is covered": {
                    "Malicious attack at any insured location": "body text...",
                },
                "Special conditions": { ... }
            }
        }
        or None if no usable headings found.
    """
    logger.info("  Structured wording extraction: pages %d–%d", start_page, end_page)

    # Step 1 — get all bold headings with font sizes
    raw_headings = _extract_all_bold_headings_with_sizes(
        pdf_path, start_page, end_page, footer_height
    )
    if not raw_headings:
        logger.warning("  No bold headings found for structured extraction")
        return None

    logger.info("  Found %d raw bold headings", len(raw_headings))

    # Step 1b — merge multi-line headings (e.g. "Section 1 – your\nown losses")
    raw_headings = _merge_multiline_headings(raw_headings)
    logger.info("  After merging multi-line headings: %d", len(raw_headings))

    # Step 2 — detect repeated page headers (appear on many pages)
    text_pages: dict[str, set[int]] = defaultdict(set)
    for h in raw_headings:
        text_pages[h["text"]].add(h["page"])

    total_pages = end_page - start_page + 1
    threshold = max(3, int(total_pages * 0.25))
    page_header_texts: set[str] = {
        text for text, pages in text_pages.items()
        if len(pages) >= threshold
    }
    if page_header_texts:
        logger.info("  Detected %d page-level headers to exclude: %s",
                     len(page_header_texts), sorted(page_header_texts))

    # Step 3 — filter out page headers, dates, reference codes
    headings = [
        h for h in raw_headings
        if h["text"] not in page_header_texts
        and not _is_date_only_text(h["text"])
        and not re.match(r'^(WD-|LMP\d|LSW\d|LMA\d|NMA\d)', h["text"])
    ]
    # De-duplicate (same text on same page)
    seen: set[tuple[int, str]] = set()
    unique: list[dict] = []
    for h in headings:
        key = (h["page"], h["text"])
        if key not in seen:
            seen.add(key)
            unique.append(h)
    headings = unique

    if not headings:
        logger.warning("  No headings left after filtering")
        return None

    logger.info("  %d headings after filtering", len(headings))

    # Step 4 — classify heading levels by font size (larger = higher level)
    font_sizes = sorted(set(h["font_size"] for h in headings), reverse=True)
    # Cluster sizes within 0.5pt into the same level
    level_sizes: list[float] = []
    for s in font_sizes:
        if not level_sizes or abs(s - level_sizes[-1]) > 0.5:
            level_sizes.append(s)

    def _level_of(size: float) -> int:
        for i, ls in enumerate(level_sizes):
            if abs(size - ls) <= 0.5:
                return i
        return len(level_sizes)

    for h in headings:
        h["level"] = _level_of(h["font_size"])

    # Step 4b — promote major section headings to a higher level
    # "Section 1 – ...", "Section 2 – ..." (but not sub-sections like "Section 2A")
    # and standalone major sections are structurally above other same-size headings
    _MAJOR_STANDALONE = {
        "Exclusions", "Claims conditions", "General conditions", "General definitions",
    }
    has_promotion = False
    for h in headings:
        if h["level"] == 0 and (
            re.match(r'^Section \d+ –', h["text"])
            or h["text"] in _MAJOR_STANDALONE
        ):
            h["level"] = -1
            has_promotion = True
    if has_promotion:
        # Normalize so minimum level is 0
        for h in headings:
            h["level"] += 1

    logger.info("  Heading levels: %s",
                {f"L{i} ({sz}pt)": sum(1 for h in headings if h["level"] == i)
                 for i, sz in enumerate(level_sizes)})

    # Step 5+6 — extract body text between headings using position-based crops
    #   (replaces string-search approach which fails for merged multi-line headings
    #    because extract_text() interleaves left/right column text)
    y_tolerance = 2
    entries: list[dict] = []
    with pdfplumber.open(str(pdf_path)) as pdf:
        for i, h in enumerate(headings):
            next_h = headings[i + 1] if i + 1 < len(headings) else None
            body_parts: list[str] = []
            h_page = h["page"]
            h_y_top = h.get("y_top", h["y"])
            h_y_bottom = h.get("y_bottom", h["y"] + 12)
            h_x1 = h.get("x1", 170)

            page = pdf.pages[h_page - 1]
            body_area = page.within_bbox((0, 0, page.width, page.height - footer_height))

            # Part A: extract text within the heading's y-range
            # For heading lines (bold chars in left column): take right-column text only
            # For non-heading lines within the y-range: take all text
            heading_y_chars = [
                c for c in body_area.chars
                if h_y_top - 2 <= (c["top"] + c["bottom"]) / 2 <= h_y_bottom + 2
            ]
            if heading_y_chars:
                hy_lines: dict[float, list] = defaultdict(list)
                for c in heading_y_chars:
                    y_key = round(((c["top"] + c["bottom"]) / 2) / y_tolerance) * y_tolerance
                    hy_lines[y_key].append(c)
                for yk in sorted(hy_lines):
                    lc = sorted(hy_lines[yk], key=lambda cc: cc["x0"])
                    has_heading_bold = any(
                        _is_bold_font(cc.get("fontname", ""))
                        and cc["x0"] < h_x1 + 10
                        and cc["text"].isalpha()
                        for cc in lc
                    )
                    if has_heading_bold:
                        # Heading line: only take right-column text
                        right = [cc for cc in lc if cc["x0"] > h_x1 + 10]
                        if right:
                            text = "".join(cc["text"] for cc in right).strip()
                            if text:
                                body_parts.append(text)
                    else:
                        # Non-heading line: take all text
                        text = "".join(cc["text"] for cc in lc).strip()
                        if text:
                            body_parts.append(text)

            # Part B: text below heading on same page
            if next_h and h_page == next_h["page"]:
                y_end = next_h.get("y_top", next_h["y"]) - 2
            else:
                y_end = page.height - footer_height

            if h_y_bottom + 2 < y_end:
                try:
                    region = page.within_bbox((0, h_y_bottom + 2, page.width, y_end))
                    text = region.extract_text() or ""
                    if text.strip():
                        body_parts.append(text.strip())
                except Exception:
                    pass

            # Part C+D: intermediate pages and top of next heading's page
            if next_h:
                next_h_page = next_h["page"]
                if next_h_page > h_page:
                    for p in range(h_page + 1, next_h_page):
                        if 1 <= p <= len(pdf.pages):
                            pg = pdf.pages[p - 1]
                            try:
                                region = pg.within_bbox(
                                    (0, 0, pg.width, pg.height - footer_height)
                                )
                                text = region.extract_text() or ""
                                if text.strip():
                                    body_parts.append(text.strip())
                            except Exception:
                                pass
                    pg = pdf.pages[next_h_page - 1]
                    next_h_y_top = next_h.get("y_top", next_h["y"])
                    if next_h_y_top > 5:
                        try:
                            region = pg.within_bbox(
                                (0, 0, pg.width, next_h_y_top - 2)
                            )
                            text = region.extract_text() or ""
                            if text.strip():
                                body_parts.append(text.strip())
                        except Exception:
                            pass
            else:
                # Last heading: extract to end of section
                for p in range(h_page + 1, end_page + 1):
                    if 1 <= p <= len(pdf.pages):
                        pg = pdf.pages[p - 1]
                        try:
                            region = pg.within_bbox(
                                (0, 0, pg.width, pg.height - footer_height)
                            )
                            text = region.extract_text() or ""
                            if text.strip():
                                body_parts.append(text.strip())
                        except Exception:
                            pass

            body_text = "\n".join(body_parts)
            # Clean page headers out of body text
            for ph in page_header_texts:
                body_text = body_text.replace(ph, "")
            body_text = re.sub(r'WD-[A-Z]+-[A-Z]+\(\d+\)\s*\d{2}/\d{2}', '', body_text)
            body_text = re.sub(r'\n{3,}', '\n\n', body_text).strip()

            entries.append({
                "level": h["level"],
                "name": h["text"],
                "body_text": body_text,
                "page": h["page"],
            })

    if not entries:
        logger.warning("  No entries built for structured wording")
        return None

    # Step 7 — build hierarchical tree from flat heading list
    def _tree(items: list[dict], start: int, end: int) -> dict:
        result: dict = {}
        i = start
        while i < end:
            entry = items[i]
            level = entry["level"]
            name = entry["name"]

            # Collect children: entries with deeper level until next same-or-higher
            j = i + 1
            while j < end and items[j]["level"] > level:
                j += 1

            if j > i + 1:
                # Has sub-headings → recurse
                child_dict = _tree(items, i + 1, j)
                if entry["body_text"].strip():
                    child_dict = {"_intro": entry["body_text"], **child_dict}
                result[name] = child_dict
            else:
                # Leaf node → body text only
                result[name] = entry["body_text"]

            i = j
        return result

    tree = _tree(entries, 0, len(entries))

    logger.info("  Structured wording: %d top-level keys, %d total entries",
                len(tree), len(entries))
    return tree


def _enrich_long_nested_sections(
    pdf_path: Path,
    nested_sections: list[dict],
    parent_start_page: Optional[int] = None,
    parent_end_page: Optional[int] = None,
) -> list[dict]:
    """
    For each nested section, check if the AI returned stub/placeholder content.
    If so, replace with actual text extracted via pdfplumber.

    Strategy per section:
    - Detect stub content (short placeholders like "Full clause text as per pages X-Y.")
    - For sections spanning > 5 pages: use heading-based extraction for structure
    - For smaller sections or when heading-based returns nothing: extract full page text
    - Recurse into children

    Returns the (possibly enriched) nested_sections list.
    """
    if not nested_sections:
        return nested_sections

    for ns in nested_sections:
        sp = ns.get("start_page")
        ep = ns.get("end_page")
        content = ns.get("content", "")
        content_text = _content_to_text(content)

        if sp and ep and _is_stub_content(content, sp, ep):
            logger.info(
                "  Nested '%s' (pp %d–%d) has stub content (%d chars) — extracting with pdfplumber",
                ns.get("name", "?"), sp, ep, len(content_text),
            )

            page_span = ep - sp + 1
            enriched = False

            # For larger sections, try structured hierarchical extraction first
            if page_span > 5:
                structured = _build_structured_wording(pdf_path, sp, ep)
                if isinstance(structured, dict) and structured:
                    ns["content"] = structured
                    logger.info(
                        "  Structured wording: %d top-level keys for '%s'",
                        len(structured), ns.get("name", "?"),
                    )
                    enriched = True

            if not enriched:
                # Fall back to flat extraction
                extracted = ""
                if page_span > 5:
                    extracted = _extract_long_section_content(pdf_path, sp, ep)
                if not extracted:
                    extracted = _extract_pages_text(pdf_path, sp, ep)
                if extracted:
                    ns["content"] = extracted
                    logger.info(
                        "  Extracted %d chars for '%s'", len(extracted), ns.get("name", "?"),
                    )

        # Recurse into children
        children = ns.get("nested_sections")
        if children:
            ns["nested_sections"] = _enrich_long_nested_sections(
                pdf_path, children,
                parent_start_page=ns.get("start_page"),
                parent_end_page=ns.get("end_page"),
            )

    return nested_sections


# ---------------------------------------------------------------------------
# Table column alignment post-processing
# ---------------------------------------------------------------------------
_PCT_RE = re.compile(r"^\d[\d,.]*\s*%$")
_MONEY_RE = re.compile(r"^[\d,.]+$")


def _fix_table_column_alignment(tables: list[dict]) -> list[dict]:
    """
    Detect and fix common column-shift errors in AI-extracted tables.

    The AI sometimes shifts values left in the totals row (and occasionally
    data rows) when cells are visually empty. This function detects the shift
    by checking value types against column semantics and corrects it.
    """
    for table in tables:
        columns = table.get("columns", [])
        if not columns:
            continue

        # Build column index lookup
        col_idx = {name: i for i, name in enumerate(columns)}

        # --- Fix totals row ---
        totals = table.get("totals")
        if totals and isinstance(totals, dict):
            totals = _fix_row_shift(totals, columns, col_idx)
            table["totals"] = totals

        # --- Fix data rows ---
        rows = table.get("rows", [])
        for ri, row in enumerate(rows):
            if isinstance(row, dict):
                rows[ri] = _fix_row_shift(row, columns, col_idx)

    return tables


def _fix_row_shift(row: dict, columns: list[str], col_idx: dict) -> dict:
    """
    Fix a single row if columns are shifted. Detects shift by checking if
    percentage values are in monetary columns or vice versa.
    """
    # Find key columns by partial name match
    pct_cols = [c for c in columns if "percentage" in c.lower()]
    money_cols = [c for c in columns if c.lower() in ("premium", "tax base")]
    rate_col = [c for c in columns if c.lower() == "tax rate"]

    # Check for shift: a monetary column holding a percentage value
    shift_detected = False
    for mc in money_cols:
        val = row.get(mc)
        if val and isinstance(val, str) and _PCT_RE.match(val.strip()):
            shift_detected = True
            break

    # Or: a percentage column holding a monetary value
    if not shift_detected:
        for pc in pct_cols:
            val = row.get(pc)
            if val and isinstance(val, str) and _MONEY_RE.match(val.strip()) and "%" not in val:
                shift_detected = True
                break

    if not shift_detected:
        return row

    # Determine shift: try shifting from each starting column onward
    vals = [row.get(c) for c in columns]
    best_score = _alignment_score(vals, columns)
    best_result = None

    # Try partial shifts: keep columns 0..start_col-1 in place,
    # shift columns start_col onward right by `shift` positions
    for start_col in range(0, min(4, len(columns))):
        for shift in (1, 2, 3):
            candidate = list(vals)
            tail = candidate[start_col:]
            shifted_tail = [None] * shift + tail[:len(tail) - shift]
            candidate[start_col:] = shifted_tail
            score = _alignment_score(candidate, columns)
            if score > best_score:
                best_score = score
                best_result = (start_col, shift, candidate)

    if best_result:
        start_col, shift, shifted_vals = best_result
        new_row = {}
        for i, col in enumerate(columns):
            new_row[col] = shifted_vals[i]
        logger.info("  Table fix: shifted cols %d+ right by %d (row: %s...)",
                     start_col, shift, str(row.get(columns[0], ""))[:30])
        return new_row

    return row


def _alignment_score(vals: list, columns: list[str]) -> int:
    """Score how well values align with column types. Higher is better."""
    score = 0
    for i, col in enumerate(columns):
        val = vals[i] if i < len(vals) else None
        col_lower = col.lower()

        # First column (Type of Tax) — strongly penalise null
        if i == 0 and "type" in col_lower:
            if val is None:
                score -= 5
            elif isinstance(val, str) and val.strip():
                score += 3
            continue

        if val is None:
            continue
        val_str = str(val).strip()
        if not val_str:
            continue

        is_pct = _PCT_RE.match(val_str) is not None
        is_money = _MONEY_RE.match(val_str) is not None and "%" not in val_str

        # Percentage columns should have percentage values
        if "percentage" in col_lower or col_lower == "tax rate":
            if is_pct:
                score += 2
            elif is_money:
                score -= 2

        # Monetary columns should have monetary values
        elif col_lower in ("premium", "tax base") or "paid by" in col_lower:
            if is_money:
                score += 2
            elif is_pct:
                score -= 2

        # "Registered" should have Yes/No
        elif col_lower == "registered":
            if val_str.lower() in ("yes", "no"):
                score += 3
            elif "#" in val_str:
                score -= 3

        # "Subclass" should not have Yes/No or ########
        elif col_lower == "subclass":
            if val_str.lower() in ("yes", "no"):
                score -= 3
            elif "#" in val_str:
                score -= 3

        # "Total Allocation" can have ########
        elif "total allocation" in col_lower and "percentage" not in col_lower:
            if "#" in val_str:
                score += 2
            elif is_pct:
                score -= 2

    return score


# ---------------------------------------------------------------------------
# Section extraction — single AI call per section
# ---------------------------------------------------------------------------
async def extract_section(
    pdf_path: Path,
    boundary: SectionBoundary,
    pages_b64: list[str],
    tracker: TokenTracker | None = None,
) -> dict[str, Any]:
    """
    Extract content from a single section using one AI API call (async).
    Injects raw text as ground truth into the prompt.

    Returns:
        Section result dict with keys: section_name, labels, nested_sections,
        raw_extracted, validation_flags
    """
    section_name = boundary.canonical_name
    start_page = boundary.start_page
    end_page = boundary.end_page

    call_label = f"Section-[{section_name}]-pp{start_page}-{end_page}"
    logger.info("  Extracting '%s' (pages %d–%d)", section_name, start_page, end_page)
    section_start_time = time.perf_counter()

    # Step A — Extract raw text (zero cost, ground truth)
    raw_text = extract_raw_text_for_pages(pdf_path, start_page, end_page)
    logger.info("  Raw text: %d chars", len(raw_text))

    # Step B — Load section-specific prompt and inject variables
    prompt_template = _load_section_prompt(section_name)
    prompt = (
        prompt_template
        .replace("{start_page}", str(start_page))
        .replace("{end_page}", str(end_page))
        .replace("{raw_text}", raw_text)
    )

    # Step C — Get page images for this section
    page_images = get_page_images_for_range(pages_b64, start_page, end_page)
    if not page_images:
        logger.warning("  No page images for '%s' — skipping.", section_name)
        return _empty_section_result(section_name, start_page, end_page)

    # Step D — Call AI (chunked if images exceed API limit)
    try:
        if len(page_images) > API_MAX_IMAGES:
            # Split into 2 overlapping batches so labels spanning the boundary
            # are visible to both batches.  Each batch stays ≤ API_MAX_IMAGES.
            mid = len(page_images) // 2
            overlap = min(BATCH_OVERLAP_PAGES, API_MAX_IMAGES - mid)

            batch1_images = page_images[:mid + overlap]
            batch2_images = page_images[mid - overlap:]

            # Ensure neither batch exceeds the limit
            batch1_images = batch1_images[:API_MAX_IMAGES]
            batch2_images = batch2_images[:API_MAX_IMAGES]

            # Page numbers for logging (1-indexed inclusive)
            batch1_end_page = start_page + len(batch1_images) - 1
            batch2_start_page = start_page + (mid - overlap)

            logger.info(
                "  [%s] %d images exceeds limit of %d — splitting into 2 overlapping "
                "batches (overlap=%d): pp%d-%d (%d imgs) + pp%d-%d (%d imgs)",
                section_name, len(page_images), API_MAX_IMAGES, overlap,
                start_page, batch1_end_page, len(batch1_images),
                batch2_start_page, end_page, len(batch2_images),
            )

            # Batch 1
            label1 = f"{call_label}-batch1-pp{start_page}-{batch1_end_page}"
            raw1, usage1 = await call_ai_api(
                prompt=prompt,
                page_images_b64=batch1_images,
                max_tokens=SECTION_MAX_TOKENS,
                call_label=label1,
                tracker=tracker,
            )
            logger.info(
                "  [%s] batch 1 tokens — prompt: %d, completion: %d",
                section_name, usage1["prompt_tokens"], usage1["completion_tokens"],
            )
            parsed1 = parse_json_response(raw1, call_label=label1)

            # Check if batch 1 already captured all label pages.
            # If wording_start_page is found well within batch 1, all labels
            # are in batch 1 — skip batch 2 to avoid wording headings being
            # misclassified as labels.
            wsp1 = parsed1.get("wording_start_page")
            skip_batch2 = (
                wsp1 is not None
                and wsp1 < batch1_end_page - overlap
            )

            if skip_batch2:
                logger.info(
                    "  [%s] wording starts at page %d (well within batch 1 pp%d-%d) "
                    "— all labels captured, skipping batch 2",
                    section_name, wsp1, start_page, batch1_end_page,
                )
                parsed = parsed1
            else:
                # Batch 2 — needed because labels may extend past batch 1
                label2 = f"{call_label}-batch2-pp{batch2_start_page}-{end_page}"
                raw2, usage2 = await call_ai_api(
                    prompt=prompt,
                    page_images_b64=batch2_images,
                    max_tokens=SECTION_MAX_TOKENS,
                    call_label=label2,
                    tracker=tracker,
                )
                logger.info(
                    "  [%s] batch 2 tokens — prompt: %d, completion: %d",
                    section_name, usage2["prompt_tokens"], usage2["completion_tokens"],
                )
                parsed2 = parse_json_response(raw2, call_label=label2)

                # Merge labels — for duplicate keys, keep the longer value
                labels1 = parsed1.get("labels", {})
                labels2 = parsed2.get("labels", {})
                merged_labels: dict[str, Any] = {}
                for key in set(labels1) | set(labels2):
                    val1 = labels1.get(key)
                    val2 = labels2.get(key)
                    if key in labels1 and key in labels2:
                        # Both batches extracted the same label — keep longer value
                        len1 = len(str(val1)) if val1 else 0
                        len2 = len(str(val2)) if val2 else 0
                        merged_labels[key] = val2 if len2 >= len1 else val1
                    elif key in labels2:
                        merged_labels[key] = val2
                    else:
                        merged_labels[key] = val1

                merged_nested = parsed1.get("nested_sections", []) + parsed2.get("nested_sections", [])
                merged_underwriters = parsed1.get("underwriters", []) + parsed2.get("underwriters", [])
                merged_tables = parsed1.get("tables", []) + parsed2.get("tables", [])
                # Preserve wording_start_page from whichever batch found it
                wsp = parsed1.get("wording_start_page") or parsed2.get("wording_start_page")

                parsed = {
                    "section": parsed1.get("section", section_name),
                    "labels": merged_labels,
                    "nested_sections": merged_nested,
                    "underwriters": merged_underwriters,
                    "tables": merged_tables,
                }
                if wsp is not None:
                    parsed["wording_start_page"] = wsp

                logger.info(
                    "  [%s] merged — %d labels (%d from batch1, %d from batch2, %d overlap), "
                    "%d nested_sections",
                    section_name, len(merged_labels), len(labels1), len(labels2),
                    len(set(labels1) & set(labels2)), len(merged_nested),
                )
        else:
            raw_response, usage = await call_ai_api(
                prompt=prompt,
                page_images_b64=page_images,
                max_tokens=SECTION_MAX_TOKENS,
                call_label=call_label,
                tracker=tracker,
            )
            logger.info(
                "  [%s] tokens — prompt: %d, completion: %d",
                section_name, usage["prompt_tokens"], usage["completion_tokens"],
            )
            parsed = parse_json_response(raw_response, call_label=call_label)

    except Exception as exc:
        logger.error("  [%s] extraction failed: %s", section_name, exc)
        return _empty_section_result(section_name, start_page, end_page, error=str(exc))

    # Step E-pre — Filter phantom labels (null values whose label doesn't exist in raw text)
    raw_labels = parsed.get("labels", {})
    labels = _filter_phantom_labels(raw_labels, raw_text)

    # Step E — Validate extracted values against raw text
    nested_sections = parsed.get("nested_sections", [])
    tables = parsed.get("tables", [])
    validation_flags: list[dict] = []

    validated_labels: dict[str, Any] = {}
    for label_name, value in labels.items():
        # Skip internal note keys from prompt examples
        if label_name.startswith("_"):
            continue
        confidence = validate_value_against_raw_text(value, raw_text, label_name)
        validated_labels[label_name] = {
            "value": value,
            "confidence": confidence,
        }
        if confidence == "UNVERIFIED":
            validation_flags.append({
                "label": label_name,
                "section": section_name,
                "page": start_page,
                "status": "UNVERIFIED",
                "extracted_value": str(value)[:200],
                "note": "Extracted value not found in raw PDF text — possible hallucination",
            })
            logger.warning(
                "  ⚠️  UNVERIFIED: [%s] '%s' — value not in raw text",
                section_name, label_name,
            )
        elif confidence == "NULL":
            logger.debug("  NULL: [%s] '%s'", section_name, label_name)
        else:
            logger.debug("  ✅ VERIFIED: [%s] '%s'", section_name, label_name)

    logger.info(
        "  [%s] — %d labels extracted: %d verified, %d unverified, %d null",
        section_name,
        len(validated_labels),
        sum(1 for v in validated_labels.values() if v["confidence"] == "VERIFIED"),
        sum(1 for v in validated_labels.values() if v["confidence"] == "UNVERIFIED"),
        sum(1 for v in validated_labels.values() if v["confidence"] == "NULL"),
    )

    if tables:
        logger.info("  [%s] — %d table(s) extracted", section_name, len(tables))
        tables = _fix_table_column_alignment(tables)

    # Step F-pre — For RISK DETAILS: call wording extraction function
    if section_name == "RISK DETAILS":
        wording_start = parsed.get("wording_start_page")

        # Validate AI's wording_start_page — fallback to font analysis if unreliable
        if (
            not wording_start
            or not isinstance(wording_start, int)
            or wording_start < start_page
            or wording_start >= end_page
        ):
            detected = _detect_wording_start(pdf_path, start_page, end_page)
            if detected:
                logger.info(
                    "  AI wording_start_page=%s unreliable — font analysis detected page %d",
                    wording_start, detected,
                )
                wording_start = detected

        if wording_start and isinstance(wording_start, int):
            logger.info(
                "  Wording pages detected at page %d — calling extract_wording_sections()",
                wording_start,
            )
            wording_result = extract_wording_sections(
                pdf_path=pdf_path,
                start_page=wording_start,
                end_page=end_page,
            )
            nested_sections = [wording_result]
        else:
            logger.info("  No wording_start_page found — no wording sections to extract")
            nested_sections = []

    # Step F — Enrich long nested sections with pdfplumber extraction
    nested_sections = _enrich_long_nested_sections(
        pdf_path, nested_sections,
        parent_start_page=start_page, parent_end_page=end_page,
    )

    section_elapsed = time.perf_counter() - section_start_time
    logger.info("  [%s] — completed in %.1fs", section_name, section_elapsed)

    return {
        "section_name": section_name,
        "start_page": start_page,
        "end_page": end_page,
        "status": "found",
        "validated_labels": validated_labels,
        "nested_sections": nested_sections,
        "validation_flags": validation_flags,
        "underwriters": parsed.get("underwriters", []),
        "tables": tables,
    }


def _empty_section_result(
    section_name: str,
    start_page: Optional[int],
    end_page: Optional[int],
    error: str = "",
) -> dict[str, Any]:
    return {
        "section_name": section_name,
        "start_page": start_page,
        "end_page": end_page,
        "status": "error" if error else "empty",
        "validated_labels": {},
        "nested_sections": [],
        "validation_flags": [],
        "underwriters": [],
        "tables": [],
        "error": error,
    }


# ---------------------------------------------------------------------------
# Final JSON assembly
# ---------------------------------------------------------------------------
def assemble_final_json(
    source_file: str,
    total_pages: int,
    section_results: list[dict],
    top_tier_boundaries: list[SectionBoundary],
) -> dict:
    """
    Assemble 8 section JSONs into the final document JSON.

    key_fields — all labels across document, flat, with confidence flag
    sections   — full section tree
    validation_report — all unverified flags for human review
    """
    key_fields: list[dict] = []
    sections_output: list[dict] = []
    all_validation_flags: list[dict] = []

    for result in section_results:
        section_name = result["section_name"]
        start_page = result["start_page"]
        end_page = result["end_page"]
        status = result["status"]
        validated_labels = result.get("validated_labels", {})
        nested_sections = result.get("nested_sections", [])
        validation_flags = result.get("validation_flags", [])
        underwriters = result.get("underwriters", [])
        tables = result.get("tables", [])

        all_validation_flags.extend(validation_flags)

        # Build flat key_fields from this section's labels
        for label_name, label_data in validated_labels.items():
            # Skip internal note keys injected by prompt examples
            if label_name.startswith("_"):
                continue
            value = label_data.get("value")
            confidence = label_data.get("confidence", "UNKNOWN")
            # Determine page — use start_page as best estimate
            # (we don't do per-label page tracking in v4 for simplicity)
            key_fields.append({
                "label": label_name,
                "value": value,
                "page": start_page,
                "section": section_name,
                "confidence": confidence,
            })

        # Build section content object (labels as flat key->value)
        # Strip internal _note keys injected by prompt examples
        section_content: dict[str, Any] = {
            label_name: label_data.get("value")
            for label_name, label_data in validated_labels.items()
            if not label_name.startswith("_")
        }

        # Add underwriters to content if present
        if underwriters:
            section_content["_underwriters"] = underwriters

        section_entry: dict[str, Any] = {
            "name": section_name,
            "start_page": start_page,
            "end_page": end_page,
            "status": status,
            "content": section_content,
            "nested_sections": nested_sections,
            "tables": tables,
        }
        if result.get("error"):
            section_entry["error"] = result["error"]

        sections_output.append(section_entry)

    # Add not_found sections from boundaries
    found_names = {r["section_name"] for r in section_results}
    for boundary in top_tier_boundaries:
        if boundary.canonical_name not in found_names and boundary.status == "not_found":
            sections_output.append({
                "name": boundary.canonical_name,
                "start_page": None,
                "end_page": None,
                "status": "not_found",
                "content": {},
                "nested_sections": [],
                "tables": [],
            })

    # Validation summary
    total_labels = len(key_fields)
    verified = sum(1 for f in key_fields if f["confidence"] == "VERIFIED")
    unverified = sum(1 for f in key_fields if f["confidence"] == "UNVERIFIED")
    null_values = sum(1 for f in key_fields if f["confidence"] == "NULL")
    skipped = sum(1 for f in key_fields if f["confidence"] == "SKIPPED")

    return {
        "document": {
            "source_file": source_file,
            "extracted_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "total_pages_processed": total_pages,
            "extraction_model": AZURE_AI_MODEL_NAME,
            "extraction_version": "4.0",
            "validation_summary": {
                "total_labels": total_labels,
                "verified": verified,
                "unverified": unverified,
                "null_values": null_values,
                "skipped_nested": skipped,
                "flagged_for_review": len(all_validation_flags),
            },
        },
        "key_fields": key_fields,
        "sections": sections_output,
        "validation_report": all_validation_flags,
    }


# ---------------------------------------------------------------------------
# Step 6 — Post-JSON Analysis (per-section, parallel)
# ---------------------------------------------------------------------------
def _has_consecutive_empty_keys(d: dict) -> bool:
    """Detect potential split-key pattern: two or more consecutive null/empty values."""
    if not isinstance(d, dict):
        return False
    prev_empty = False
    for v in d.values():
        is_empty = v is None or v == "" or v == {}
        if is_empty and prev_empty:
            return True
        prev_empty = is_empty
    return False


def _section_needs_post_analysis(section: dict) -> bool:
    """Check if a section has nulls, empties, or potential split keys worth fixing."""
    if section.get("status") == "not_found":
        return False
    content = section.get("content", {})
    if not content:
        return False
    # Check for nulls, empty strings, or empty dicts in content values
    for v in content.values():
        if v is None or v == "" or v == {}:
            return True
    # Check nested_sections content too
    for ns in section.get("nested_sections", []):
        ns_content = ns.get("content")
        if isinstance(ns_content, dict):
            for v in ns_content.values():
                if v is None or v == "" or v == {}:
                    return True
    # Heuristic: detect split-key pattern (consecutive empty values) without AI
    if _has_consecutive_empty_keys(content):
        return True
    for ns in section.get("nested_sections", []):
        ns_content = ns.get("content")
        if _has_consecutive_empty_keys(ns_content):
            return True
    return False


UNCHANGED_SENTINEL = "__UNCHANGED__"

# When a section's JSON payload exceeds this many characters, split into
# content-only + per-nested-section chunks processed in parallel.
POST_ANALYSIS_CHUNK_THRESHOLD: int = 15_000


def _collect_all_values(d: dict, out: dict | None = None) -> dict:
    """Collect key→value from *d* and all nested dicts (first occurrence wins).

    Used as a fallback lookup when the AI merges split keys into a new key
    that doesn't exist in the original — the child ``__UNCHANGED__`` values
    can still be restored from the flat map of all original values.
    """
    if out is None:
        out = {}
    for k, v in d.items():
        if k not in out:
            out[k] = v
        if isinstance(v, dict):
            _collect_all_values(v, out)
    return out


def _restore_unchanged_values(corrected: dict, original: dict) -> None:
    """Recursively replace __UNCHANGED__ sentinels with original values."""
    fallback = _collect_all_values(original)
    _do_restore_unchanged(corrected, original, fallback)


def _do_restore_unchanged(corrected: dict, original: dict, fallback: dict) -> None:
    """Inner recursive restore with a flat fallback lookup."""
    for key in list(corrected.keys()):
        val = corrected[key]
        if val == UNCHANGED_SENTINEL:
            if key in original:
                corrected[key] = original[key]
            elif key in fallback:
                corrected[key] = fallback[key]
        elif isinstance(val, dict):
            orig_val = original.get(key)
            if isinstance(orig_val, dict):
                _do_restore_unchanged(val, orig_val, fallback)
            else:
                # Key is new (e.g. merged from split keys) — still recurse with fallback
                _do_restore_unchanged(val, {}, fallback)


def _restore_ns_tree(corrected_ns_list: list, orig_ns_list: list) -> None:
    """Recursively restore __UNCHANGED__ sentinels in a tree of nested sections."""
    orig_by_name = {ns.get("name"): ns for ns in orig_ns_list if isinstance(ns, dict)}
    for ns in corrected_ns_list:
        if not isinstance(ns, dict):
            continue
        name = ns.get("name")
        orig_ns = orig_by_name.get(name, {})
        if ns.get("content") == UNCHANGED_SENTINEL:
            ns["content"] = orig_ns.get("content")
        elif isinstance(ns.get("content"), dict) and isinstance(orig_ns.get("content"), dict):
            _restore_unchanged_values(ns["content"], orig_ns["content"])
        if ns.get("labels") == UNCHANGED_SENTINEL:
            ns["labels"] = orig_ns.get("labels")
        elif isinstance(ns.get("labels"), dict) and isinstance(orig_ns.get("labels"), dict):
            _restore_unchanged_values(ns["labels"], orig_ns["labels"])
        # Recurse into deeper nested_sections
        if ns.get("nested_sections") == UNCHANGED_SENTINEL:
            ns["nested_sections"] = orig_ns.get("nested_sections", [])
        elif isinstance(ns.get("nested_sections"), list):
            _restore_ns_tree(ns["nested_sections"], orig_ns.get("nested_sections", []))


def _restore_unchanged_in_response(corrected: dict, original_section: dict) -> None:
    """Restore all __UNCHANGED__ sentinels in a post-analysis response."""
    orig_content = original_section.get("content", {})
    orig_nested = original_section.get("nested_sections", [])
    orig_tables = original_section.get("tables", [])

    # Top-level keys that might be __UNCHANGED__
    if corrected.get("content") == UNCHANGED_SENTINEL:
        corrected["content"] = orig_content
    elif isinstance(corrected.get("content"), dict):
        _restore_unchanged_values(corrected["content"], orig_content)

    if corrected.get("nested_sections") == UNCHANGED_SENTINEL:
        corrected["nested_sections"] = orig_nested
    elif isinstance(corrected.get("nested_sections"), list):
        _restore_ns_tree(corrected["nested_sections"], orig_nested)

    if corrected.get("tables") == UNCHANGED_SENTINEL:
        corrected["tables"] = orig_tables


async def _post_analyse_section(
    section: dict,
    pdf_path: Path,
    prompt_template: str,
    tracker: TokenTracker,
) -> dict:
    """Run post-analysis on a single section. Returns the section (corrected or original)."""
    section_name = section["name"]
    start_page = section.get("start_page")
    end_page = section.get("end_page")

    if not start_page or not end_page:
        return section

    call_label = f"POST_ANALYSIS[{section_name}]"
    post_start_time = time.perf_counter()

    # Build section-specific JSON (only content + nested_sections + tables)
    section_payload = {
        "content": section.get("content", {}),
        "nested_sections": section.get("nested_sections", []),
        "tables": section.get("tables", []),
    }
    section_json_str = json.dumps(section_payload, indent=2, ensure_ascii=False)

    # Extract raw text for just this section's pages
    raw_text = extract_raw_text_for_pages(pdf_path, start_page, end_page)

    # Build prompt (no page images — raw text is sufficient for fixing
    # nulls/empties and split keys, and skipping images saves significant tokens)
    prompt = (
        prompt_template
        .replace("{section_name}", section_name)
        .replace("{start_page}", str(start_page))
        .replace("{end_page}", str(end_page))
        .replace("{section_json}", section_json_str)
        .replace("{raw_text}", raw_text)
    )

    try:
        raw_response, _usage = await call_ai_api(
            prompt=prompt,
            page_images_b64=[],
            max_tokens=SECTION_MAX_TOKENS,
            call_label=call_label,
            tracker=tracker,
        )
        corrected = parse_json_response(raw_response, call_label=call_label)

        # Restore __UNCHANGED__ shorthand values before merging
        _restore_unchanged_in_response(corrected, section)

        changes = corrected.get("changes", [])
        post_elapsed = time.perf_counter() - post_start_time
        if changes:
            logger.info("  %s — %d corrections applied (%.1fs).", section_name, len(changes), post_elapsed)
        else:
            logger.info("  %s — no corrections needed (%.1fs).", section_name, post_elapsed)

        # Merge corrected fields back into the section
        if "content" in corrected:
            section["content"] = corrected["content"]
        if "nested_sections" in corrected:
            section["nested_sections"] = corrected["nested_sections"]
        # Store change log on the section for the final report
        if changes:
            section["post_analysis_changes"] = changes

        return section

    except Exception as exc:
        logger.warning("  %s — post-analysis failed, keeping original. Error: %s", section_name, exc)
        return section


async def _post_analyse_chunk(
    chunk_payload: dict,
    raw_text: str,
    section_name: str,
    chunk_label: str,
    start_page: int,
    end_page: int,
    prompt_template: str,
    tracker: TokenTracker,
) -> dict | None:
    """Run post-analysis on a single chunk (content-only or one nested section).
    Returns the parsed AI response dict, or None on failure."""
    call_label = f"POST_ANALYSIS[{section_name}/{chunk_label}]"
    chunk_json_str = json.dumps(chunk_payload, indent=2, ensure_ascii=False)

    prompt = (
        prompt_template
        .replace("{section_name}", f"{section_name} — {chunk_label}")
        .replace("{start_page}", str(start_page))
        .replace("{end_page}", str(end_page))
        .replace("{section_json}", chunk_json_str)
        .replace("{raw_text}", raw_text)
    )

    try:
        raw_response, _usage = await call_ai_api(
            prompt=prompt,
            page_images_b64=[],
            max_tokens=SECTION_MAX_TOKENS,
            call_label=call_label,
            tracker=tracker,
        )
        return parse_json_response(raw_response, call_label=call_label)
    except Exception as exc:
        logger.warning("  %s — chunk post-analysis failed: %s", call_label, exc)
        return None


async def _post_analyse_section_chunked(
    section: dict,
    pdf_path: Path,
    prompt_template: str,
    tracker: TokenTracker,
) -> dict:
    """Split a large section into content-only + per-nested-section chunks,
    process in parallel, and merge results back."""
    section_name = section["name"]
    start_page = section.get("start_page")
    end_page = section.get("end_page")
    post_start_time = time.perf_counter()

    nested_sections = section.get("nested_sections", [])

    # Determine content-only page range (up to the first nested section's start)
    first_ns_start = None
    for ns in nested_sections:
        ns_start = ns.get("start_page")
        if ns_start and (first_ns_start is None or ns_start < first_ns_start):
            first_ns_start = ns_start
    content_end_page = (first_ns_start - 1) if first_ns_start and first_ns_start > start_page else end_page

    # --- Build chunks ---
    chunks: list[tuple[dict, str, str, int, int]] = []  # (payload, raw_text, label, sp, ep)

    # Chunk 1: content-only (no nested_sections)
    content_payload = {
        "content": section.get("content", {}),
        "nested_sections": [],
        "tables": section.get("tables", []),
    }
    content_raw_text = extract_raw_text_for_pages(pdf_path, start_page, content_end_page)
    chunks.append((content_payload, content_raw_text, "content", start_page, content_end_page))

    # One chunk per nested section that has page info
    for ns in nested_sections:
        ns_start = ns.get("start_page")
        ns_end = ns.get("end_page")
        if not ns_start or not ns_end:
            continue  # skip nested sections without page range — nothing to validate against
        ns_payload = {
            "content": {},
            "nested_sections": [ns],
            "tables": [],
        }
        ns_raw_text = extract_raw_text_for_pages(pdf_path, ns_start, ns_end)
        ns_label = ns.get("name", "nested")
        chunks.append((ns_payload, ns_raw_text, ns_label, ns_start, ns_end))

    logger.info("  %s — splitting into %d chunks for parallel post-analysis.", section_name, len(chunks))

    # Save original section state for __UNCHANGED__ restoration
    orig_content = section.get("content", {})
    orig_nested_by_name = {ns.get("name"): ns for ns in nested_sections}

    # --- Run all chunks in parallel ---
    tasks = [
        _post_analyse_chunk(
            chunk_payload=payload,
            raw_text=raw_text,
            section_name=section_name,
            chunk_label=label,
            start_page=sp,
            end_page=ep,
            prompt_template=prompt_template,
            tracker=tracker,
        )
        for payload, raw_text, label, sp, ep in chunks
    ]
    results = await asyncio.gather(*tasks)

    # --- Merge results back into section ---
    all_changes: list[dict] = []

    for (payload, _raw, label, _sp, _ep), result in zip(chunks, results):
        if result is None:
            continue

        if label == "content":
            # Restore __UNCHANGED__ sentinels for content chunk
            if result.get("content") == UNCHANGED_SENTINEL:
                result["content"] = orig_content
            elif isinstance(result.get("content"), dict):
                _restore_unchanged_values(result["content"], orig_content)
            if result.get("tables") == UNCHANGED_SENTINEL:
                result["tables"] = section.get("tables", [])

            if "content" in result and result["content"] != UNCHANGED_SENTINEL:
                section["content"] = result["content"]
            if "tables" in result and result["tables"] != UNCHANGED_SENTINEL:
                section["tables"] = result["tables"]
        else:
            # Nested section chunk — merge corrected nested sections back
            corrected_ns_list = result.get("nested_sections", [])
            if corrected_ns_list == UNCHANGED_SENTINEL:
                continue
            if not isinstance(corrected_ns_list, list):
                continue
            for corrected_ns in corrected_ns_list:
                if not isinstance(corrected_ns, dict):
                    continue
                ns_name = corrected_ns.get("name")
                orig_ns = orig_nested_by_name.get(ns_name, {})
                # Restore __UNCHANGED__ in nested section (reuse recursive helper)
                _restore_ns_tree([corrected_ns], [orig_ns] if orig_ns else [])
                # Update the nested section in the section's list
                for i, ns in enumerate(section.get("nested_sections", [])):
                    if ns.get("name") == ns_name:
                        section["nested_sections"][i] = corrected_ns
                        break

        changes = result.get("changes", [])
        all_changes.extend(changes)

    post_elapsed = time.perf_counter() - post_start_time
    if all_changes:
        logger.info("  %s — %d corrections applied across %d chunks (%.1fs).",
                     section_name, len(all_changes), len(chunks), post_elapsed)
        section["post_analysis_changes"] = all_changes
    else:
        logger.info("  %s — no corrections needed across %d chunks (%.1fs).",
                     section_name, len(chunks), post_elapsed)

    return section


async def run_post_json_analysis(
    pdf_path: Path,
    output_json: dict,
    tracker: TokenTracker,
) -> dict:
    """
    Step 6: Run post-analysis on each section in parallel.
    Fixes nulls/empties and broken key-value pairs per-section.
    Returns the corrected full JSON.
    """
    logger.info("STEP 6 — Post-JSON analysis (per-section, parallel)")

    prompt_template = (PROMPTS_DIR / "POST_JSON_ANALYSIS.txt").read_text(encoding="utf-8")

    sections = output_json.get("sections", [])
    sections_to_fix = [s for s in sections if _section_needs_post_analysis(s)]

    if not sections_to_fix:
        logger.info("  No sections need post-analysis.")
        return output_json

    logger.info("  Running post-analysis on %d sections in parallel.", len(sections_to_fix))

    # Choose single-call vs chunked based on section payload size
    tasks = []
    for section in sections_to_fix:
        section_payload = {
            "content": section.get("content", {}),
            "nested_sections": section.get("nested_sections", []),
            "tables": section.get("tables", []),
        }
        payload_size = len(json.dumps(section_payload, ensure_ascii=False))
        has_paged_nested = any(
            ns.get("start_page") and ns.get("end_page")
            for ns in section.get("nested_sections", [])
        )
        if payload_size > POST_ANALYSIS_CHUNK_THRESHOLD and has_paged_nested:
            logger.info("  %s — payload %d chars > threshold, using chunked analysis.",
                        section["name"], payload_size)
            tasks.append(_post_analyse_section_chunked(
                section=section,
                pdf_path=pdf_path,
                prompt_template=prompt_template,
                tracker=tracker,
            ))
        else:
            tasks.append(_post_analyse_section(
                section=section,
                pdf_path=pdf_path,
                prompt_template=prompt_template,
                tracker=tracker,
            ))
    await asyncio.gather(*tasks)

    # Apply final structural cleanup after per-section corrections.
    _apply_structural_cleanup(output_json)

    # Rebuild key_fields from the corrected sections
    _rebuild_key_fields(output_json)

    # Collect all post-analysis changes into a top-level report
    all_changes: list[dict] = []
    for section in sections:
        changes = section.pop("post_analysis_changes", [])
        for change in changes:
            change["section"] = section["name"]
        all_changes.extend(changes)

    if all_changes:
        output_json["post_analysis_notes"] = all_changes

    logger.info("  Post-analysis complete — %d total corrections.", len(all_changes))
    return output_json


def _status_is_not_found(status_value: object) -> bool:
    """Return True when section status represents a not-found section."""
    if not isinstance(status_value, str):
        return False
    normalized = status_value.strip().lower().replace(" ", "_")
    return normalized == "not_found"


def _is_empty_nested_node(node: dict) -> bool:
    """Detect nested section entries that only contain empty payload fields."""
    content = node.get("content")
    labels = node.get("labels")
    children = node.get("nested_sections")

    empty_content = content is None or content == "" or content == {}
    empty_labels = labels in (None, {})
    empty_children = children in (None, [])

    return empty_content and empty_labels and empty_children


def _prune_nested_sections(nested_sections: list[dict]) -> list[dict]:
    """Recursively prune empty nested section artifacts."""
    cleaned: list[dict] = []
    for node in nested_sections:
        if not isinstance(node, dict):
            continue

        children = node.get("nested_sections")
        if isinstance(children, list):
            pruned_children = _prune_nested_sections(children)
            if pruned_children:
                node["nested_sections"] = pruned_children
            elif "nested_sections" in node:
                node.pop("nested_sections", None)

        if _is_empty_nested_node(node):
            continue

        cleaned.append(node)

    return cleaned


def _apply_structural_cleanup(output_json: dict) -> None:
    """
    Normalize final JSON structure:
    - remove sections with status not_found,
    - remove empty nested_sections/tables arrays,
    - remove empty nested section nodes recursively.
    """
    sections = output_json.get("sections", [])
    if not isinstance(sections, list):
        return

    kept_sections: list[dict] = []
    for section in sections:
        if not isinstance(section, dict):
            continue

        if _status_is_not_found(section.get("status")):
            continue

        nested = section.get("nested_sections")
        if isinstance(nested, list):
            pruned_nested = _prune_nested_sections(nested)
            if pruned_nested:
                section["nested_sections"] = pruned_nested
            else:
                section.pop("nested_sections", None)

        tables = section.get("tables")
        if tables == []:
            section.pop("tables", None)

        kept_sections.append(section)

    output_json["sections"] = kept_sections


def _rebuild_key_fields(output_json: dict) -> None:
    """Rebuild key_fields and validation_summary from the (corrected) sections."""
    key_fields: list[dict] = []

    for section in output_json.get("sections", []):
        section_name = section["name"]
        start_page = section.get("start_page")
        content = section.get("content", {})
        if not isinstance(content, dict):
            continue
        for label_name, value in content.items():
            if label_name.startswith("_"):
                continue
            # Determine confidence
            if value is None:
                confidence = "NULL"
            elif isinstance(value, dict):
                confidence = "SKIPPED"
            else:
                confidence = "VERIFIED"
            key_fields.append({
                "label": label_name,
                "value": value,
                "page": start_page,
                "section": section_name,
                "confidence": confidence,
            })

    output_json["key_fields"] = key_fields

    # Update validation summary
    total_labels = len(key_fields)
    verified = sum(1 for f in key_fields if f["confidence"] == "VERIFIED")
    unverified = sum(1 for f in key_fields if f["confidence"] == "UNVERIFIED")
    null_values = sum(1 for f in key_fields if f["confidence"] == "NULL")
    skipped = sum(1 for f in key_fields if f["confidence"] == "SKIPPED")

    output_json["document"]["validation_summary"] = {
        "total_labels": total_labels,
        "verified": verified,
        "unverified": unverified,
        "null_values": null_values,
        "skipped_nested": skipped,
        "flagged_for_review": len(output_json.get("validation_report", [])),
    }


def save_output_json(output_json: dict, source_pdf_path: Path) -> Path:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    output_path = OUTPUT_DIR / (source_pdf_path.stem + ".json")
    output_path.write_text(
        json.dumps(output_json, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    logger.info("Output saved: %s", output_path.resolve())
    return output_path


# ---------------------------------------------------------------------------
# CPU-bound helpers (run in ProcessPoolExecutor to avoid blocking event loop)
# ---------------------------------------------------------------------------
def _render_and_detect_sections(pdf_path: Path) -> tuple[list[str], list[SectionBoundary]]:
    """
    Perform all CPU-bound PDF work in one shot:
      1. Section boundary detection (code, no AI)
      2. Render all pages to base64 images
    Returns (pages_b64, boundaries).
    """
    boundaries = get_section_boundaries(pdf_path)
    pages_b64 = render_pdf_pages_to_base64(pdf_path)
    return pages_b64, boundaries


# ---------------------------------------------------------------------------
# Main orchestration — single PDF (async)
# ---------------------------------------------------------------------------
async def extract_pdf(
    pdf_path: Path,
    executor: ProcessPoolExecutor | None = None,
) -> Path:
    """
    Full 6-step extraction pipeline (async).
    Sections are extracted in parallel via asyncio.gather.
    """
    if not pdf_path.exists():
        raise FileNotFoundError(f"PDF not found: {pdf_path}")

    tracker = TokenTracker()

    logger.info("=" * 60)
    logger.info("Starting extraction v4.1: %s", pdf_path.name)
    logger.info("=" * 60)

    start_time = time.perf_counter()

    # ── Step 1 + 1b: Section detection + page rendering (CPU-bound) ──────
    step1_start = time.perf_counter()
    logger.info("STEP 1 — Section boundary detection + page rendering")
    loop = asyncio.get_running_loop()
    if executor:
        pages_b64, top_tier_boundaries = await loop.run_in_executor(
            executor, _render_and_detect_sections, pdf_path,
        )
    else:
        pages_b64, top_tier_boundaries = _render_and_detect_sections(pdf_path)

    total_pages = len(pages_b64)

    found = [b for b in top_tier_boundaries if b.status == "found"]
    missing = [b.canonical_name for b in top_tier_boundaries if b.status == "not_found"]

    step1_elapsed = time.perf_counter() - step1_start
    logger.info("  STEP 1 completed in %.1fs", step1_elapsed)
    logger.info("  Sections found: %d | Missing: %d", len(found), len(missing))
    for b in found:
        logger.info(
            "  [FOUND]       %-45s pages %d–%d (%dp)",
            b.canonical_name, b.start_page, b.end_page, b.page_count or 0,
        )
    for name in missing:
        logger.info("  [NOT FOUND]   %s", name)

    # ── Guard: skip PDFs with too many missing sections ───────────────────
    if len(missing) > MAX_MISSING_SECTIONS:
        logger.warning(
            "SKIPPING %s — %d sections not found (threshold: %d)",
            pdf_path.name, len(missing), MAX_MISSING_SECTIONS,
        )
        raise ValueError(
            f"Too many missing sections ({len(missing)}/{len(top_tier_boundaries)}). "
            f"Threshold is {MAX_MISSING_SECTIONS}. Skipping extraction."
        )

    # ── Steps 2-4: Extract + validate all sections in parallel ────────────
    steps24_start = time.perf_counter()
    logger.info("STEPS 2-4 — Extract and validate %d sections in parallel", len(found))

    section_tasks = [
        extract_section(
            pdf_path=pdf_path,
            boundary=boundary,
            pages_b64=pages_b64,
            tracker=tracker,
        )
        for boundary in found
    ]
    section_results = await asyncio.gather(*section_tasks)
    steps24_elapsed = time.perf_counter() - steps24_start
    logger.info("  STEPS 2-4 completed in %.1fs", steps24_elapsed)

    # ── Step 5: Assemble final JSON ───────────────────────────────────────
    step5_start = time.perf_counter()
    logger.info("STEP 5 — Assembling final JSON")
    output_json = assemble_final_json(
        source_file=pdf_path.name,
        total_pages=total_pages,
        section_results=list(section_results),
        top_tier_boundaries=top_tier_boundaries,
    )

    step5_elapsed = time.perf_counter() - step5_start
    logger.info("  STEP 5 completed in %.1fs", step5_elapsed)

    # ── Step 6: Post-JSON analysis (fix nulls, broken keys) ─────────────
    step6_start = time.perf_counter()
    output_json = await run_post_json_analysis(
        pdf_path=pdf_path,
        output_json=output_json,
        tracker=tracker,
    )

    step6_elapsed = time.perf_counter() - step6_start
    logger.info("  STEP 6 completed in %.1fs", step6_elapsed)

    output_path = save_output_json(output_json, pdf_path)

    elapsed = time.perf_counter() - start_time
    val = output_json["document"]["validation_summary"]
    tokens = tracker.to_dict()

    logger.info("=" * 60)
    logger.info("Extraction complete: %s | %.1f seconds", pdf_path.name, elapsed)
    logger.info(
        "  Labels: %d total | %d verified | %d unverified | %d null",
        val["total_labels"], val["verified"], val["unverified"], val["null_values"],
    )
    logger.info("  Flagged for review: %d", val["flagged_for_review"])
    logger.info("  Output: %s", output_path.resolve())
    logger.info(
        "  Tokens — Prompt: %d | Completion: %d | Total: %d",
        tokens["prompt_tokens"], tokens["completion_tokens"], tokens["total_tokens"],
    )
    logger.info("=" * 60)

    return output_path


# ---------------------------------------------------------------------------
# Batch orchestration — multiple PDFs (async)
# ---------------------------------------------------------------------------
async def extract_batch(pdf_paths: list[Path]) -> dict[str, Path | str]:
    """
    Process multiple PDFs concurrently.
    Limits parallelism via MAX_CONCURRENT_PDFS.
    Returns dict: {filename: output_path_or_error_string}.
    """
    logger.info("=" * 60)
    logger.info("BATCH MODE — %d PDFs, max %d concurrent", len(pdf_paths), MAX_CONCURRENT_PDFS)
    logger.info("=" * 60)

    batch_start = time.perf_counter()
    semaphore = asyncio.Semaphore(MAX_CONCURRENT_PDFS)
    results: dict[str, Path | str] = {}
    section_summary: dict[str, dict] = {}

    # Shared executor for CPU-bound rendering across all PDFs
    executor = ProcessPoolExecutor(max_workers=min(4, os.cpu_count() or 2))

    # ── Pre-scan: detect sections for all PDFs to build summary ───────────
    logger.info("Pre-scanning all PDFs for section boundaries...")
    loop = asyncio.get_running_loop()
    for pdf_path in pdf_paths:
        try:
            boundaries = await loop.run_in_executor(
                executor, get_section_boundaries, pdf_path,
            )
            found_names = [b.canonical_name for b in boundaries if b.status == "found"]
            missing_names = [b.canonical_name for b in boundaries if b.status == "not_found"]
            section_summary[pdf_path.name] = {"found": found_names, "missing": missing_names}
        except Exception as exc:
            logger.error("Pre-scan failed for %s: %s", pdf_path.name, exc)
            section_summary[pdf_path.name] = {"found": [], "missing": [], "error": str(exc)}

    async def _process_one(pdf_path: Path) -> None:
        async with semaphore:
            try:
                output_path = await extract_pdf(pdf_path, executor=executor)
                results[pdf_path.name] = output_path
            except Exception as exc:
                logger.error("BATCH FAILURE: %s — %s", pdf_path.name, exc)
                results[pdf_path.name] = f"ERROR: {exc}"

    await asyncio.gather(*[_process_one(p) for p in pdf_paths])
    executor.shutdown(wait=False)

    elapsed = time.perf_counter() - batch_start
    succeeded = sum(1 for v in results.values() if isinstance(v, Path))
    failed = len(results) - succeeded

    # ── Section summary per PDF ───────────────────────────────────────────
    logger.info("=" * 60)
    logger.info("BATCH SECTION SUMMARY")
    logger.info("-" * 60)
    for name, info in section_summary.items():
        found_names = info["found"]
        missing_names = info["missing"]
        status = "PROCESSED" if name in results and isinstance(results.get(name), Path) else "SKIPPED/FAILED"
        logger.info("  %s [%s]", name, status)
        logger.info("    Found   (%d): %s", len(found_names), ", ".join(found_names) or "—")
        logger.info("    Missing (%d): %s", len(missing_names), ", ".join(missing_names) or "—")

    logger.info("=" * 60)
    logger.info(
        "BATCH COMPLETE — %d/%d succeeded, %d failed | %.1f seconds total",
        succeeded, len(pdf_paths), failed, elapsed,
    )
    for name, result in results.items():
        status = "OK" if isinstance(result, Path) else result
        logger.info("  %-60s %s", name, status)
    logger.info("=" * 60)

    return results


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def _collect_pdf_paths(args: list[str]) -> list[Path]:
    """Resolve CLI args into a list of PDF paths (files and/or directories)."""
    paths: list[Path] = []
    for arg in args:
        p = Path(arg)
        if p.is_dir():
            paths.extend(sorted(p.glob("*.pdf")))
        elif p.is_file() and p.suffix.lower() == ".pdf":
            paths.append(p)
        else:
            logger.warning("Skipping non-PDF argument: %s", arg)
    return paths


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage:")
        print("  Single PDF:   python phase4_extract.py <path_to_pdf>")
        print("  Batch mode:   python phase4_extract.py <pdf1> <pdf2> ... <pdfN>")
        print("  Directory:    python phase4_extract.py <directory_of_pdfs>")
        sys.exit(1)

    pdf_paths = _collect_pdf_paths(sys.argv[1:])

    if not pdf_paths:
        print("No PDF files found in the provided arguments.")
        sys.exit(1)

    logger.info("Resolved %d PDF(s) to process", len(pdf_paths))

    try:
        if len(pdf_paths) == 1:
            # Single PDF mode
            output_path = asyncio.run(extract_pdf(pdf_paths[0]))
            print(f"\nSuccess. Output: {output_path.resolve()}")
        else:
            # Batch mode
            results = asyncio.run(extract_batch(pdf_paths))
            succeeded = sum(1 for v in results.values() if isinstance(v, Path))
            print(f"\nBatch complete: {succeeded}/{len(results)} succeeded.")
            if succeeded < len(results):
                sys.exit(2)

        sys.exit(0)
    except (ValueError, FileNotFoundError) as exc:
        logger.error("Document failure: %s", exc)
        print(f"\nFailed: {exc}")
        sys.exit(2)
    except RuntimeError as exc:
        logger.error("API/config error: %s", exc)
        print(f"\nError: {exc}")
        sys.exit(3)


if __name__ == "__main__":
    main()

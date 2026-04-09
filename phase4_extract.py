"""
Phase 4 — Claude AI Extraction Pipeline v4.0
ProAI PDF Extract Project

Architecture:
  Step 1: Code-based section boundary detection (pdf_section_finder.py)
  Step 2: Per section — extract raw text using PyMuPDF (zero AI cost)
  Step 3: Per section — single AI call with raw text + images as ground truth
  Step 4: Per section — validate extracted values against raw text
  Step 5: Assemble 8 section JSONs into final document JSON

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
    python phase4_extract.py <path_to_pdf>
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import fitz  # pymupdf
import pdfplumber
import requests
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

RENDER_DPI: int = 200
SECTION_MAX_TOKENS: int = 16000
API_RETRY_COUNT: int = 3
API_RETRY_DELAY_SECONDS: int = 5
TEMPERATURE: float = 0.0
API_MAX_IMAGES: int = 50
BATCH_OVERLAP_PAGES: int = 5

OUTPUT_DIR: Path = Path("output")
SCRIPT_DIR: Path = Path(__file__).parent
PROMPTS_DIR: Path = SCRIPT_DIR / "prompts"

token_tracker: dict[str, int] = {
    "prompt_tokens": 0,
    "completion_tokens": 0,
    "total_tokens": 0,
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


def call_ai_api(
    prompt: str,
    page_images_b64: list[str],
    max_tokens: int,
    call_label: str,
) -> tuple[str, dict]:
    """Call Azure AI Foundry. Returns (raw_response, usage_dict)."""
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

    def _err(r: requests.Response) -> str:
        try:
            e = r.json().get("error", {})
            return " | ".join(p for p in [e.get("code", ""), e.get("message", "")] if p) or r.text[:400]
        except Exception:
            return r.text[:400]

    last_error: Exception | None = None

    for attempt in range(1, API_RETRY_COUNT + 1):
        try:
            logger.info(
                "%s — attempt %d/%d | pages: %d | max_tokens: %d",
                call_label, attempt, API_RETRY_COUNT, len(page_images_b64), max_tokens,
            )
            response = requests.post(url, headers=headers, json=payload, timeout=180)

            if response.status_code == 400:
                detail = _err(response)
                if response.json().get("error", {}).get("code", "") == "content_filter":
                    raise RuntimeError(f"content_filter: {detail}")
                logger.warning("%s — HTTP 400: %s", call_label, detail)
                last_error = RuntimeError(f"HTTP 400: {detail}")
            else:
                response.raise_for_status()
                data = response.json()
                raw = (
                    data.get("choices", [{}])[0]
                    .get("message", {})
                    .get("content", "")
                    .strip()
                )
                if not raw:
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
                return raw, usage_dict

        except RuntimeError:
            raise
        except Exception as exc:
            last_error = exc
            logger.warning("%s — attempt %d failed: %s", call_label, attempt, exc)

        if attempt < API_RETRY_COUNT:
            logger.info("Retrying in %d seconds...", API_RETRY_DELAY_SECONDS)
            time.sleep(API_RETRY_DELAY_SECONDS)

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

def parse_json_response(raw: str, call_label: str) -> dict:
    cleaned = _clean_json(raw)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError as exc:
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
def extract_section(
    pdf_path: Path,
    boundary: SectionBoundary,
    pages_b64: list[str],
) -> dict[str, Any]:
    """
    Extract content from a single section using one AI API call.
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
            raw1, usage1 = call_ai_api(
                prompt=prompt,
                page_images_b64=batch1_images,
                max_tokens=SECTION_MAX_TOKENS,
                call_label=label1,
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
                raw2, usage2 = call_ai_api(
                    prompt=prompt,
                    page_images_b64=batch2_images,
                    max_tokens=SECTION_MAX_TOKENS,
                    call_label=label2,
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
            raw_response, usage = call_ai_api(
                prompt=prompt,
                page_images_b64=page_images,
                max_tokens=SECTION_MAX_TOKENS,
                call_label=call_label,
            )
            logger.info(
                "  [%s] tokens — prompt: %d, completion: %d",
                section_name, usage["prompt_tokens"], usage["completion_tokens"],
            )
            parsed = parse_json_response(raw_response, call_label=call_label)

    except Exception as exc:
        logger.error("  [%s] extraction failed: %s", section_name, exc)
        return _empty_section_result(section_name, start_page, end_page, error=str(exc))

    # Step E — Validate extracted values against raw text
    labels = parsed.get("labels", {})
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
            logger.info("  No wording_start_page returned — no wording sections to extract")
            nested_sections = []

    # Step F — Enrich long nested sections with pdfplumber extraction
    nested_sections = _enrich_long_nested_sections(
        pdf_path, nested_sections,
        parent_start_page=start_page, parent_end_page=end_page,
    )

    # --- CUSTOM: Always include output_from_riskdetails_examination_function in RISK DETAILS section ---
    extra_fields = {}
    if section_name == "RISK DETAILS":
        try:
            # Import here to avoid circular import issues if any
            from output_from_riskdetails_examination_function import extract_wording_sections as examine_risk_details
            extra_fields["output_from_riskdetails_examination_function"] = examine_risk_details(
                pdf_path,
                start_page,
                end_page,
                header_height=40,
                footer_height=80,
            )
        except Exception as exc:
            logger.error("  [RISK DETAILS] output_from_riskdetails_examination_function failed: %s", exc)
            extra_fields["output_from_riskdetails_examination_function"] = {"error": str(exc)}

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
        **extra_fields,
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
# Main orchestration
# ---------------------------------------------------------------------------
def extract_pdf(pdf_path: Path) -> Path:
    """
    Full 5-step extraction pipeline.
    Each of the 8 sections is extracted independently then assembled.
    """
    if not pdf_path.exists():
        raise FileNotFoundError(f"PDF not found: {pdf_path}")

    logger.info("=" * 60)
    logger.info("Starting extraction v4.0: %s", pdf_path.name)
    logger.info("=" * 60)

    start_time = time.perf_counter()

    # ── Step 1: Section boundary detection (code, no AI) ──────────────────
    logger.info("STEP 1 — Code-based section boundary detection")
    top_tier_boundaries = get_section_boundaries(pdf_path)

    found = [b for b in top_tier_boundaries if b.status == "found"]
    missing = [b.canonical_name for b in top_tier_boundaries if b.status == "not_found"]

    logger.info("  Sections found: %d | Missing: %d", len(found), len(missing))
    for b in found:
        logger.info(
            "  ✅ %-45s pages %d–%d (%dp)",
            b.canonical_name, b.start_page, b.end_page, b.page_count or 0,
        )
    for name in missing:
        logger.warning("  ❌ %s — NOT FOUND", name)

    # ── Step 1b: Render all pages once ────────────────────────────────────
    logger.info("STEP 1b — Rendering all pages")
    pages_b64 = render_pdf_pages_to_base64(pdf_path)
    total_pages = len(pages_b64)

    # ── Steps 2-4: Extract + validate each section ─────────────────────
    logger.info("STEPS 2-4 — Extract and validate each section (%d sections)", len(found))
    section_results: list[dict] = []

    for i, boundary in enumerate(found, start=1):
        logger.info(
            "  [%d/%d] Processing section: %s",
            i, len(found), boundary.canonical_name,
        )
        result = extract_section(
            pdf_path=pdf_path,
            boundary=boundary,
            pages_b64=pages_b64,
        )
        section_results.append(result)

    # ── Step 5: Assemble final JSON ────────────────────────────────────────
    logger.info("STEP 5 — Assembling final JSON")
    output_json = assemble_final_json(
        source_file=pdf_path.name,
        total_pages=total_pages,
        section_results=section_results,
        top_tier_boundaries=top_tier_boundaries,
    )

    output_path = save_output_json(output_json, pdf_path)

    elapsed = time.perf_counter() - start_time
    val = output_json["document"]["validation_summary"]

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
        logger.error("Document failure: %s", exc)
        print(f"\nFailed: {exc}")
        sys.exit(2)
    except RuntimeError as exc:
        logger.error("API/config error: %s", exc)
        print(f"\nError: {exc}")
        sys.exit(3)


if __name__ == "__main__":
    main()

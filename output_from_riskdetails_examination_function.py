"""
output_from_riskdetails_examination_function.py
ProAI PDF Extract — Phase 4

Production version of the riskdetails_examination.ipynb notebook logic.
Converts the wording pages of RISK DETAILS (pages after label-value pairs end)
into structured nested JSON using pdfplumber + markdown header splitting.

This module is imported by phase4_extract.py and called from extract_section()
after the AI has extracted the label-value pairs.

Public API:
    extract_wording_sections(
        pdf_path: Path,
        start_page: int,
        end_page: int,
        section_name: str = "RISK DETAILS - WORDING",
        header_height: int = 40,
        footer_height: int = 80,
    ) -> dict

Returns a dict matching the nested_section schema:
    {
        "name": "RISK DETAILS - WORDING",
        "start_page": <int>,
        "end_page": <int>,
        "extraction_method": "pdfplumber_markdown",
        "content": {
            "TERRORISM EXCLUSION ENDORSEMENT": "full clause text...",
            "INSTITUTE WAR CLAUSES (CARGO)": {
                "RISKS COVERED": "...",
                "EXCLUSIONS": "...",
                "DURATION": "..."
            },
            ...
        }
    }
"""

from __future__ import annotations

import logging
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Optional

import pdfplumber

logger = logging.getLogger("Phase4Extract")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
DEFAULT_HEADER_HEIGHT: int = 40   # pixels to ignore at top of page (header band)
DEFAULT_FOOTER_HEIGHT: int = 80   # pixels to ignore at bottom of page (footer band)
MIN_HEADER_CHARS: int = 3         # minimum chars for a line to be a header
MAX_HEADER_CHARS: int = 90        # maximum chars — longer lines are prose not headers
MIN_UPPER_RATIO: float = 0.75     # minimum ratio of uppercase alpha chars for H3 detection
STUB_MIN_CHARS: int = 200         # content shorter than this for 2+ page section = stub


# ---------------------------------------------------------------------------
# Step 1 — Header detection helpers
# (ported exactly from riskdetails_examination.ipynb)
# ---------------------------------------------------------------------------

def _is_markdown_candidate_header(line: str) -> bool:
    """
    Heuristic for likely section headers found in plain extracted text.
    Ported directly from the notebook's is_markdown_candidate_header().

    Returns True if the line is likely an H3-level clause header.
    """
    clean = re.sub(r"\s+", " ", (line or "").strip())
    if not clean:
        return False

    # Skip lines ending in 3 digits — likely reference codes like "CL385"
    if re.search(r"\d{3}$", clean):
        return False

    if len(clean) < MIN_HEADER_CHARS:
        return False

    # Skip very long lines and lines that look like regular sentences
    if len(clean) > MAX_HEADER_CHARS or clean.endswith((".", ";", ":")):
        return False

    alpha = "".join(ch for ch in clean if ch.isalpha())
    if not alpha:
        return False

    upper_ratio = sum(1 for ch in alpha if ch.isupper()) / len(alpha)
    return upper_ratio >= MIN_UPPER_RATIO


def _is_date_or_reference(line: str) -> bool:
    """
    Check if line is a date or reference code.
    Ported directly from the notebook's is_date_or_reference().
    """
    clean = line.strip()
    if not clean:
        return False

    return (
        bool(re.match(r"^\d{1,2}/\d{1,2}/\d{4}$", clean))
        or bool(re.match(r"^\d{1,2}\s+[A-Za-z]+\s+\d{4}$", clean))
        or bool(re.match(r"^[A-Z0-9]+$", clean))
    )


def _create_header4(text: str) -> str:
    """
    Convert '### <number>. ...' into '#### <number>. ...'.
    Ported directly from the notebook's create_header4().
    """
    clean = text.strip()
    if clean.startswith("### ") and re.match(r"^###\s+\d+\.\s+", clean):
        return f"#### {clean[4:].strip()}"
    return clean


def _find_repeated_sections(markdown: str) -> dict[str, int]:
    """Find H3 headers that appear more than once in the markdown."""
    lines = [
        line.strip()
        for line in markdown.splitlines()
        if line.strip().startswith("###")
    ]
    counts = Counter(lines)
    return {s: c for s, c in counts.items() if c > 1}


# ---------------------------------------------------------------------------
# Step 2 — Page text extraction with header/footer filtering
# (ported from the notebook's pdfplumber loop)
# ---------------------------------------------------------------------------

def _extract_page_text(
    page: "pdfplumber.page.Page",
    header_height: int,
    footer_height: int,
) -> str:
    """
    Extract words from a single page, filtering out header and footer bands.
    Groups words by y-coordinate into lines, then joins into page text.
    Ported directly from the notebook's per-page extraction loop.
    """
    words = page.extract_words(x_tolerance=1, y_tolerance=2) or []

    kept_words = [
        w for w in words
        if w.get("top", 0) >= header_height
        and w.get("bottom", page.height) <= (page.height - footer_height)
    ]

    lines_by_y: dict[float, list] = defaultdict(list)
    for w in kept_words:
        y_key = round(w["top"], 1)
        lines_by_y[y_key].append(w)

    line_texts = []
    for y in sorted(lines_by_y):
        words_in_line = sorted(lines_by_y[y], key=lambda item: item["x0"])
        line_text = " ".join(item["text"] for item in words_in_line).strip()
        if line_text:
            line_texts.append(line_text)

    return "\n".join(line_texts)


# ---------------------------------------------------------------------------
# Step 3 — Build markdown document from page range
# (ported from the notebook's markdown_sections building loop)
# ---------------------------------------------------------------------------

def _build_markdown_document(
    pdf_path: Path,
    start_page: int,
    end_page: int,
    header_height: int = DEFAULT_HEADER_HEIGHT,
    footer_height: int = DEFAULT_FOOTER_HEIGHT,
) -> str:
    """
    Extract text from page range and convert to markdown with ### H3 headers.
    Applies the same lookahead, normalisation, merging, and H4 promotion logic
    as the notebook.

    Returns a markdown string starting with "# Document".
    """
    markdown_sections = ["# Document"]

    with pdfplumber.open(str(pdf_path)) as pdf:
        total_pages = len(pdf.pages)
        start_p = max(1, start_page) + 1  # Start from the page after label-value pairs end
        end_p = min(end_page, total_pages)

        # Pre-pass: detect page-level repeated text (reference markers like "MIR",
        # "1723", "CTB") that appear on many pages and must be excluded so they
        # don't get treated as section headers or merged into real header names.
        _line_page_counts: dict[str, set[int]] = defaultdict(set)
        for p in range(start_p, end_p + 1):
            page = pdf.pages[p - 1]
            page_text = _extract_page_text(page, header_height, footer_height)
            for line in page_text.splitlines():
                clean = line.strip()
                if clean:
                    _line_page_counts[clean].add(p)
        _page_count = end_p - start_p + 1
        _repeat_threshold = max(3, int(_page_count * 0.25))
        _page_markers: set[str] = {
            text for text, pages in _line_page_counts.items()
            if len(pages) >= _repeat_threshold
        }
        if _page_markers:
            logger.info(
                "  Excluding %d page-level markers: %s",
                len(_page_markers), sorted(_page_markers),
            )

        for p in range(start_p, end_p + 1):
            page = pdf.pages[p - 1]
            page_text = _extract_page_text(page, header_height, footer_height)

            raw_lines = [
                line.strip()
                for line in page_text.splitlines()
                if line.strip() and line.strip() not in _page_markers
            ]
            page_lines = []

            # Apply ### prefix to candidate headers, with lookahead for date/reference lines
            for idx, line in enumerate(raw_lines):
                if _is_markdown_candidate_header(line):
                    next_line = raw_lines[idx + 1] if idx + 1 < len(raw_lines) else ""
                    if next_line and _is_date_or_reference(next_line):
                        page_lines.append(f"**{line}**")
                    else:
                        page_lines.append(f"### {line}")
                else:
                    page_lines.append(line)

            # If a bold line is followed by a markdown header:
            # promote bold -> markdown and demote the following header to plain content
            normalized_lines = []
            for entry in page_lines:
                if normalized_lines and entry.startswith("### "):
                    prev = normalized_lines[-1]
                    if prev.startswith("**") and prev.endswith("**"):
                        prev_text = prev[2:-2].strip()
                        if _is_markdown_candidate_header(prev_text):
                            normalized_lines[-1] = f"### {prev_text}"
                            entry = entry[4:]
                normalized_lines.append(entry)

            # Merge consecutive ### headers (except numbered ones starting with ### 1.)
            merged_lines = []
            for entry in normalized_lines:
                if (
                    merged_lines
                    and merged_lines[-1].startswith("### ")
                    and entry.startswith("### ")
                    and not entry.startswith("### 1.")
                ):
                    current_text = entry[4:].strip()
                    merged_lines[-1] = f"{merged_lines[-1]} {current_text}".strip()
                else:
                    merged_lines.append(entry)

            # Promote numbered ### headers to ####
            converted_lines = [_create_header4(line) for line in merged_lines]

            page_block = "\n\n".join(converted_lines) if converted_lines else "_No text found_"
            markdown_sections.append(page_block)

    markdown_document = "\n\n".join(markdown_sections)

    # Convert repeated ### headers to #### (they are sub-sections, not top-level)
    repeated_sections = _find_repeated_sections(markdown_document)
    if repeated_sections:
        updated_lines = []
        for line in markdown_document.splitlines():
            stripped = line.strip()
            if stripped in repeated_sections and stripped.startswith("### "):
                updated_lines.append(f"#### {stripped[4:]}")
            else:
                updated_lines.append(line)
        markdown_document = "\n".join(updated_lines)

    return markdown_document


# ---------------------------------------------------------------------------
# Step 4 — Convert markdown to nested JSON
# (ported from the notebook's markdown_to_nested_sections_json())
# ---------------------------------------------------------------------------

def _markdown_to_nested_json(
    markdown_doc: str,
    start_page: int,
    end_page: int,
    section_name: str,
) -> dict:
    """
    Convert a markdown document (H3/H4 headers only) into nested JSON.
    Ported directly from the notebook's markdown_to_nested_sections_json().

    Output shape:
        {
            "name": section_name,
            "start_page": start_page,
            "end_page": end_page,
            "<H3 header>": "content string" or {
                "<H4 header>": "content string",
                ...
            },
            ...
        }
    """
    section: dict = {
        "name": section_name,
        "start_page": start_page,
        "end_page": end_page,
    }

    current_h3: Optional[str] = None

    for raw_line in markdown_doc.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        if line.startswith("### "):
            current_h3 = line[4:].strip()
            if current_h3 and current_h3 not in section:
                section[current_h3] = ""
            continue

        if line.startswith("#### "):
            h4 = line[5:].strip()
            if not current_h3:
                continue

            # Promote H3 string value to dict when first H4 is encountered
            if not isinstance(section.get(current_h3), dict):
                existing_h3_text = section.get(current_h3, "").strip()
                section[current_h3] = {}
                if existing_h3_text:
                    section[current_h3]["_content"] = existing_h3_text

            if h4 not in section[current_h3]:
                section[current_h3][h4] = ""
            continue

        # Skip lines before any header is encountered
        if not current_h3:
            continue

        # Append prose to current H3 or most recent H4
        if isinstance(section.get(current_h3), dict):
            h4_keys = [k for k in section[current_h3].keys() if k != "_content"]
            if h4_keys:
                last_h4 = h4_keys[-1]
                prev = section[current_h3][last_h4]
                section[current_h3][last_h4] = f"{prev}\n{line}".strip() if prev else line
            else:
                prev = section[current_h3].get("_content", "")
                section[current_h3]["_content"] = f"{prev}\n{line}".strip() if prev else line
        else:
            prev = section.get(current_h3, "")
            section[current_h3] = f"{prev}\n{line}".strip() if prev else line

    return section


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def extract_wording_sections(
    pdf_path: Path,
    start_page: int,
    end_page: int,
    section_name: str = "RISK DETAILS - WORDING",
    header_height: int = DEFAULT_HEADER_HEIGHT,
    footer_height: int = DEFAULT_FOOTER_HEIGHT,
) -> dict:
    """
    Extract wording/clause pages from a PDF page range and return structured JSON.

    This is the production equivalent of the riskdetails_examination.ipynb notebook.
    It uses pdfplumber to extract text, detects clause headers using the same
    heuristic as the notebook, and builds nested H3/H4 JSON.

    Args:
        pdf_path:      Path to the PDF file
        start_page:    First page of wording content (1-indexed, inclusive)
                       Typically the page immediately after label-value pairs end
        end_page:      Last page of RISK DETAILS section (1-indexed, inclusive)
        section_name:  Name to use as the top-level section name in output
        header_height: Pixels to exclude from top of each page (default 40)
        footer_height: Pixels to exclude from bottom of each page (default 80)

    Returns:
        Dict with structure:
        {
            "name": section_name,
            "start_page": start_page,
            "end_page": end_page,
            "extraction_method": "pdfplumber_markdown",
            "content": {
                "CLAUSE NAME": "full verbatim text",
                "CLAUSE WITH SUB-SECTIONS": {
                    "SUB-SECTION NAME": "text",
                    ...
                }
            }
        }
        Returns empty content dict on failure (never raises).
    """
    page_count = end_page - start_page + 1
    logger.info(
        "extract_wording_sections: '%s' pages %d–%d (%d pages)",
        section_name, start_page, end_page, page_count,
    )

    try:
        # Step 1: Build markdown document from pages
        markdown_doc = _build_markdown_document(
            pdf_path=pdf_path,
            start_page=start_page,
            end_page=end_page,
            header_height=header_height,
            footer_height=footer_height,
        )

        if not markdown_doc.strip() or markdown_doc.strip() == "# Document":
            logger.warning(
                "extract_wording_sections: no content found for '%s' pages %d–%d",
                section_name, start_page, end_page,
            )
            return {
                "name": section_name,
                "start_page": start_page,
                "end_page": end_page,
                "extraction_method": "pdfplumber_markdown",
                "content": {},
            }

        # Step 2: Convert markdown to nested JSON
        section_json = _markdown_to_nested_json(
            markdown_doc=markdown_doc,
            start_page=start_page,
            end_page=end_page,
            section_name=section_name,
        )

        # Step 3: Separate metadata keys from content keys
        meta_keys = {"name", "start_page", "end_page"}
        content = {
            k: v
            for k, v in section_json.items()
            if k not in meta_keys
        }

        clause_count = len(content)
        logger.info(
            "extract_wording_sections: extracted %d top-level clauses from '%s'",
            clause_count, section_name,
        )

        return {
            "name": section_name,
            "start_page": start_page,
            "end_page": end_page,
            "extraction_method": "pdfplumber_markdown",
            "content": content,
        }

    except Exception as exc:
        logger.error(
            "extract_wording_sections: failed for '%s' pages %d–%d: %s",
            section_name, start_page, end_page, exc,
        )
        return {
            "name": section_name,
            "start_page": start_page,
            "end_page": end_page,
            "extraction_method": "pdfplumber_markdown",
            "content": {},
            "error": str(exc),
        }

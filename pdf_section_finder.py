"""
pdf_section_finder.py
ProAI PDF Extract — Phase 4 Analysis Tool

Scans a reinsurance MRC PDF and detects the 8 known top-tier section boundaries
using pure text + font analysis (no AI calls, zero token cost).

The 8 sections (in order):
  0. PRE_DOCUMENT       — everything before first top-tier section
  1. RISK DETAILS
  2. INFORMATION
  3. SECURITY DETAILS   — first instance where SIGNED UNDERWRITERS is NOT on same page
  4. SUBSCRIPTION AGREEMENT
  5. FISCAL AND REGULATORY
  6. BROKER REMUNERATION AND DEDUCTIONS
  7. POST_DOCUMENT      — everything after last top-tier section

Usage:
    python pdf_section_finder.py <path_to_pdf>

Output:
    Prints section map to terminal
    Writes output/sections/<filename>_sections.json
    Writes output/sections/<filename>_sections.txt  (human-readable)

Dependencies:
    pymupdf (already in requirements.txt)
"""

from __future__ import annotations

import json
import logging
import re
import sys
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional

import fitz  # pymupdf

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
logger = logging.getLogger("SectionFinder")

OUTPUT_DIR = Path("output/sections")


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------
@dataclass
class SectionBoundary:
    canonical_name: str         # standardised name used in output
    matched_text: str           # exact text as it appeared in the PDF
    start_page: Optional[int]   # 1-indexed, None if not found
    end_page: Optional[int]     # 1-indexed, None if not found
    status: str                 # "found", "not_found"
    page_count: Optional[int]   # number of pages in this section


@dataclass
class BoldLine:
    text: str
    font_size: float
    x0: float
    x1: float
    y0: float
    y1: float


@dataclass
class PageLine:
    text: str
    x0: float
    x1: float
    y0: float
    y1: float
    is_all_bold: bool
    font_size: float


# ---------------------------------------------------------------------------
# Section search patterns
# ---------------------------------------------------------------------------
# Each entry: (canonical_name, list_of_regex_patterns)
# Patterns are case-insensitive, match the core text after stripping
# leading numbers like "1.", "2.", "5." etc.
#
# Order matters — this is the expected document order.
# SECURITY DETAILS has special disambiguation logic (see below).

SECTION_PATTERNS: list[tuple[str, list[str]]] = [
    (
        "RISK DETAILS",
        [
            r"^(?:\d+[\.\s]+)?risk\s+details$",
            r"^(?:\d+[\.\s]+)?risk\s+details\s*\(schedule\)$",
            r"^section\b.*\brisk\s+details$",
        ],
    ),
    (
        "INFORMATION",
        [
            r"^(?:\d+[\.\s]+)?information$",
            r"^(?:\d+[\.\s]+)?information\s*section$",
            r"^section\b.*\binformation$",
        ],
    ),
    (
        "SECURITY DETAILS",
        [
            r"^(?:\d+[\.\s]+)?security\s+details$",
            r"^section\b.*\bsecurity\s+details$",
        ],
    ),
    (
        "SUBSCRIPTION AGREEMENT",
        [
            # Can appear alone or with prefix "Contract Administration..." on line above
            r"^(?:\d+[\.\s]+)?subscription\s+agreement$",
            r"^contract\s+administration\s+and\s+advisory\s+sections$",
            r"^subscription\s+agreement\s+section$",
            r"^section\b.*\bcontract\s+administration\s+and\s+advisory\s+sections$",
            r"^section\b.*\bsubscription\s+agreement$",
        ],
    ),
    (
        "FISCAL AND REGULATORY",
        [
            r"^(?:\d+[\.\s]+)?fiscal\s+and\s+regulatory$",
            r"^(?:\d+[\.\s]+)?fiscal\s+and\s+regulatory\s+section$",
            r"^section\b.*\bfiscal\s+and\s+regulatory$",
            r"^section\b.*\bfiscal\s+and\s+regulatory\s+section$",
        ],
    ),
    (
        "BROKER REMUNERATION AND DEDUCTIONS",
        [
            r"^(?:\d+[\.\s]+)?broker\s+remuneration\s+(and\s+)?deductions$",
            r"^(?:\d+[\.\s]+)?broker\s+remuneration\s+&\s+deductions$",
            r"^section\b.*\bbroker\s+remuneration\s+(and\s+)?deductions(\s+section)?$",
            r"^section\b.*\bbroker\s+remuneration\s+&amp;\s+deductions(\s+section)?$",
        ],
    ),
        (
        "POST DOCUMENT",
        [
            r"^(?:\d+[\.\s]+)?gua\s+terrorism\s+risks\s+schedule$",
            r"^(?:\d+[\.\s]+)?gua\s+terrorism\s+risks\s+schedule\s*–\s*November\s+\d{4}$",
        ],
    ),
]

# Text that disqualifies a SECURITY DETAILS match when bold on the same page
SECURITY_DETAILS_DISQUALIFIER = "signed underwriters"


# ---------------------------------------------------------------------------
# PDF font/text analysis helpers
# ---------------------------------------------------------------------------
def _span_text(span: dict) -> str:
    """Extract text from a rawdict span, falling back to char data."""
    text = span.get("text")
    if text:
        return text

    chars = span.get("chars", [])
    if not chars:
        return ""

    return "".join(char.get("c", "") for char in chars)


def get_bold_lines_per_page(
    doc: fitz.Document,
) -> tuple[dict[int, list[BoldLine]], dict[int, list[BoldLine]]]:
    """
    For every page, return two dicts:
      1. isolated_bold — bold lines with no other text on the same y-row
         (the candidates for section headers)
      2. all_bold — every bold line regardless of horizontal isolation
         (used to detect multi-line label continuations)

    Returns:
        (isolated_bold, all_bold) — both map page_number (1-indexed) -> list[BoldLine]
    """
    isolated: dict[int, list[BoldLine]] = {}
    all_bold: dict[int, list[BoldLine]] = {}

    for page_num, page in enumerate(doc, start=1):
        page_lines: list[PageLine] = []
        isolated_lines: list[BoldLine] = []
        all_bold_lines: list[BoldLine] = []

        # Get all text blocks with detailed span info
        blocks = page.get_text("rawdict", flags=fitz.TEXT_PRESERVE_WHITESPACE)["blocks"]

        for block in blocks:
            if block.get("type") != 0:  # type 0 = text block
                continue

            for line in block.get("lines", []):
                spans = line.get("spans", [])
                if not spans:
                    continue

                # Collect all text on this line and check if ALL spans are bold
                line_text_parts: list[str] = []
                all_spans_bold = True
                line_font_sizes: list[float] = []

                for span in spans:
                    span_text = _span_text(span).strip()
                    if not span_text:
                        continue
                    line_text_parts.append(span_text)
                    line_font_sizes.append(round(span.get("size", 0), 2))
                    if not _is_bold(span.get("font", ""), span.get("flags", 0)):
                        all_spans_bold = False

                if not line_text_parts:
                    continue

                line_text = " ".join(line_text_parts).strip()

                line_bbox = line.get("bbox")
                if not line_bbox or len(line_bbox) != 4:
                    continue

                x0, y0, x1, y1 = (float(v) for v in line_bbox)
                if x1 <= x0 or y1 <= y0:
                    continue

                page_lines.append(PageLine(
                    text=line_text,
                    x0=x0,
                    x1=x1,
                    y0=y0,
                    y1=y1,
                    is_all_bold=all_spans_bold,
                    font_size=max(line_font_sizes),
                ))

        for page_line in page_lines:
            if not page_line.is_all_bold:
                continue

            bl = BoldLine(
                text=page_line.text,
                font_size=page_line.font_size,
                x0=page_line.x0,
                x1=page_line.x1,
                y0=page_line.y0,
                y1=page_line.y1,
            )
            all_bold_lines.append(bl)

            if _is_horizontally_isolated_line(page_line, page_lines):
                isolated_lines.append(bl)

        isolated[page_num] = isolated_lines
        all_bold[page_num] = all_bold_lines

    return isolated, all_bold


def _is_bold(font_name: str, font_flags: int) -> bool:
    """Detect bold by flags (bit 4) or font name."""
    if font_flags & (2 ** 4):
        return True
    name_lower = font_name.lower()
    return any(
        indicator in name_lower
        for indicator in ["bold", "heavy", "black", "semibold", "demibold", "medium"]
    )


def _vertical_overlap_ratio(a: PageLine, b: PageLine) -> float:
    overlap = max(0.0, min(a.y1, b.y1) - max(a.y0, b.y0))
    min_height = min(a.y1 - a.y0, b.y1 - b.y0)
    if min_height <= 0:
        return 0.0
    return overlap / min_height


def _is_horizontally_isolated_line(target: PageLine, page_lines: list[PageLine]) -> bool:
    """
    A valid section header must be the only text-bearing line on its horizontal row.
    If another line shares the same y-band but sits elsewhere on x-axis, reject it.
    """
    target_center = (target.y0 + target.y1) / 2.0

    for other in page_lines:
        if other is target:
            continue

        if not other.text.strip():
            continue

        other_center = (other.y0 + other.y1) / 2.0
        same_row = (
            abs(target_center - other_center) <= 1.5
            or _vertical_overlap_ratio(target, other) >= 0.35
        )
        if not same_row:
            continue

        # Ignore tiny horizontal jitter where line fragments are effectively the same line.
        same_horizontal_slot = abs(target.x0 - other.x0) <= 2.0 and abs(target.x1 - other.x1) <= 2.0
        if same_horizontal_slot:
            continue

        return False

    return True


def _is_multiline_label_continuation(
    target: BoldLine,
    all_bold_lines: list[BoldLine],
    y_gap_threshold: float = 20.0,
    x_tolerance: float = 5.0,
    font_size_tolerance: float = 1.5,
) -> bool:
    """
    Reject a bold line as a section header if it's the tail end of a multi-line
    label.  E.g. "RECORDING," / "TRANSMITTING" / "AND STORING" / "INFORMATION"
    all sit at the same x0 within ~12pt vertical spacing.

    Returns True if there is at least one bold line immediately ABOVE `target`
    at a similar x-position AND similar font size, indicating `target` is a
    continuation — not a standalone section header.

    Lines with significantly different font sizes (e.g. 20pt header below an
    11pt page-header/reference code) are NOT considered continuations.
    """
    for other in all_bold_lines:
        if other is target:
            continue
        # Must be above target (lower y0 = higher on page)
        if other.y0 >= target.y0:
            continue
        # Must be close vertically (immediately above)
        if target.y0 - other.y1 > y_gap_threshold:
            continue
        # Must be at a similar x-position (same column)
        if abs(other.x0 - target.x0) > x_tolerance:
            continue
        # Must be a similar font size — a 20pt line is not a continuation of an 11pt label
        if abs(other.font_size - target.font_size) > font_size_tolerance:
            continue
        # Found a bold line right above at the same x and same size → multi-line label
        return True
    return False


def _normalise_for_match(text: str) -> str:
    """
    Normalise text for pattern matching:
    - Strip whitespace
    - Lowercase
    - Collapse multiple spaces
    - Remove leading/trailing punctuation
    """
    text = text.strip().lower()
    text = re.sub(r"\s+", " ", text)
    text = text.strip(".")
    return text


def _matches_any_pattern(text: str, patterns: list[str]) -> bool:
    """Check if normalised text matches any of the given regex patterns."""
    normalised = _normalise_for_match(text)
    for pattern in patterns:
        if re.match(pattern, normalised, re.IGNORECASE):
            return True
    return False


# ---------------------------------------------------------------------------
# Section detection logic
# ---------------------------------------------------------------------------
def find_section_pages(
    bold_lines_per_page: dict[int, list[BoldLine]],
    total_pages: int,
    all_bold_per_page: dict[int, list[BoldLine]] | None = None,
) -> dict[str, Optional[int]]:
    """
    Find the start page of each top-tier section.

    Special rules:
    - SECURITY DETAILS: first instance where SIGNED UNDERWRITERS
      is NOT also bold on the same page
    - SUBSCRIPTION AGREEMENT: if "Contract Administration and Advisory Sections"
      is found, use that page (it is the true section start even though
      "Subscription Agreement" may follow on the next line or next page)

    Returns:
        Dict mapping canonical_name -> start_page (1-indexed) or None
    """
    if all_bold_per_page is None:
        all_bold_per_page = bold_lines_per_page

    found: dict[str, Optional[int]] = {name: None for name, _ in SECTION_PATTERNS}

    # Three-pass approach: strict threshold first, relaxed fallback, then
    # absolute-minimum pass for pages where logo/header text inflates max size.
    for font_tolerance in (0.1, 2.0, None):
        for page_num in range(1, total_pages + 1):
            bold_lines = bold_lines_per_page.get(page_num, [])
            all_bold_on_page = all_bold_per_page.get(page_num, [])
            page_max_font_size = max((line.font_size for line in bold_lines), default=0.0)
            if font_tolerance is None:
                # Third pass: accept any bold line >= 9pt (handles pages with
                # large logo/decorative text that inflates page_max_font_size)
                candidate_lines = [
                    line for line in bold_lines
                    if line.font_size >= 9.0
                ]
            else:
                candidate_lines = [
                    line for line in bold_lines
                    if line.font_size >= 9.0 and line.font_size >= page_max_font_size - font_tolerance
                ]
            candidate_lines_lower = [_normalise_for_match(line.text) for line in candidate_lines]

            for canonical_name, patterns in SECTION_PATTERNS:
                if found[canonical_name] is not None:
                    continue  # already found, skip

                for line in candidate_lines:
                    if not _matches_any_pattern(line.text, patterns):
                        continue

                    # Reject if this bold line is the tail of a multi-line label
                    # e.g. "RECORDING, / TRANSMITTING / AND STORING / INFORMATION"
                    if _is_multiline_label_continuation(line, all_bold_on_page):
                        logger.info(
                            "Page %d: Skipping '%s' — part of multi-line label",
                            page_num, line.text,
                        )
                        continue

                    # Special disambiguation for SECURITY DETAILS
                    if canonical_name == "SECURITY DETAILS":
                        has_signed_underwriters = any(
                            SECURITY_DETAILS_DISQUALIFIER in line
                            for line in candidate_lines_lower
                        )
                        if has_signed_underwriters:
                            logger.info(
                                "Page %d: Skipping SECURITY DETAILS — "
                                "SIGNED UNDERWRITERS also bold on same page.",
                                page_num,
                            )
                            break  # skip this page for SECURITY DETAILS

                    # Special handling for SUBSCRIPTION AGREEMENT prefix
                    # If we matched "contract administration..." treat this page
                    # as the subscription agreement start
                    if canonical_name == "SUBSCRIPTION AGREEMENT":
                        normalised = _normalise_for_match(line.text)
                        if re.match(
                            r"^contract\s+administration\s+and\s+advisory\s+sections$",
                            normalised,
                            re.IGNORECASE,
                        ):
                            logger.info(
                                "Page %d: SUBSCRIPTION AGREEMENT found via "
                                "'Contract Administration' prefix: '%s'",
                                page_num, line.text,
                            )
                            found[canonical_name] = page_num
                            break

                    logger.info(
                        "Page %d: Found '%s' — matched text: '%s'",
                        page_num, canonical_name, line.text,
                    )
                    found[canonical_name] = page_num
                    break  # found on this page, stop checking lines

    return found


def build_section_boundaries(
    found: dict[str, Optional[int]],
    total_pages: int,
) -> list[SectionBoundary]:
    """
    Convert start pages into full section boundaries with start/end pages.

    Logic:
    - Each section ends one page before the next section starts
    - PRE_DOCUMENT = pages 1 to (first section start - 1)
    - POST_DOCUMENT = pages (last section end + 1) to total_pages
    - Missing sections are flagged but don't break the sequence
    """
    # Build ordered list of (canonical_name, start_page) for found sections only
    section_order = [name for name, _ in SECTION_PATTERNS]
    found_sections: list[tuple[str, int]] = [
        (name, found[name])
        for name in section_order
        if found[name] is not None
    ]

    # Sort by start page to handle any ordering differences
    found_sections.sort(key=lambda x: x[1])

    boundaries: list[SectionBoundary] = []

    # PRE_DOCUMENT
    if found_sections:
        first_start = found_sections[0][1]
        if first_start > 1:
            pre_end = first_start - 1
            boundaries.append(SectionBoundary(
                canonical_name="PRE_DOCUMENT",
                matched_text="(pages before first section)",
                start_page=1,
                end_page=pre_end,
                status="found",
                page_count=pre_end,
            ))
        else:
            logger.info("No PRE_DOCUMENT pages — first section starts on page 1.")
    else:
        # No sections found at all — entire document is pre
        boundaries.append(SectionBoundary(
            canonical_name="PRE_DOCUMENT",
            matched_text="(entire document — no sections detected)",
            start_page=1,
            end_page=total_pages,
            status="found",
            page_count=total_pages,
        ))

    # Main sections
    for i, (canonical_name, start_page) in enumerate(found_sections):
        # End page = one before next section starts, or total_pages if last
        if i + 1 < len(found_sections):
            end_page = found_sections[i + 1][1] - 1
        else:
            end_page = total_pages

        # Find original matched text from found dict
        page_count = end_page - start_page + 1

        boundaries.append(SectionBoundary(
            canonical_name=canonical_name,
            matched_text=canonical_name,  # updated below with actual text
            start_page=start_page,
            end_page=end_page,
            status="found",
            page_count=page_count,
        ))

    # ── POST_DOCUMENT fallback: infer from BROKER REMUNERATION ──────────
    # Domain rule: BROKER REMUNERATION AND DEDUCTIONS is always exactly 1 page.
    # If POST DOCUMENT was NOT detected by regex but BROKER REMUNERATION was,
    # and BROKER REMUNERATION currently spans > 1 page, and SECURITY DETAILS
    # appears above it, then everything after BROKER REMUNERATION's first page
    # is POST_DOCUMENT content.
    post_doc_inferred = False
    if found.get("POST DOCUMENT") is None:
        broker_boundary = next(
            (b for b in boundaries if b.canonical_name == "BROKER REMUNERATION AND DEDUCTIONS" and b.status == "found"),
            None,
        )
        security_boundary = next(
            (b for b in boundaries if b.canonical_name == "SECURITY DETAILS" and b.status == "found"),
            None,
        )
        if (
            broker_boundary is not None
            and security_boundary is not None
            and broker_boundary.page_count is not None
            and broker_boundary.page_count > 1
            and security_boundary.start_page < broker_boundary.start_page
        ):
            old_end = broker_boundary.end_page
            broker_boundary.end_page = broker_boundary.start_page
            broker_boundary.page_count = 1

            post_start = broker_boundary.start_page + 1
            boundaries.append(SectionBoundary(
                canonical_name="POST_DOCUMENT",
                matched_text="(inferred — pages after BROKER REMUNERATION)",
                start_page=post_start,
                end_page=total_pages,
                status="found",
                page_count=total_pages - post_start + 1,
            ))
            post_doc_inferred = True
            logger.info(
                "POST_DOCUMENT inferred: BROKER REMUNERATION trimmed to page %d, "
                "POST_DOCUMENT = pages %d–%d (was BROKER %d–%d).",
                broker_boundary.start_page, post_start, total_pages,
                broker_boundary.start_page, old_end,
            )

    # Flag missing sections
    found_names = {name for name, _ in found_sections}
    for canonical_name in section_order:
        if canonical_name not in found_names:
            # Skip POST DOCUMENT if we already inferred it above
            if canonical_name == "POST DOCUMENT" and post_doc_inferred:
                continue
            logger.warning("Section NOT FOUND: '%s'", canonical_name)
            boundaries.append(SectionBoundary(
                canonical_name=canonical_name,
                matched_text="",
                start_page=None,
                end_page=None,
                status="not_found",
                page_count=None,
            ))

    # POST_DOCUMENT (regex-detected or pages remaining after last section)
    if found_sections and not post_doc_inferred:
        last_end = boundaries[-1].end_page or total_pages
        # Find the last found section's end_page
        found_boundaries = [b for b in boundaries if b.status == "found" and b.canonical_name != "PRE_DOCUMENT"]
        if found_boundaries:
            last_found_end = max(
                b.end_page for b in found_boundaries if b.end_page is not None
            )
            if last_found_end < total_pages:
                post_start = last_found_end + 1
                boundaries.append(SectionBoundary(
                    canonical_name="POST_DOCUMENT",
                    matched_text="(pages after last section)",
                    start_page=post_start,
                    end_page=total_pages,
                    status="found",
                    page_count=total_pages - post_start + 1,
                ))
            else:
                logger.info("No POST_DOCUMENT pages — last section ends on final page.")

    return boundaries


# ---------------------------------------------------------------------------
# Output writers
# ---------------------------------------------------------------------------
def write_json_output(
    boundaries: list[SectionBoundary],
    output_path: Path,
    pdf_name: str,
    total_pages: int,
) -> None:
    data = {
        "source_file": pdf_name,
        "total_pages": total_pages,
        "sections_found": sum(1 for b in boundaries if b.status == "found"),
        "sections_missing": sum(1 for b in boundaries if b.status == "not_found"),
        "boundaries": [asdict(b) for b in boundaries],
    }
    output_path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    logger.info("JSON written: %s", output_path)


def write_text_report(
    boundaries: list[SectionBoundary],
    output_path: Path,
    pdf_name: str,
    total_pages: int,
) -> None:
    lines: list[str] = []
    lines.append("=" * 65)
    lines.append("SECTION BOUNDARY REPORT")
    lines.append(f"Source:       {pdf_name}")
    lines.append(f"Total pages:  {total_pages}")
    lines.append(
        f"Found:        {sum(1 for b in boundaries if b.status == 'found')}"
    )
    lines.append(
        f"Not found:    {sum(1 for b in boundaries if b.status == 'not_found')}"
    )
    lines.append("=" * 65)
    lines.append("")

    for b in boundaries:
        if b.status == "found":
            lines.append(
                f"  ✅ {b.canonical_name:<45} "
                f"pages {b.start_page:>3} – {b.end_page:>3}  "
                f"({b.page_count} page{'s' if b.page_count != 1 else ''})"
            )
        else:
            lines.append(f"  ❌ {b.canonical_name:<45} NOT FOUND")

    lines.append("")
    lines.append("=" * 65)

    output_path.write_text("\n".join(lines), encoding="utf-8")
    logger.info("Report written: %s", output_path)


def print_terminal_summary(
    boundaries: list[SectionBoundary],
    pdf_name: str,
    total_pages: int,
) -> None:
    print("\n" + "=" * 65)
    print("SECTION BOUNDARY MAP")
    print(f"File:  {pdf_name}")
    print(f"Pages: {total_pages}")
    print("=" * 65)
    for b in boundaries:
        if b.status == "found":
            print(
                f"  [OK]  {b.canonical_name:<45} "
                f"pp {b.start_page:>3}-{b.end_page:<3}  "
                f"({b.page_count}p)"
            )
        else:
            print(f"  [--]  {b.canonical_name:<45} NOT FOUND")
    print("=" * 65 + "\n")


# ---------------------------------------------------------------------------
# Public API — used by phase4_extract.py
# ---------------------------------------------------------------------------
def get_section_boundaries(pdf_path: Path) -> list[SectionBoundary]:
    """
    Main public function — call this from phase4_extract.py.

    Args:
        pdf_path: Path to the PDF file

    Returns:
        Ordered list of SectionBoundary objects.
        Includes PRE_DOCUMENT and POST_DOCUMENT.
        Missing sections have status="not_found" and None page values.

    Raises:
        ValueError: If PDF cannot be opened
    """
    try:
        doc = fitz.open(str(pdf_path))
    except Exception as exc:
        raise ValueError(f"Cannot open PDF '{pdf_path}': {exc}") from exc

    total_pages = len(doc)
    logger.info("Scanning '%s' (%d pages) for section boundaries...", pdf_path.name, total_pages)

    bold_lines_per_page, all_bold_per_page = get_bold_lines_per_page(doc)
    doc.close()

    found = find_section_pages(bold_lines_per_page, total_pages, all_bold_per_page)
    boundaries = build_section_boundaries(found, total_pages)

    return boundaries


# ---------------------------------------------------------------------------
# Entry point — standalone usage
# ---------------------------------------------------------------------------
def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python pdf_section_finder.py <path_to_pdf>")
        print("Example: python pdf_section_finder.py test_docs/HISCOX-sample.pdf")
        sys.exit(1)

    pdf_path = Path(sys.argv[1])

    if not pdf_path.exists():
        print(f"Error: File not found: {pdf_path}")
        sys.exit(1)

    boundaries = get_section_boundaries(pdf_path)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    stem = pdf_path.stem

    write_json_output(
        boundaries,
        OUTPUT_DIR / f"{stem}_sections.json",
        pdf_path.name,
        sum(b.page_count or 0 for b in boundaries if b.canonical_name in ("PRE_DOCUMENT", "POST_DOCUMENT"))
        + sum(b.page_count or 0 for b in boundaries if b.status == "found" and b.canonical_name not in ("PRE_DOCUMENT", "POST_DOCUMENT")),
    )

    total_pages_calc = max(
        (b.end_page or 0) for b in boundaries if b.end_page is not None
    ) if boundaries else 0

    write_text_report(
        boundaries,
        OUTPUT_DIR / f"{stem}_sections.txt",
        pdf_path.name,
        total_pages_calc,
    )

    print_terminal_summary(boundaries, pdf_path.name, total_pages_calc)
    print(f"Output saved to: {OUTPUT_DIR.resolve()}")


if __name__ == "__main__":
    main()

"""
extract_bold_words.py
ProAI PDF Extract — Phase 4 Analysis Tool

Extracts all bold text from a PDF along with:
  - Page number
  - Font size
  - Font name
  - X position (left/centre/right classification)
  - Full text of the bold span
  - Whether whitespace exists below it in the left column

This gives us ground truth to validate what the AI model detects
versus what actually exists in the PDF visually.

Usage:
    python extract_bold_words.py <path_to_pdf>

Output:
    output/bold_analysis/<filename>_bold.json   — full structured data
    output/bold_analysis/<filename>_bold.csv    — spreadsheet-friendly
    output/bold_analysis/<filename>_bold.txt    — human-readable report

Dependencies:
    pymupdf (pip install pymupdf)
"""

from __future__ import annotations

import csv
import json
import logging
import sys
from dataclasses import dataclass, asdict
from pathlib import Path

import fitz  # pymupdf

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
logger = logging.getLogger("BoldExtractor")

OUTPUT_DIR = Path("output/bold_analysis")


# ---------------------------------------------------------------------------
# Data structure
# ---------------------------------------------------------------------------
@dataclass
class BoldSpan:
    page: int
    text: str
    font_name: str
    font_size: float
    font_size_rounded: float        # rounded to 1dp for grouping
    x0: float                       # left edge of text block
    y0: float                       # top edge of text block
    x1: float                       # right edge
    page_width: float               # full page width for position classification
    x_position: str                 # "left", "centre", "right"
    ends_with_colon: bool           # strong label indicator
    tier_guess: str                 # "label", "nested_section", or "top_section"


# ---------------------------------------------------------------------------
# Core extraction
# ---------------------------------------------------------------------------
def is_bold(font_name: str, font_flags: int) -> bool:
    """
    Detect bold fonts by name or flags.
    PyMuPDF sets bit 4 (value 16) of flags for bold.
    Also check font name as fallback.
    """
    if font_flags & 2**4:  # bit 4 = bold flag
        return True
    name_lower = font_name.lower()
    return any(indicator in name_lower for indicator in ["bold", "heavy", "black", "semibold", "demibold"])


def classify_x_position(x0: float, page_width: float) -> str:
    """Classify horizontal position as left, centre, or right."""
    left_boundary = page_width * 0.35
    right_boundary = page_width * 0.65
    if x0 < left_boundary:
        return "left"
    elif x0 < right_boundary:
        return "centre"
    else:
        return "right"


def span_text(span: dict) -> str:
    """Extract text from a rawdict span (uses chars when text is absent)."""
    text = span.get("text")
    if text:
        return text
    chars = span.get("chars", [])
    if not chars:
        return ""
    return "".join(ch.get("c", "") for ch in chars)


def guess_tier(span: dict, text: str, page_width: float, font_size: float, median_size: float) -> str:
    """
    Heuristic guess at tier based on visual properties.
    This is a guess — the model sees actual rendering, this is metadata only.

    Rules:
    - Large font (>= median + 2pt) + centred = top_section
    - Ends with colon OR left position with whitespace below = label
    - Everything else = nested_section
    """
    x0 = span.get("origin", (0, 0))[0]
    text = text.strip()
    x_pos = classify_x_position(x0, page_width)

    if font_size >= median_size + 2 and x_pos == "centre":
        return "top_section"
    if text.endswith(":") or x_pos == "left":
        return "label"
    return "nested_section"


def extract_bold_from_pdf(pdf_path: Path) -> list[BoldSpan]:
    """
    Extract all bold text spans from every page of the PDF.

    Returns:
        List of BoldSpan dataclass instances in document order.
    """
    logger.info("Opening PDF: %s", pdf_path.name)

    try:
        doc = fitz.open(str(pdf_path))
    except Exception as exc:
        raise ValueError(f"Cannot open PDF: {exc}") from exc

    total_pages = len(doc)
    logger.info("Total pages: %d", total_pages)

    all_spans: list[BoldSpan] = []

    # First pass — collect all font sizes to compute median
    all_sizes: list[float] = []
    for page in doc:
        blocks = page.get_text("rawdict", flags=fitz.TEXT_PRESERVE_WHITESPACE)["blocks"]
        for block in blocks:
            if block.get("type") != 0:  # type 0 = text
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    if is_bold(span.get("font", ""), span.get("flags", 0)):
                        all_sizes.append(round(span.get("size", 0), 1))

    median_size = sorted(all_sizes)[len(all_sizes) // 2] if all_sizes else 10.0
    logger.info("Median bold font size: %.1fpt", median_size)

    # Second pass — extract with full metadata
    for page_num, page in enumerate(doc, start=1):
        page_width = page.rect.width
        blocks = page.get_text("rawdict", flags=fitz.TEXT_PRESERVE_WHITESPACE)["blocks"]

        for block in blocks:
            if block.get("type") != 0:
                continue

            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    font_name = span.get("font", "")
                    font_flags = span.get("flags", 0)

                    if not is_bold(font_name, font_flags):
                        continue

                    text = span_text(span).strip()
                    if not text or len(text) < 2:  # skip single chars
                        continue

                    font_size = round(span.get("size", 0), 2)
                    font_size_rounded = round(font_size, 1)
                    bbox = span.get("bbox", (0, 0, 0, 0))
                    x0, y0, x1, _ = bbox
                    x_position = classify_x_position(x0, page_width)
                    ends_with_colon = text.endswith(":")
                    tier = guess_tier(span, text, page_width, font_size, median_size)

                    all_spans.append(BoldSpan(
                        page=page_num,
                        text=text,
                        font_name=font_name,
                        font_size=font_size,
                        font_size_rounded=font_size_rounded,
                        x0=round(x0, 1),
                        y0=round(y0, 1),
                        x1=round(x1, 1),
                        page_width=round(page_width, 1),
                        x_position=x_position,
                        ends_with_colon=ends_with_colon,
                        tier_guess=tier,
                    ))

    doc.close()
    logger.info("Found %d bold spans across %d pages.", len(all_spans), total_pages)
    return all_spans


# ---------------------------------------------------------------------------
# Output writers
# ---------------------------------------------------------------------------
def write_json(spans: list[BoldSpan], output_path: Path) -> None:
    """Write full structured data as JSON."""
    data = {
        "total_bold_spans": len(spans),
        "spans": [asdict(s) for s in spans],
    }
    output_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    logger.info("JSON written: %s", output_path)


def write_csv(spans: list[BoldSpan], output_path: Path) -> None:
    """Write as CSV for spreadsheet analysis."""
    if not spans:
        return
    fields = list(asdict(spans[0]).keys())
    with output_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for span in spans:
            writer.writerow(asdict(span))
    logger.info("CSV written: %s", output_path)


def write_report(spans: list[BoldSpan], output_path: Path, pdf_name: str) -> None:
    """Write human-readable report grouped by page."""
    lines: list[str] = []
    lines.append("=" * 70)
    lines.append(f"BOLD TEXT ANALYSIS REPORT")
    lines.append(f"Source: {pdf_name}")
    lines.append(f"Total bold spans: {len(spans)}")
    lines.append("=" * 70)

    # Group by page
    pages: dict[int, list[BoldSpan]] = {}
    for span in spans:
        pages.setdefault(span.page, []).append(span)

    # Unique font sizes summary
    sizes = sorted(set(s.font_size_rounded for s in spans), reverse=True)
    lines.append(f"\nFONT SIZES FOUND (bold only): {sizes}")
    lines.append("")

    for page_num in sorted(pages.keys()):
        page_spans = pages[page_num]
        lines.append(f"\n{'─' * 70}")
        lines.append(f"PAGE {page_num}  ({len(page_spans)} bold spans)")
        lines.append(f"{'─' * 70}")

        for s in page_spans:
            colon_marker = " [COLON→LABEL]" if s.ends_with_colon else ""
            tier_marker = f" [{s.tier_guess.upper()}]"
            lines.append(
                f"  {s.font_size_rounded:5.1f}pt  "
                f"{s.x_position:<8}  "
                f"x={s.x0:6.1f}  "
                f"{s.font_name:<30}  "
                f"{s.text}{colon_marker}{tier_marker}"
            )

    output_path.write_text("\n".join(lines), encoding="utf-8")
    logger.info("Report written: %s", output_path)


# ---------------------------------------------------------------------------
# Summary statistics
# ---------------------------------------------------------------------------
def print_summary(spans: list[BoldSpan]) -> None:
    """Print a quick summary to terminal for immediate review."""
    if not spans:
        print("No bold text found.")
        return

    labels = [s for s in spans if s.tier_guess == "label"]
    nested = [s for s in spans if s.tier_guess == "nested_section"]
    top = [s for s in spans if s.tier_guess == "top_section"]
    with_colon = [s for s in spans if s.ends_with_colon]

    sizes = sorted(set(s.font_size_rounded for s in spans), reverse=True)

    print("\n" + "=" * 60)
    print("BOLD TEXT SUMMARY")
    print("=" * 60)
    print(f"  Total bold spans:        {len(spans)}")
    print(f"  Ends with colon:         {len(with_colon)}  (strong label indicators)")
    print(f"  Tier guess — label:      {len(labels)}")
    print(f"  Tier guess — nested:     {len(nested)}")
    print(f"  Tier guess — top section:{len(top)}")
    print(f"  Font sizes found (pt):   {sizes}")
    print("=" * 60)
    print("\nFIRST 30 BOLD SPANS (in document order):")
    print(f"{'PAGE':<6} {'SIZE':<7} {'POSITION':<10} {'TIER':<16} TEXT")
    print("-" * 80)
    for s in spans[:30]:
        colon = ":" if s.ends_with_colon else " "
        print(
            f"  {s.page:<4} {s.font_size_rounded:<7.1f} {s.x_position:<10} "
            f"{s.tier_guess:<16} {s.text[:50]}{colon}"
        )
    if len(spans) > 30:
        print(f"  ... and {len(spans) - 30} more — see output files for full data")
    print()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python extract_bold_words.py <path_to_pdf>")
        print("Example: python extract_bold_words.py test_docs/HISCOX-sample.pdf")
        sys.exit(1)

    pdf_path = Path(sys.argv[1])

    if not pdf_path.exists():
        print(f"Error: File not found: {pdf_path}")
        sys.exit(1)

    # Extract
    spans = extract_bold_from_pdf(pdf_path)

    # Create output directory
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    stem = pdf_path.stem

    # Write all output formats
    write_json(spans, OUTPUT_DIR / f"{stem}_bold.json")
    write_csv(spans, OUTPUT_DIR / f"{stem}_bold.csv")
    write_report(spans, OUTPUT_DIR / f"{stem}_bold.txt", pdf_path.name)

    # Print summary to terminal
    print_summary(spans)

    print(f"Full output saved to: {OUTPUT_DIR.resolve()}")
    print(f"  {stem}_bold.json  — full structured data")
    print(f"  {stem}_bold.csv   — open in Excel for analysis")
    print(f"  {stem}_bold.txt   — human-readable page-by-page report")


if __name__ == "__main__":
    main()

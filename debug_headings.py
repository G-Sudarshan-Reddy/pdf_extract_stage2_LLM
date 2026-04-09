"""Diagnostic: dump bold headings with positions and check text search in combined_text."""
import pdfplumber
from collections import defaultdict
from pathlib import Path
import sys

_BOLD_HINTS = ("bold", "black", "heavy", "semibold", "demi")

def _is_bold_font(fontname: str) -> bool:
    return any(h in (fontname or "").lower() for h in _BOLD_HINTS)

pdf_path = Path("test_docs/HISCOX-#77288543-v1-SOUND_TRANSIT_Part1.pdf")
START, END = 31, 51
FOOTER = 80
Y_TOL = 2

# 1. Extract all bold headings with full position info
headings = []
with pdfplumber.open(str(pdf_path)) as pdf:
    for pnum in range(START, END + 1):
        page = pdf.pages[pnum - 1]
        body = page.within_bbox((0, 0, page.width, page.height - FOOTER))
        chars = body.chars
        lines = defaultdict(list)
        for ch in chars:
            y_center = (ch["top"] + ch["bottom"]) / 2
            y_key = round(y_center / Y_TOL) * Y_TOL
            lines[y_key].append(ch)
        
        for y_key in sorted(lines.keys()):
            line_chars = sorted(lines[y_key], key=lambda c: c["x0"])
            # Column split
            heading_chars = line_chars
            split_point = None
            for ci in range(1, len(line_chars)):
                gap = line_chars[ci]["x0"] - line_chars[ci-1].get("x1", line_chars[ci-1]["x0"] + 5)
                if gap > 15:
                    heading_chars = line_chars[:ci]
                    split_point = ci
                    break
            
            text = "".join(c["text"] for c in heading_chars).strip()
            full_text = "".join(c["text"] for c in line_chars).strip()
            
            if not text or len(text) < 3 or len(text) > 120:
                continue
            import re
            if re.match(r'^(\d+\.?\s|[a-z]\.?\s|[•–\-])', text):
                continue
            if text.rstrip().endswith('.'):
                continue
            letter_chars = [c for c in heading_chars if c["text"].isalpha()]
            if not letter_chars:
                continue
            if any(not _is_bold_font(c.get("fontname", "")) for c in letter_chars):
                continue
            
            sizes = [c["size"] for c in letter_chars]
            avg_size = round(sum(sizes) / len(sizes), 1)
            y_top = min(c["top"] for c in heading_chars)
            y_bottom = max(c["bottom"] for c in heading_chars)
            
            right_text = ""
            if split_point is not None:
                right_text = "".join(c["text"] for c in line_chars[split_point:]).strip()
            
            headings.append({
                "page": pnum,
                "text": text,
                "font_size": avg_size,
                "y": y_key,
                "y_top": y_top,
                "y_bottom": y_bottom,
                "full_line_text": full_text,
                "right_col_text": right_text[:60] if right_text else "",
                "x0": heading_chars[0]["x0"],
                "x1": heading_chars[-1].get("x1", heading_chars[-1]["x0"]+5),
            })

print("=" * 80)
print(f"BOLD HEADINGS found on pages {START}-{END}: {len(headings)}")
print("=" * 80)
for h in headings:
    marker = ""
    if h["right_col_text"]:
        marker = f"  | RIGHT: {h['right_col_text']}"
    print(f"  P{h['page']:2d} y={h['y']:6.1f} ({h['y_top']:.1f}-{h['y_bottom']:.1f}) "
          f" sz={h['font_size']:4.1f} x={h['x0']:.0f}-{h['x1']:.0f} "
          f"  [{h['text']}]{marker}")

# 2. Check merge candidates (same page, same size, gap < 50)
print("\n" + "=" * 80)
print("MERGE CANDIDATES (same page, same size, y_gap < 50):")
print("=" * 80)
for i in range(len(headings) - 1):
    h1 = headings[i]
    h2 = headings[i + 1]
    if h1["page"] == h2["page"] and abs(h1["font_size"] - h2["font_size"]) <= 0.5:
        gap = h2["y"] - h1["y"]
        if 0 < gap < 50:
            last_word = h1["text"].split()[-1].lower()
            first_char = h2["text"][0] if h2["text"] else ""
            print(f"  Gap={gap:.1f}  [{h1['text']}] + [{h2['text']}]  last_word='{last_word}' next_first='{first_char}'")

# 3. Check combined_text search
print("\n" + "=" * 80)
print("COMBINED TEXT SEARCH TEST:")
print("=" * 80)
combined_text = ""
page_offsets = {}
with pdfplumber.open(str(pdf_path)) as pdf:
    for pnum in range(START, END + 1):
        page_offsets[pnum] = len(combined_text)
        page = pdf.pages[pnum - 1]
        body_box = page.within_bbox((0, 0, page.width, page.height - FOOTER))
        page_text = body_box.extract_text() or ""
        combined_text += page_text + "\n"

for h in headings:
    pos = combined_text.find(h["text"])
    status = f"FOUND@{pos}" if pos != -1 else "NOT FOUND"
    if pos == -1:
        # Try with surrounding context
        page_start = page_offsets.get(h["page"], 0)
        snippet = combined_text[page_start:page_start + 500]
        # Show the first 200 chars of the page text for debugging
        print(f"  {status}: [{h['text']}] (page {h['page']})")
        # Find approximate location
        words = h["text"].split()
        if len(words) >= 2:
            first2 = " ".join(words[:2])
            approx = combined_text.find(first2, page_start)
            if approx != -1:
                context = combined_text[approx:approx+len(h["text"])+50]
                print(f"         first 2 words found @ {approx}: ...{repr(context[:100])}...")
    else:
        pass  # Don't print found ones to keep output short

# 4. Show page 39 chars around y=142-222 for Section 3 debug
print("\n" + "=" * 80)
print("PAGE 39 CHARS around y=100-250 (Section 3 debug):")
print("=" * 80)
with pdfplumber.open(str(pdf_path)) as pdf:
    page = pdf.pages[38]  # 0-indexed
    body = page.within_bbox((0, 0, page.width, page.height - FOOTER))
    chars = body.chars
    lines = defaultdict(list)
    for ch in chars:
        y_center = (ch["top"] + ch["bottom"]) / 2
        y_key = round(y_center / Y_TOL) * Y_TOL
        lines[y_key].append(ch)
    
    for y_key in sorted(lines.keys()):
        if 100 <= y_key <= 250:
            lc = sorted(lines[y_key], key=lambda c: c["x0"])
            text = "".join(c["text"] for c in lc)
            bold_chars = [c for c in lc if _is_bold_font(c.get("fontname", ""))]
            bold_text = "".join(c["text"] for c in bold_chars) if bold_chars else ""
            gaps = []
            for ci in range(1, len(lc)):
                g = lc[ci]["x0"] - lc[ci-1].get("x1", lc[ci-1]["x0"]+5)
                if g > 10:
                    gaps.append(f"gap={g:.0f}@i={ci}")
            gap_info = f"  GAPS: {', '.join(gaps)}" if gaps else ""
            sizes = list(set(round(c["size"], 1) for c in lc))
            print(f"  y={y_key:6.1f} sz={sizes} [{text}]  bold=[{bold_text}]{gap_info}")

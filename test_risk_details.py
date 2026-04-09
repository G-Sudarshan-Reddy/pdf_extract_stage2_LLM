"""Test RISK DETAILS extraction only + cross-validate against raw PDF text."""
import json
import sys
import fitz
from pathlib import Path

# Add current dir to path
sys.path.insert(0, ".")
from phase4_extract import (
    extract_section,
    render_pdf_pages_to_base64,
)
from pdf_section_finder import SectionBoundary

PDF_PATH = Path("test_docs/HISCOX-#77461237-v1-KENNEDY_WILSON_HOLDINGS_INC_Part1.pdf")

# 1. Render pages
print("Rendering pages...")
pages_b64 = render_pdf_pages_to_base64(PDF_PATH)

# 2. Create RISK DETAILS boundary
boundary = SectionBoundary(
    canonical_name="RISK DETAILS",
    matched_text="RISK DETAILS",
    start_page=2,
    end_page=66,
    status="found",
    page_count=65,
)

# 3. Extract RISK DETAILS only
print("\nExtracting RISK DETAILS...")
result = extract_section(PDF_PATH, boundary, pages_b64)

# 4. Get raw text for pages 2-9 (label pages only)
doc = fitz.open(str(PDF_PATH))
raw_label_text = ""
for pg in range(1, 9):  # 0-indexed, pages 2-9
    raw_label_text += doc[pg].get_text() + "\n"

# 5. Cross-validate each label
labels = result.get("validated_labels", {})
print(f"\n{'='*60}")
print(f"RISK DETAILS: {len(labels)} labels extracted")
print(f"{'='*60}\n")

for label_name, label_data in labels.items():
    if label_name.startswith("_"):
        continue
    value = label_data.get("value", "") if isinstance(label_data, dict) else label_data
    confidence = label_data.get("confidence", "") if isinstance(label_data, dict) else ""
    
    # Check if first 50 chars of value appear in raw text
    check_str = str(value)[:50].strip() if value else ""
    found = check_str in raw_label_text if check_str else False
    
    # Check if value seems truncated (doesn't end with sentence-ending punct)
    val_str = str(value).strip()
    ends_well = val_str and val_str[-1] in ".;)\"'0123456789"
    
    status = "OK" if found else "NOT_IN_RAW"
    if not ends_well:
        status += " | POSSIBLY_TRUNCATED"
    
    print(f"[{confidence}] {status}")
    print(f"  Label: {label_name}")
    print(f"  Value ({len(val_str)}c): {val_str[:150]}")
    if len(val_str) > 150:
        print(f"  ...ends: ...{val_str[-80:]}")
    print()

# 6. Specific check for (RE)INSURER CONTRACT DOCUMENTATION
print("=" * 60)
print("DETAILED CHECK: (RE)INSURER CONTRACT DOCUMENTATION")
print("=" * 60)
key = "(RE)INSURER CONTRACT DOCUMENTATION"
if key in labels:
    val = labels[key]
    value = val.get("value", "") if isinstance(val, dict) else val
    print(f"Extracted value ({len(str(value))}c):")
    print(str(value))
    print()
    
    # What the raw text says (pages 8-9)
    print("Raw PDF text on pages 8-9 for this label:")
    for pg in [7, 8]:  # 0-indexed
        text = doc[pg].get_text()
        if "contract document" in text.lower() or "Evidence of Cover" in text:
            lines = text.split("\n")
            for i, line in enumerate(lines):
                if "contract document" in line.lower() or "Evidence of Cover" in line or "(re)insured" in line.lower():
                    start = max(0, i-2)
                    end = min(len(lines), i+5)
                    print(f"  Page {pg+1}:")
                    for j in range(start, end):
                        print(f"    L{j}: {lines[j]}")
                    print()
else:
    print("  Key not found!")

# Save result for inspection
with open("output/RISK_DETAILS_TEST.json", "w", encoding="utf-8") as f:
    json.dump(result, f, indent=2, ensure_ascii=False)
print(f"\nFull result saved to output/RISK_DETAILS_TEST.json")

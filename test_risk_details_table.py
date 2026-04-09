"""
Quick test: extract ONLY the RISK DETAILS section for Cadillac Fairview
to verify table column alignment fix.
"""
import json
import sys
from pathlib import Path

# Ensure project dir is on path
sys.path.insert(0, str(Path(__file__).parent))

from pdf_section_finder import get_section_boundaries, SectionBoundary
from phase4_extract import extract_section, render_pdf_pages_to_base64

PDF = Path("test_docs/HISCOX-#77526221-v1-CADILLAC_FAIRVIEW_CORP_Part1.pdf")

def main():
    print("1) Detecting section boundaries...")
    boundaries = get_section_boundaries(PDF)
    risk_details = None
    for b in boundaries:
        if b.canonical_name == "RISK DETAILS":
            risk_details = b
            break

    if not risk_details or risk_details.status != "found":
        print("RISK DETAILS section not found!")
        return

    print(f"   RISK DETAILS: pages {risk_details.start_page}-{risk_details.end_page}")

    print("2) Rendering pages...")
    pages_b64 = render_pdf_pages_to_base64(PDF)

    print("3) Extracting RISK DETAILS section (AI call)...")
    result = extract_section(
        pdf_path=PDF,
        boundary=risk_details,
        pages_b64=pages_b64,
    )

    # Show tables
    tables = result.get("tables", [])
    print(f"\n=== {len(tables)} table(s) extracted ===")
    for ti, table in enumerate(tables):
        print(f"\nTable {ti}: {table.get('title', 'N/A')}")
        print(f"  Page range: {table.get('page_range')}")
        print(f"  Columns: {table.get('columns')}")
        rows = table.get("rows", [])
        print(f"  Rows ({len(rows)}):")
        for ri, row in enumerate(rows):
            print(f"    Row {ri}: {json.dumps(row, indent=None)}")
        totals = table.get("totals")
        if totals:
            print(f"  Totals: {json.dumps(totals, indent=None)}")

    # Save full result for inspection
    out_path = Path("output/test_risk_details_table_result.json")
    out_path.parent.mkdir(exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)
    print(f"\nFull result saved to: {out_path}")

if __name__ == "__main__":
    main()

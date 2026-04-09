"""Test _build_structured_wording across all 9 PDFs' POST_DOCUMENT sections."""
import json
import traceback
from pathlib import Path
from pdf_section_finder import get_section_boundaries
from phase4_extract import _build_structured_wording

test_docs = sorted(Path("test_docs").glob("*.pdf"))
print(f"Found {len(test_docs)} PDFs\n")

for pdf_path in test_docs:
    print(f"{'='*70}")
    print(f"PDF: {pdf_path.name}")
    try:
        boundaries = get_section_boundaries(pdf_path)
        # Find POST_DOCUMENT section
        post_doc = next((b for b in boundaries if "POST" in b.canonical_name and "DOCUMENT" in b.canonical_name), None)
        if not post_doc or post_doc.status != "found":
            print(f"  POST_DOCUMENT: not found")
            print()
            continue

        sp, ep = post_doc.start_page, post_doc.end_page
        page_span = ep - sp + 1
        print(f"  POST_DOCUMENT: pages {sp}-{ep} ({page_span} pages)")

        if page_span <= 5:
            print(f"  Skipping: only {page_span} pages (no policy wording expected)")
            print()
            continue

        result = _build_structured_wording(pdf_path, sp, ep)
        if result is None:
            print(f"  Result: None (no structured headings found)")
        else:
            top_keys = list(result.keys())
            total_entries = 0
            empty_entries = 0

            # simpler counting
            def _count(d):
                t, e = 0, 0
                for k, v in d.items():
                    t += 1
                    if isinstance(v, dict):
                        ct, ce = _count(v)
                        t += ct
                        e += ce
                    elif isinstance(v, str) and not v.strip():
                        e += 1
                return t, e

            total, empty = _count(result)
            print(f"  Top-level keys ({len(top_keys)}): {[k[:50] for k in top_keys[:6]]}{'...' if len(top_keys)>6 else ''}")
            print(f"  Total entries: {total}, Empty: {empty}")
            
            # Show body text stats for top-level keys
            for k in top_keys[:8]:
                v = result[k]
                if isinstance(v, dict):
                    print(f"    '{k[:45]}': dict({len(v)} sub-keys)")
                elif isinstance(v, str):
                    print(f"    '{k[:45]}': {len(v)} chars")

    except Exception as e:
        print(f"  ERROR: {e}")
        traceback.print_exc()
    print()

print("Done.")

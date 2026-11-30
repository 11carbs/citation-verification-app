"""Print compact bibliography samples from the local ten-paper PDF corpus."""

from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.document_conversion import convert_document
from src.handoff_bundle import build_handoff_bundle
from src.whole_paper import extract_whole_paper

folder = Path(sys.argv[1])
sys.stdout.reconfigure(encoding="utf-8")
for path in ([folder] if folder.is_file() else sorted(folder.glob("*.pdf"))):
    document = convert_document(path.read_bytes(), path.name)
    outcome = extract_whole_paper(document)
    bundle = build_handoff_bundle(document, outcome)
    titled = [ref for ref in outcome.references if ref.title]
    print("\n###", path.name, len(outcome.references), len(outcome.pairs),
          "titles", len(titled), "missing", len(outcome.references) - len(titled),
          "ready", len(bundle.ready_pairs), "review", len(bundle.review_pairs))
    if "--summary" in sys.argv:
        for index in sorted({0, len(outcome.references) // 3,
                             2 * len(outcome.references) // 3, len(outcome.references) - 1}):
            if outcome.references:
                ref = outcome.references[index]
                print("SAMPLE", ref.ref_id, ref.title, "|", ref.raw_text[:200])
        for ref in outcome.references:
            if not ref.title:
                print("MISSING", ref.ref_id, ref.raw_text[:140])
            if re.search(r"\b10\s+\.\s*1080", ref.raw_text):
                print("BROKEN_DOI", ref.ref_id, ref.raw_text[-120:])
            if ref.title and re.search(r"(?:https?://|^doi\b|^Available\b|^In Proceedings\b)", ref.title, re.I):
                print("SUSPECT_TITLE", ref.ref_id, ref.title)
        continue
    for ref in outcome.references[:5]:
        print(ref.ref_id, "|", ref.title, "|", ref.raw_text[:200])
    for ref in [ref for ref in outcome.references if not ref.title][:5]:
        print("MISSING", ref.ref_id, ref.raw_text[:200])
    for ref in outcome.references:
        if "10 .1080" in ref.raw_text or "10.1080" in ref.raw_text:
            print("DOI", ref.ref_id, ref.doi, ref.raw_text[-160:])
    for pair in outcome.pairs:
        if "papers [71]." in pair.claim_text or "10 .1080" in pair.claim_text:
            print("CLAIM", pair.claim_text[:300])
            for loc in pair.source_locations:
                print("LOCATION", loc)
                for block in [b for b in document.blocks
                              if b.page in {loc.page - 1, loc.page, loc.page + 1}][:20]:
                    print("BLOCK", block.page, block.block_id, block.bbox, block.markdown[-500:])

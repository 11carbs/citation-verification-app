import csv
from dataclasses import replace
from io import StringIO
import json

import pymupdf
import pytest
from streamlit.testing.v1 import AppTest

from jev_lab.config import defaults
from jev_lab.exports import comparison_csv, json_bytes
from jev_lab.offline import DemoProvider, demo_transport
from jev_lab.runner import Lab
from jev_lab.supplement import FrozenBatch, _select, inspect_pdf, make_plan, matching_references, run_comparison
from src.document_conversion import convert_pasted_paper
from src.handoff_bundle import build_handoff_bundle
from src.hybrid_retrieval import HybridRetriever, RetrievalCache, simulated_retrieval_transport
from src.schemas import EvidenceBasis
from src.stage_two_inputs import EvidenceSnapshot
from src.whole_paper import extract_whole_paper


TITLES = ("Orchard Pollination Methods", "Solar Telescope Measurements", "Archived Climate Samples")
CLAIMS = (
    "Orchard pollination by honeybees increased harvests [1].",
    "Almond blossoms retained measurable pollen after drought [1].",
    "Solar telescope measurements captured ultraviolet spectra [2].",
    "Archived climate samples contained detectable isotope markers [3].",
)


def source_pdf(title, identifier, terms):
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((65, 65), title, fontsize=16)
        page.insert_text((65, 90), identifier, fontsize=11)
        for index in range(20):
            term = terms[index % len(terms)]
            page.insert_text((65, 125 + index * 22),
                             f"{term} The team thoroughly documented repeated observations in experiment {index + 1}.",
                             fontsize=9)
        return pdf.tobytes()


class Provider(DemoProvider):
    def prepare(self, case):
        return replace(super().prepare(case), identity_status="crossref_doi")

    def retrieve(self, case, reference):
        if "Almond" in case.claim_text:
            return EvidenceSnapshot(EvidenceBasis.TITLE, reference.title)
        return super().retrieve(case, reference)


def create_batch(tmp_path):
    references = "\n".join(f'[{i}] W. Researcher, "{title}," Journal, 2024, doi: 10.1234/original{i}.'
                           for i, title in enumerate(TITLES, 1))
    document = convert_pasted_paper("\n\n".join((*CLAIMS, "References\n" + references)))
    bundle = build_handoff_bundle(document, extract_whole_paper(document))
    lab = Lab(tmp_path, json.loads(bundle.to_json_bytes()), simulated=True)

    def transport(endpoint, body):
        response = demo_transport(endpoint, body)
        question = response.payload["answers"].get("title_relevance")
        if question and "Climate" in body["state"]["title"]:
            choice = "unrelated"
            question.update(choice=choice, probabilities={"related": 0.0, "uncertain": 0.0, choice: 1.0})
        return response

    report = lab.run(defaults()[:3], 4, transport, Provider())
    saved, = lab.path.glob("results-*.json")
    original = saved.read_bytes()
    return saved, original, FrozenBatch.read(original), report


def test_multiple_pdfs_per_claim_and_frozen_results(tmp_path):
    saved, original, batch, _ = create_batch(tmp_path)
    source_cache = tmp_path / "fulltext-cache"
    source_cache.mkdir()
    marker = source_cache / "existing-cache"
    marker.write_text("unchanged", encoding="utf-8")
    first = inspect_pdf("misleading_name.pdf", source_pdf(TITLES[0], "DOI: 10.1234/original1",
                        ("Orchard honeybees increased pollination harvests.", "Almond blossoms retained pollen after drought.")))
    second = inspect_pdf("a.pdf", source_pdf(TITLES[1], "DOI: 10.1234/original2", ("Ultraviolet solar telescope spectra were recorded.",)))
    blocked = inspect_pdf("blocked.pdf", source_pdf(TITLES[2], "DOI: 10.1234/original3", ("Climate samples showed isotope markers.",)))
    uploads = [first, second, blocked]
    assignments = {item.digest: matching_references(batch, item)[0] for item in uploads}
    assert [ref for _, ref in assignments.values()] == ["ref_n_1", "ref_n_2", "ref_n_3"]
    retriever = HybridRetriever(simulated_retrieval_transport, RetrievalCache(None), simulated=True)
    plan = make_plan(batch, uploads, assignments, retriever=retriever)
    assert [item["status"] for item in plan[0]] == ["accepted", "accepted", "failed"]
    assert len(plan[1]) == 3
    sent = []

    def capture(endpoint, body):
        assert set(body["questions"]) == {"citation_support"}
        sent.append(body["state"])
        return demo_transport(endpoint, body)

    groups = ["jev-v1", "preset-v3"]
    report = run_comparison(tmp_path, batch, groups, plan, simulated=True, transport=capture)
    assert len(sent) == 6
    assert len(report["results"]) == 8 and report["summary"]["new_q1_calls"] == 0
    assert report["summary"]["coverage_improved"] == 2
    assert all(evidence["retrieval"]["version"] == "hybrid-fulltext-v2" for evidence in plan[1].values())
    assert any(call["step"] == "retrieval" and call["stage"] == "rerank" for call in report["api_calls"])
    assert len({state["evidence"] for state in sent if state["claim"] in set(CLAIMS[:2])}) == 2
    for row in report["results"]:
        assert row["q1"] == batch.snapshots[row["document_id"], row["pair_id"]]["q1"]
        if row["ref_id"] == "ref_n_3":
            assert row["before"] == row["after"] and "Q1" in row["reason"]
        else:
            assert row["evidence_after"]["acquisition"] == "manual_upload"
            assert row["evidence_after"]["text"] == row["after"]["model_result"]["input"]["evidence"]
    rerun = run_comparison(tmp_path, batch, groups, plan, simulated=True, transport=capture)
    assert rerun["results"] == report["results"] and len(sent) == 6
    parsed = list(csv.DictReader(StringIO(comparison_csv(report).decode("utf-8-sig"))))
    assert len(parsed) == 8 and parsed[0]["after_evidence"]
    assert saved.read_bytes() == original and marker.read_text(encoding="utf-8") == "unchanged"
    assert len(list(tmp_path.glob("supplements/*/checkpoint.sqlite3"))) == 1


def test_wrong_identifier_even_if_filename_and_title_match(tmp_path):
    _, _, batch, _ = create_batch(tmp_path)
    doc = inspect_pdf(TITLES[0] + ".pdf",
                      source_pdf(TITLES[0], "DOI: 10.1234/wrong1", ("Orchard honeybees create harvests.",)))
    ref = next(key for key in batch.references if key[1] == "ref_n_1")
    assert doc.fulltext.ok and not matching_references(batch, doc)
    plan = make_plan(batch, [doc], {doc.digest: ref})
    assert plan[0][0]["status"] == "failed" and not plan[1]
    report = run_comparison(tmp_path, batch, ["jev-v1"], plan, simulated=True)
    assert all(row["before"] == row["after"] for row in report["results"])
    assert all("未與已核實書目吻合" in row["reason"] for row in report["results"] if row["ref_id"] == "ref_n_1")
    assert not inspect_pdf("fake.pdf", b"not really PDF").fulltext.ok


def test_first_page_title_can_follow_a_header_and_wrap(tmp_path):
    _, _, batch, _ = create_batch(tmp_path)
    name = "arbitrary.pdf"
    split_title = "Publisher masthead\nOrchard Pollination\nMethods"
    terms = ("Orchard pollination by honeybees increased harvests.",)
    good = inspect_pdf(name, source_pdf(split_title, "DOI: 10.1234/original1", terms))
    assert [ref for _, ref in matching_references(batch, good)] == ["ref_n_1"]
    with pymupdf.open(stream=source_pdf(split_title, "DOI: 10.1234/different", terms), filetype="pdf") as pdf:
        pdf.new_page().insert_text((65, 80), "References\nhttps://doi.org/10.1234/original1")
        wrong = inspect_pdf(name, pdf.tobytes())
    assert not matching_references(batch, wrong)
    with pymupdf.open(stream=source_pdf(split_title, "DOI: 10.1234/different", terms), filetype="pdf") as pdf:
        pdf[0].insert_text((65, 630), "References\nhttps://doi.org/10.1234/original1")
        cited_on_first_page = inspect_pdf(name, pdf.tobytes())
    assert not matching_references(batch, cited_on_first_page)


def test_fulltext_preserved_by_default_and_duplicates_rejected(tmp_path):
    _, _, batch, _ = create_batch(tmp_path)
    ref = next(key for key in batch.references if key[1] == "ref_n_2")
    batch.references[ref][0]["evidence"]["fulltext_status"] = "got_full_text"
    a = inspect_pdf("a.pdf", source_pdf(TITLES[1], "DOI: 10.1234/original2", ("Solar telescope measurements were recorded.",)))
    b = inspect_pdf("b.pdf", source_pdf(TITLES[1], "DOI: 10.1234/original2", ("Ultraviolet spectra were recorded.",)))
    skipped = make_plan(batch, [a], {a.digest: ref})
    assert not skipped[1] and "已取得全文" in skipped[0][0]["reason"]
    assert make_plan(batch, [a], {a.digest: ref}, allow_existing=True)[1]
    duplicate = make_plan(batch, [a, b], {a.digest: ref, b.digest: ref}, allow_existing=True)
    assert not duplicate[1] and all("多個補件" in item["reason"] for item in duplicate[0])


def test_supplement_page_starts_from_saved_batch(tmp_path, monkeypatch):
    token = "a" * 32
    workspace = tmp_path / token
    create_batch(workspace)
    monkeypatch.setenv("JEV_LAB_OUTPUT_DIR", str(tmp_path))
    app = AppTest.from_string("from jev_lab.ui import render; render()", default_timeout=30)
    app.query_params["lab"] = token
    app.run()
    app.radio(key="lab_workspace").set_value("全文補傳比較").run()
    assert not app.exception and not app.error
    assert [u.label for u in app.file_uploader] == ["選擇多篇被引用文獻 PDF"]
    upload = source_pdf(TITLES[0], "DOI: 10.1234/original1",
                        ("Orchard honeybees increased pollination harvests.", "Almond blossoms retained pollen after drought."))
    app.file_uploader[0].set_value([("reference.pdf", upload, "application/pdf")]).run()
    next(b for b in app.button if b.label == "轉換 PDF 並找出候選書目").click().run()
    next(b for b in app.button if b.label == "執行／續跑補傳後 Q2").click().run()
    assert not app.exception and not app.error
    assert app.session_state["supp_result"][1]["summary"]["status_counts"]["rejudged"] == 6
    assert {d.label for d in app.get("download_button")} == {"下載比較 CSV", "下載比較 JSON"}


def test_mismatched_presets_are_not_offered(tmp_path):
    _, _, _, report = create_batch(tmp_path)
    report["settings"][1]["question"]["instructions"] = "Different prompt"
    batch = FrozenBatch.read(json_bytes(report))
    assert "preset-v2" not in batch.groups and "jev-v1" in batch.groups
    with pytest.raises(ValueError, match="模型版本"):
        run_comparison(tmp_path, batch, ["jev-v1"], ([], {}, {}), simulated=False)


def test_explicit_arxiv_version_requires_same_identifier_in_pdf(tmp_path):
    _, _, batch, _ = create_batch(tmp_path)
    original = next(iter(batch.snapshots.values()))
    snap = {**original, "reference": {"title": TITLES[0], "identity_status": "arxiv_id",
                                     "arxiv_id": "2401.01234v2", "version": "2401.01234v2"},
            "case": {**original["case"], "doi": "", "ref_raw": f"{TITLES[0]}, arXiv:2401.01234v2",
                     "url": "https://arxiv.org/abs/2401.01234v2"}}
    terms = ("Orchard honeybees increased pollination harvests.",)
    good = inspect_pdf("source.pdf", source_pdf(TITLES[0], "arXiv:2401.01234v2", terms))
    wrong = inspect_pdf("source.pdf", source_pdf(TITLES[0], "arXiv:2401.01234v1", terms))
    evidence, reason = _select(snap, good, False)
    assert evidence and not reason and evidence["source_version"] == "2401.01234v2"
    evidence, reason = _select(snap, wrong, False)
    assert evidence is None and "版次" in reason


def test_real_mode_model_mismatch_keeps_the_original_and_stops(tmp_path):
    _, _, _, report = create_batch(tmp_path)
    report["preparation"]["simulated"] = False
    report["api_calls"].append({"requested_model": "typesafe/jev-1.14",
                                "returned_model": "typesafe/jev-1.14-frozen", "cost_basis": "api_reported"})
    batch = FrozenBatch.read(json_bytes(report))
    upload = inspect_pdf("ref.pdf", source_pdf(TITLES[0], "DOI: 10.1234/original1",
                         ("Orchard honeybees increased pollination harvests.", "Almond blossoms retained pollen after drought.")))
    plan = make_plan(batch, [upload], {upload.digest: matching_references(batch, upload)[0]})
    calls = []

    def alternate_model(endpoint, body):
        calls.append(body)
        response = demo_transport(endpoint, body)
        response.payload["model"] = "typesafe/jev-1.14-different"
        return response

    result = run_comparison(tmp_path, batch, ["jev-v1"], plan, simulated=False, transport=alternate_model)
    assert len(calls) == 1 and result["summary"]["status_counts"]["model_mismatch"] == 1
    assert all(row["before"] == row["after"] for row in result["results"])

"""Corpus boundaries and gold leakage matter more than an invented mapping."""
from dataclasses import asdict
import json
from zipfile import ZipFile
import pytest

from src.stage_two_datasets import import_citation_integrity, read_dataset_inputs, write_import
from src.stage_two_inputs import CitationCase, read_inputs


def fixture_archive(path):
    with ZipFile(path, 'w') as archive:
        for split, pmc, label in [('Train', 'PMC1', 'ACCURATE'), ('Dev', 'PMC2', 'MISQUOTE'),
                                  ('Test', 'PMC3', 'NOT_SUBSTANTIATE')]:
            archive.writestr(f'annotations/{split}/references/001_{pmc}.txt',
                             '# An actual source\n\n## Abstract\nFull, unselected source content.')
            archive.writestr(f'annotations/{split}/citations/001_{pmc}/PMC9_1.json', json.dumps({
                'citing_paragraph': 'Original paragraph.', 'citation_context': [{'text': 'Original claim<|cit|>'}],
                'label': label, 'evidence_segments': [{'text': 'SECRET GOLD RATIONALE'}]}))


def test_official_split_and_gold_remain_separate(tmp_path):
    path = tmp_path/'annotations.zip'
    fixture_archive(path)
    inputs, gold, audit = import_citation_integrity(path)
    assert audit['rows'] == 3
    assert audit['reference_split_overlap'] == {'Train/Dev': [], 'Train/Test': [], 'Dev/Test': []}
    assert 'SECRET GOLD RATIONALE' not in json.dumps(inputs)
    assert 'SECRET GOLD RATIONALE' in json.dumps(gold)
    assert all(row['mapped_label'] is None for row in gold)
    write_import(tmp_path/'out', inputs, gold, audit)
    items = read_inputs([tmp_path/'out/model-inputs.test.json'])
    assert len(items) == 1 and items[0].case.claim_text == 'Original claim<|cit|>'
    assert items[0].reference is None and items[0].evidence is None
    with pytest.raises(ValueError, match='combine development'):
        read_inputs([tmp_path/'out/model-inputs.json'])


@pytest.mark.parametrize('field', ['native_label', 'mapped_label', 'label', 'explanation', 'evidence_segments'])
def test_injected_gold_is_not_model_input(field):
    case = CitationCase('doc', 'pair', 'ref', 'c', 'c', 'Claim', '[1]', 'Source', title='Source')
    payload = {'cases': [{'case': asdict(case), 'split': 'test', field: 'secret'}]}
    with pytest.raises(ValueError, match='Gold annotations'):
        read_dataset_inputs(payload)


def test_supplied_abstract_is_not_silently_admitted():
    case = CitationCase('doc', 'pair', 'ref', 'c', 'c', 'Claim', '[1]', 'Source', title='Source')
    item = read_dataset_inputs({'cases': [{'case': asdict(case), 'split': 'test',
                                          'provided_abstract': 'unverified gold-selected text'}]})[0]
    assert item.reference is None and item.evidence is None

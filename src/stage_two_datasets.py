"""Lossless public-corpus import. Native labels/rationales never enter model input.

Import is deliberately separate from label mapping: these corpora's annotation
tasks are not identical to our four-way evidence decision. No split is invented.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
import re
from zipfile import ZipFile

from defusedxml.ElementTree import fromstring

from src.stage_two_inputs import CitationCase, InputCase, MAX_CLAIM_CHARS, MAX_TITLE_CHARS


def read_xlsx(path: Path) -> list[dict[str, str]]:
    """Read the published single data sheet without spreadsheet-engine dependencies."""
    ns = {'s': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
    with ZipFile(path) as archive:
        strings = []
        if 'xl/sharedStrings.xml' in archive.namelist():
            strings = [''.join(node.itertext()) for node in
                       fromstring(archive.read('xl/sharedStrings.xml')).findall('s:si', ns)]
        root = fromstring(archive.read('xl/worksheets/sheet1.xml'))
        rows = []
        for node in root.findall('s:sheetData/s:row', ns):
            values = {}
            for cell in node.findall('s:c', ns):
                column = re.sub(r'\d', '', cell.attrib['r'])
                raw = cell.findtext('s:v', '', ns)
                if cell.attrib.get('t') == 's':
                    value = strings[int(raw)]
                elif cell.attrib.get('t') == 'inlineStr':
                    inline = cell.find('s:is', ns)
                    value = ''.join(inline.itertext()) if inline is not None else ''
                else:
                    value = raw
                values[column] = value
            if values:
                rows.append(values)
    if not rows:
        raise ValueError('Empty dataset worksheet')
    header = rows[0]
    if len(set(header.values())) != len(header):
        raise ValueError('Duplicate worksheet headers')
    return [{name: row.get(column, '') for column, name in header.items()} for row in rows[1:]]


def import_reference_errors(path: Path) -> tuple[list[dict], list[dict], dict]:
    rows = read_xlsx(path)
    inputs, gold = [], []
    required = ('Statement with Citation', 'Reference Article Title', 'Label')
    for number, row in enumerate(rows, 2):
        if any(not row.get(key, '').strip() for key in required):
            raise ValueError(f'Missing required dataset value in worksheet row {number}')
        identifier = f'RED:row:{number}'
        ref_doi = row.get('Reference Article DOI', '')
        title = row['Reference Article Title']
        citing_doi = row.get('Citing Article DOI', '')
        case = CitationCase('RED:' + (citing_doi or identifier), identifier,
            'doi:' + ref_doi if ref_doi else identifier + ':ref', identifier, identifier,
            row['Statement with Citation'], '[dataset citation]',
            f'"{title}"' + (f', doi:{ref_doi}' if ref_doi else ''), title=title, doi=ref_doi)
        inputs.append({'case': asdict(case), 'split': 'unspecified',
                       'origin': f'{path.name}:sheet1:row:{number}',
                       'citing_doi': citing_doi,
                       'citing_title': row.get('Citing Article Title', ''),
                       'provided_abstract': row.get('Reference Article Abstract', ''),
                       'abstract_admission': 'not_used_automatically; retrieve_or_verify_source_first'})
        gold.append({'pair_id': identifier, 'native_label': row['Label'],
                     'explanation': row.get('Explanation', ''), 'split': 'unspecified',
                     'mapping_status': 'requires_task_mapping', 'mapped_label': None})
    return inputs, gold, {'dataset': 'ReferenceErrorDetection', 'rows': len(inputs),
        'native_labels': dict(Counter(x['native_label'] for x in gold)), 'official_split': False,
        'citing_doi_count': sum(bool(x['citing_doi']) for x in inputs),
        'reference_doi_count': sum(bool(x['case']['doi']) for x in inputs),
        'abstract_count': sum(bool(x['provided_abstract'].strip()) for x in inputs),
        'year_fields': 'not supplied; no year inferred from DOI',
        'formal_evaluation_ready': False,
        'blockers': ['No published development/held-out split',
                     'Partial means minor error, not our partial support or insufficient evidence',
                     'Unsubstantiated conflates contradiction, unrelatedness and missing information']}


def import_citation_integrity(path: Path) -> tuple[list[dict], list[dict], dict]:
    inputs, gold = [], []
    reference_sets: dict[str, set[str]] = {}
    with ZipFile(path) as archive:
        names = set(archive.namelist())
        for split in ('Train', 'Dev', 'Test'):
            reference_sets[split] = set()
            for name in sorted(names):
                if not name.startswith(f'annotations/{split}/citations/') or not name.endswith('.json'):
                    continue
                row = json.loads(archive.read(name))
                ref_id = name.split('/')[-2]
                reference_sets[split].add(ref_id)
                source_path = f'annotations/{split}/references/{ref_id}.txt'
                text = archive.read(source_path).decode('utf-8-sig')
                title = text.splitlines()[0].lstrip('# ').strip()
                source_pmc = re.search(r'PMC\d+', ref_id)
                if not source_pmc or not title:
                    raise ValueError(f'Missing source identity: {source_path}')
                cited_url = f'https://pmc.ncbi.nlm.nih.gov/articles/{source_pmc[0]}/'
                citing_id = re.search(r'PMC\d+', Path(name).stem)
                identifier = 'CI:' + '/'.join(name.split('/')[2:])
                segments = row['citation_context']
                if not segments or any(not isinstance(s.get('text'), str) for s in segments):
                    raise ValueError(f'Invalid claim context: {name}')
                # Preserve the published segments verbatim; no claim simplification.
                claim = '\n'.join(s['text'] for s in segments)
                marker = row.get('marker_span', {}).get('text', '') or '<|cit|>'
                case = CitationCase('CI:' + (citing_id[0] if citing_id else Path(name).stem),
                    identifier, ref_id, identifier, identifier, claim, marker,
                    f'"{title}". {cited_url}', title=title, url=cited_url,
                    context=row.get('citing_paragraph', ''))
                inputs.append({'case': asdict(case), 'split': split.lower(), 'origin': name,
                    'claim_segments': [s['text'] for s in segments],
                    'full_source_archive_member': source_path,
                    'full_source_sha256': sha256(text.encode()).hexdigest(),
                    'source_identity': source_pmc[0],
                    'evidence_admission': 'complete_reference_document; never annotated evidence_segments'})
                gold.append({'pair_id': identifier, 'native_label': row['label'], 'split': split.lower(),
                    'evidence_segments': row.get('evidence_segments', []),
                    'mapping_status': 'requires_task_mapping', 'mapped_label': None})
    overlap = {f'{a}/{b}': sorted(reference_sets[a] & reference_sets[b])
               for a, b in (('Train', 'Dev'), ('Train', 'Test'), ('Dev', 'Test'))}
    return inputs, gold, {'dataset': 'Citation-Integrity', 'rows': len(inputs),
        'official_split': True,
        'splits': {split: {'rows': sum(x['split'] == split for x in gold),
                          'native_labels': dict(Counter(x['native_label'] for x in gold if x['split'] == split))}
                   for split in ('train', 'dev', 'test')},
        'reference_articles': {k.lower(): len(v) for k, v in reference_sets.items()},
        'reference_split_overlap': overlap,
        'year_fields': 'PMCID present; publication years require metadata lookup',
        'formal_evaluation_ready': False,
        'blockers': ['Quotation-integrity errors include provenance/etiquette outside current Q2 task',
                     'NOT_SUBSTANTIATE does not distinguish partial support from no usable evidence',
                     'Do not use multivers gold-selected evidence sentences as retrieved model evidence']}


def write_import(folder: Path, inputs: list[dict], gold: list[dict], audit: dict) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    ids = [row['case']['pair_id'] for row in inputs]
    if len(ids) != len(set(ids)):
        raise ValueError('Duplicate corpus pair IDs')
    for name, data in (('model-inputs.json', {'schema_version': 'citation-dataset-import.v1', 'cases': inputs}),
                       ('native-gold.json', gold), ('audit.json', audit)):
        (folder / name).write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    for split in sorted({row['split'] for row in inputs}):
        payload = {'schema_version': 'citation-dataset-import.v1',
                   'cases': [row for row in inputs if row['split'] == split]}
        (folder / f'model-inputs.{split}.json').write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def read_dataset_inputs(payload: dict) -> list[InputCase]:
    """Only unlabelled cases reach live source lookup; no supplied gold evidence."""
    rows = payload.get('cases')
    if not isinstance(rows, list) or not rows:
        raise ValueError('Dataset input must contain nonempty cases')
    if len({row.get('split') for row in rows if isinstance(row, dict)}) != 1:
        raise ValueError('Do not combine development and test inputs; choose a split-specific file')
    output = []
    for row in rows:
        if not isinstance(row, dict) or any(k in row for k in ('native_label', 'mapped_label', 'label',
                                                              'explanation', 'evidence_segments')):
            raise ValueError('Gold annotations must stay outside model input')
        raw = row.get('case')
        if not isinstance(raw, dict):
            raise ValueError('Missing dataset case')
        case = CitationCase(**raw)
        for key in ('document_id', 'pair_id', 'ref_id', 'claim_id', 'citation_group_id',
                    'claim_text', 'citation_marker', 'ref_raw', 'title'):
            if not isinstance(getattr(case, key), str) or not getattr(case, key).strip():
                raise ValueError(f'Invalid dataset case field: {key}')
        if case.match_status != 'matched' or case.error_message or case.candidate_ref_ids:
            raise ValueError('Invalid imported source pairing')
        if len(case.claim_text) > MAX_CLAIM_CHARS or len(case.title) > MAX_TITLE_CHARS:
            raise ValueError('Imported case exceeds model input limits')
        # Deliberately ignore provided_abstract and archive member names here.
        # The standard live provider still checks identity and obtains evidence.
        output.append(InputCase(case))
    return output

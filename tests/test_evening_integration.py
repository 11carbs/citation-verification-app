"""Integration of the latest evidence statuses; no network or model calls."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from src.fulltext_sources import FullTextResult, FullTextStatus
from src.adapters import ReferenceLookupResult
from src.schemas import EvidenceBasis, SourceStatus
from src.source_evidence import EvidenceResolver
from src.stage_two_evidence import LegacyEvidenceProvider, StageTwoFullTextCache
from src.stage_two_inputs import CitationCase, PreparedReference

CASE = CitationCase('doc', 'pair', 'ref_A', 'claim', 'group', 'A claim [A].', '[A]',
                    'Author, "A study," doi:10.1234/example.', title='A study', doi='10.1234/example')
REF = PreparedReference('A study', doi='10.1234/example', identity_status='crossref_doi', version='v1')


def provider(full, lookup=None):
    if lookup is None:
        def lookup(*args, **kwargs):
            pytest.fail('A retained landing abstract must not cause another abstract query')
    return LegacyEvidenceProvider(EvidenceResolver(SimpleNamespace(fetch=lambda meta: full),
        SimpleNamespace(lookup_with_metadata=lookup)))


def test_abstract_page_downgrades_and_preserves_provenance():
    full = FullTextResult(FullTextStatus.ABSTRACT_PAGE_ONLY, '# Abstract\nActual source abstract.',
                          'oa_html', 'https://doi.org/10.1234/example', 'builtin_html', 'not full text')
    result = provider(full).retrieve(CASE, REF)
    assert result.basis == EvidenceBasis.ABSTRACT
    assert result.fulltext_status == 'abstract_page_only'
    assert result.abstract_status == 'got_abstract_from_landing'
    assert result.source == 'oa_html' and result.text == full.markdown
    assert result.acquisition == 'live_abstract_page'


def test_downgraded_page_wrong_doi_is_not_used():
    full = FullTextResult(FullTextStatus.ABSTRACT_PAGE_ONLY, '# Abstract\nOther source.',
                          'oa_html', 'https://doi.org/10.1234/other')
    result = provider(full).retrieve(CASE, REF)
    assert result.basis == EvidenceBasis.UNAVAILABLE
    assert result.identity_status == 'source_mismatch'


def test_catalogue_is_not_abstract_and_still_looks_up():
    full = FullTextResult(FullTextStatus.TOO_SHORT, 'Catalog metadata', 'oa_html')
    calls = []
    def lookup(pair, meta, **kwargs):
        calls.append(pair)
        return ReferenceLookupResult(ref_number=pair.ref_number, title=meta.title,
                                     source_status=SourceStatus.NOT_FOUND)
    result = provider(full, lookup).retrieve(CASE, REF)
    assert len(calls) == 1 and result.basis == EvidenceBasis.TITLE
    assert 'Catalog metadata' not in result.text


def test_atomic_bridge_cache_uses_upstream_schema_and_invalidates_old(tmp_path):
    cache = StageTwoFullTextCache(tmp_path)
    full = FullTextResult(FullTextStatus.GOT_FULL_TEXT, 'Verified content ' * 100,
                          'oa_html', 'https://example.org/source', resolved_url='https://example.org/final')
    cache.put('key', full)
    actual = cache.get('key')
    assert actual is not None and actual.markdown == full.markdown
    assert actual.resolved_url == full.resolved_url
    text = cache._path('key').read_text(encoding='utf-8')
    import json
    old = json.loads(text)
    del old['schema']
    cache._path('key').write_text(json.dumps(old), encoding='utf-8')
    assert cache.get('key') is None


def test_large_publisher_record_with_repeated_bibtex_is_only_abstract():
    from src.fulltext_sources import Download, FullTextFetcher, _Run
    html = ('<div class="acl-abstract"><h5>Abstract</h5><p>Original official abstract.</p></div>'
            + '<h5>Export citation</h5><p>Repeated bibliographic description.</p>' * 200)
    result = FullTextFetcher(cache=None)._convert_html(
        Download(status=200, content_type='text/html', body=html.encode()),
        'https://publisher.example/2026.paper.100/', _Run(), source='oa_html')
    assert result.status is FullTextStatus.ABSTRACT_PAGE_ONLY
    assert 'Original official abstract.' in result.markdown
    assert 'Repeated bibliographic description' not in result.markdown


@pytest.mark.parametrize('locator,final', [
    ('https://repository.example/items/12345678-1234-1234-1234-123456789abc', ''),
    ('https://hdl.handle.net/123/456', 'https://repository.example/items/12345678-1234-1234-1234-123456789abc'),
])
def test_repository_item_record_without_explicit_abstract_is_not_fulltext(locator, final):
    from src.fulltext_sources import Download, FullTextFetcher, _Run
    html = '<article><h1>Record</h1><p>' + 'Catalog metadata. ' * 500 + '</p></article>'
    result = FullTextFetcher(cache=None)._convert_html(
        Download(status=200, content_type='text/html', body=html.encode(), resolved_url=final),
        locator, _Run(), source='oa_html')
    assert not result.ok and result.status is not FullTextStatus.ABSTRACT_PAGE_ONLY


def test_real_abstract_supersedes_earlier_download_or_converter_failure():
    from src.fulltext_sources import _Run
    run = _Run()
    run.keep(FullTextResult(FullTextStatus.TOO_SHORT, 'Catalogue'))
    run.keep(FullTextResult(FullTextStatus.NO_CONVERTER))
    abstract = FullTextResult(FullTextStatus.ABSTRACT_PAGE_ONLY, 'Actual abstract')
    run.keep(abstract)
    assert run.fallback is abstract


@pytest.mark.parametrize('has_abstract', [True, False])
def test_long_subscription_preview_is_not_fulltext_even_with_references(has_abstract):
    from src.fulltext_sources import _converted
    heading = '## Abstract' if has_abstract else '## Introduction'
    body = (f'# Study\n\n{heading}\nA summary.\n\n'
            'This is a preview of subscription content, to check access.\n\n'
            '## References\n' + 'Bibliographic citation.\n' * 400)
    result = _converted(body, 'oa_html', 'https://publisher.example/article', 'builtin_html', '')
    assert len(body) > 3000 and not result.ok
    if has_abstract:
        assert result.status is FullTextStatus.ABSTRACT_PAGE_ONLY
        assert result.markdown == '## Abstract\n\nA summary.'
        assert 'Bibliographic citation' not in result.markdown
    else:
        assert result.status is FullTextStatus.TOO_SHORT
    assert '訂閱預覽' in result.note


def test_real_full_article_with_subscription_footer_is_not_rejected():
    from src.fulltext_sources import _converted
    body = ('# Study\n\n## Introduction\n' + 'Actual methods and results. ' * 200
            + '\n## References\nCited sources.\nInstitutional subscriptions\n')
    result = _converted(body, 'oa_html', 'https://publisher.example/article', 'builtin_html', '')
    assert result.ok

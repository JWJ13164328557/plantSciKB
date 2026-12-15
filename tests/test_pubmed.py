# -*- coding: utf-8 -*-
import json


def test_parse_batch_xml(efetch_xml):
    import pubmed_client
    papers = {p['pmid']: p for p in pubmed_client.parse_pubmed_xml(efetch_xml)}
    assert set(papers) == {'40000001', '40000002', '40000003', '40000004'}
    p = papers['40000001']
    assert p['doi'] == '10.1093/PLCELL/KOAE001'            # 本文 DOI，不是参考文献
    assert p['title'].endswith('quiescent center identity')  # <i> 内文字不丢
    assert p['year'] == '2026' and p['pub_date'] == '2026-12'
    assert p['abstract'].startswith('BACKGROUND:')
    assert p['authors'][0] == 'Wei Zhang' and p['pmcid'] == 'PMC9990001'
    assert papers['40000002']['year'] == '2026'             # MedlineDate 回退
    assert p['is_plant'] and papers['40000003']['is_plant']


def test_esearch_uses_edat_and_post_body(fake_eutils):
    import pubmed_client
    ids = pubmed_client.esearch('("x"[Title/Abstract])', days=3, retmax=7)
    assert ids[0] == '40000001'
    ep, params = fake_eutils[-1]
    assert ep == 'esearch.fcgi'
    assert params['datetype'] == 'edat' and params['reldate'] == '3' and params['retmax'] == '7'


def test_esearch_pdat_keeps_legacy_clause(fake_eutils):
    import pubmed_client
    pubmed_client.esearch('q', days=2, date_field='pdat')
    assert '[Date - Publication]' in fake_eutils[-1][1]['term']


def test_efetch_batches(fake_eutils):
    import pubmed_client
    pubmed_client.efetch([str(i) for i in range(250)], batch=100)
    assert [ep for ep, _ in fake_eutils].count('efetch.fcgi') == 3


def test_retry_then_error(monkeypatch):
    import pubmed_client
    n = {'k': 0}

    def boom(endpoint, params, timeout=30):
        n['k'] += 1
        raise pubmed_client.PubMedError('HTTP 429')
    monkeypatch.setattr(pubmed_client, '_post', boom)
    monkeypatch.setattr(pubmed_client, '_throttle', lambda: None)
    monkeypatch.setattr(pubmed_client.time, 'sleep', lambda s: None)
    try:
        pubmed_client.esearch('q', days=1)
    except pubmed_client.PubMedError:
        pass
    else:
        raise AssertionError('should raise')
    assert n['k'] == 4      # 1 次 + 3 次重试

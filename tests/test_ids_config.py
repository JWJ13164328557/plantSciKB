# -*- coding: utf-8 -*-
import pytest

from conftest import write_page


def test_doi_key_normalizes_case_prefix_and_junk():
    from paper_ids import doi_key
    assert doi_key('10.1111/NPH.19000') == '10.1111/nph.19000'
    assert doi_key('https://doi.org/10.1111/nph.19000.') == '10.1111/nph.19000'
    assert doi_key('doi: 10.1093/hr/uhag117/8607838') == '10.1093/hr/uhag117'   # OUP 尾巴
    assert doi_key('10.1111/jipb') == ''        # 刊级 DOI 不参与去重
    assert doi_key('not a doi') == ''


def test_title_key_ignores_markup_and_case():
    from paper_ids import title_key
    a = title_key('A single-cell atlas of <i>Arabidopsis</i> root')
    b = title_key('A Single Cell Atlas of Arabidopsis Root.')
    assert a and a == b
    assert title_key('Short') == ''


def test_kbindex_finds_by_doi_pmid_title(kb):
    from paper_ids import KBIndex
    import os
    write_page(kb, 'p1', doi='10.1111/nph.19000', pmid='123',
               title='Drought stress and auxin signalling in Arabidopsis roots')
    idx = KBIndex(os.path.join(kb, 'concepts'))
    assert '10.1111/NPH.19000' in idx
    assert idx.find(pmid='123')[0] == 'pmid'
    assert idx.find(title='Drought Stress and Auxin Signalling in Arabidopsis Roots')[0] == 'title'
    assert idx.find(doi='10.1111/other')[0] == ''


def test_species_match_is_word_bounded():
    from species_registry import has_plant_species
    assert not has_plant_species('As shown in figure 2, the peak appears instead of spine')
    assert has_plant_species('Arabidopsis thaliana roots')
    assert has_plant_species('flowering time in leaves of tea')


def test_config_loads_and_builds_quoted_queries():
    import lit_config
    cfg = lit_config.reload()
    assert len(cfg['topics']) >= 10
    spatial = [t for t in lit_config.topics('pubmed') if t['id'] == 'spatial'][0]
    clause = lit_config.pubmed_topic_clause(spatial)
    assert '"spatial transcriptom*"[Title/Abstract]' in clause
    jt = [t for t in lit_config.topics('journal') if t['id'] == 'stress-immunity'][0]
    assert '"stress"[Title/Abstract]' in lit_config.pubmed_topic_clause(jt, 'journal')
    assert '"stress"[Title/Abstract]' not in lit_config.pubmed_topic_clause(jt, 'pubmed')


def test_journal_verdict_modes(monkeypatch):
    import lit_config
    assert lit_config.journal_verdict('The Plant cell')[0]
    assert lit_config.journal_verdict('Plant phenomics (Washington, D.C.)')[0]
    assert lit_config.is_core_journal('Molecular plant')
    ok, tier = lit_config.journal_verdict('Journal of Something Biological')
    assert ok and tier == 'keyword'
    cfg = lit_config.load()
    monkeypatch.setitem(cfg['journals'], 'filter_mode', 'strict')
    assert not lit_config.journal_verdict('Journal of Something Biological')[0]


def test_bad_config_is_rejected(tmp_path, monkeypatch):
    import lit_config
    bad = tmp_path / 'search.yaml'
    bad.write_text('topics:\n  - id: x\n    channels: [nope]\njournals: {filter_mode: weird}\n',
                   encoding='utf-8')
    monkeypatch.setenv('KB_SEARCH_CONFIG', str(bad))
    with pytest.raises(ValueError):
        lit_config.reload()
    monkeypatch.delenv('KB_SEARCH_CONFIG')
    lit_config.reload()

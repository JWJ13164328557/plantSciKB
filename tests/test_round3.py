# -*- coding: utf-8 -*-
"""真实库反馈（2026-12-13）：异常年份/缺失期刊回填、未归属主题画像。"""
import os
import sys

from conftest import REPO, write_page

sys.path.insert(0, os.path.join(REPO, 'tools'))


def _page(kb, slug, fm_extra, body_journal='', pmid='', doi=''):
    path = os.path.join(kb, 'concepts', 'papers', slug + '.md')
    with open(path, 'w', encoding='utf-8') as fh:
        fh.write('---\ntitle: "%s"\ncreated: 2026-01-01\ntype: concept\nthemes: []\n%s%s%s---\n\n# %s\n\n%s'
                 % (slug, ('pmid: %s\n' % pmid) if pmid else '', ('doi: %s\n' % doi) if doi else '',
                    fm_extra, slug, body_journal))
    return path


def test_implausible_year_is_excluded_and_flagged(kb):
    import kb_scan
    _page(kb, 'ms-y', 'journal: "Plant Cell"\nyear: "2031"\n', doi='10.1/y')
    p = kb_scan.scan_papers()[0]
    assert p['year'] == '' and p['year_raw'] == '2031'


def test_backfill_dry_run_then_apply(kb, monkeypatch):
    import backfill_metadata as bm
    import kb_scan
    a = _page(kb, 'daily-1', 'year: "2031"\n', pmid='1', doi='10.1/a')          # 年份异常 + 无期刊
    b = _page(kb, 'ms-b', 'journal: "Plant Cell"\n', doi='10.1/b')               # 只缺年份，无 PMID → Crossref
    _page(kb, 'ms-c', '', doi='10.1/c')                                          # 来源也给出不合理年份
    monkeypatch.setattr(bm, 'from_pubmed', lambda ids: {'1': {'journal': 'Nature Plants', 'year': '2024'}})
    cr = {'10.1/b': {'journal': 'The Plant Cell', 'year': '2023'},
          '10.1/c': {'journal': 'Plant Physiology', 'year': '2099'}}
    monkeypatch.setattr(bm, 'from_crossref', lambda doi: cr.get(doi))
    before = open(a, encoding='utf-8').read()
    assert bm.main(['--report', os.path.join(kb, 'r.tsv')]) == 0
    assert open(a, encoding='utf-8').read() == before                          # 预演不写
    rep = open(os.path.join(kb, 'r.tsv'), encoding='utf-8').read()
    assert 'source_implausible' in rep and 'dry-run' in rep
    assert bm.main(['--apply', '--report', os.path.join(kb, 'r.tsv')]) == 0
    ps = {p['slug']: p for p in kb_scan.scan_papers()}
    assert ps['daily-1']['journal'] == 'Nature Plants' and ps['daily-1']['year'] == '2024'
    assert ps['ms-b']['year'] == '2023' and ps['ms-b']['journal'] == 'Plant Cell'   # 已有期刊不覆盖
    assert ps['ms-c']['journal'] == 'Plant Physiology' and ps['ms-c']['year'] == ''   # 2099 不写
    assert 'metadata_backfill' in open(a, encoding='utf-8').read()
    assert os.listdir(os.path.join(kb, '_review', 'backup'))


def test_theme_gaps_suggests_keywords(kb):
    import kb_scan
    import theme_gaps
    for i in range(6):     # 已归属：含 "brassinosteroid signaling" 的都在激素主题
        write_page(kb, 'as-%d' % i, doi='10.1/as%d' % i, title='Brassinosteroid signaling controls growth %d' % i,
                   themes='[hormone-signaling]')
    for i in range(20):    # 未归属：同样提到 brassinosteroid；另有一批土壤微生物文章
        write_page(kb, 'un-%d' % i, doi='10.1/un%d' % i, themes='[]', journal='Soil Biology',
                   title=('Brassinosteroid signaling in barley %d' % i) if i < 8 else
                   ('Rhizosphere microbiome assembly in paddy soil %d' % i))
    R = theme_gaps.analyze(kb_scan.scan_papers(), top=40, min_docs=5, abstracts={})
    sug = {r['term']: r['suggestion'] for r in R['terms']}
    assert sug.get('brassinosteroid signaling', '').startswith('加入 hormone-signaling')
    assert '八主题外' in sug.get('rhizosphere microbiome', '')
    assert R['unassigned'] == 20 and R['journals'][0]['journal'] == 'Soil Biology'
    md = theme_gaps.render(R)
    assert '为什么没归属' in md and '示例标题' in md

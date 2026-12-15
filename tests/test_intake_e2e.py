# -*- coding: utf-8 -*-
"""端到端（离线）：PubMed 检索 → 闸门 → 入库 → 去重 → 统计 → 知识梳理。"""
import glob
import json
import os
import re

import yaml

from conftest import write_page


def _fm(path):
    text = open(path, encoding='utf-8').read()
    return yaml.safe_load(text.split('---')[1])


def test_daily_update_imports_and_dedups(kb, fake_eutils):
    import daily_update
    write_page(kb, 'old', doi='10.1111/nph.19000', title='Older page with same DOI lower-case')
    rc = daily_update.main(['--import', '--days', '1', '--max', '10'])
    assert rc == 0
    pages = sorted(os.path.basename(p) for p in glob.glob(os.path.join(kb, 'concepts/papers/*.md')))
    assert 'daily-40000001.md' in pages and 'daily-40000003.md' in pages
    assert 'daily-40000002.md' not in pages            # 小鼠结肠炎：非植物研究对象
    assert 'daily-40000004.md' not in pages            # DOI 大小写不同的重复
    fm = _fm(os.path.join(kb, 'concepts/papers/daily-40000001.md'))   # 标题含冒号，YAML 仍合法
    assert fm['title'].startswith('A single-cell atlas') and ':' in fm['title']
    assert fm['journal'] == 'The Plant cell' and str(fm['year']) == '2026'
    assert fm['themes'], '入库即写主题'
    assert os.path.exists(os.path.join(kb, 'raw/articles/daily-40000001.md'))
    report = open(os.path.join(kb, 'daily_report.md'), encoding='utf-8').read()
    assert '漏斗对账：合计等于检索数' in report
    m_ret = re.search(r'检索:\s*(\d+)', report)
    m_tot = re.search(r'\|\s*合计\s*\|\s*(\d+)\s*\|', report)
    assert m_ret.group(1) == m_tot.group(1) == '4'

    # 再跑一次：已在库的 PMID 不再抓取，也不会新增页面
    n_calls_before = len(fake_eutils)
    assert daily_update.main(['--import', '--days', '1']) == 0
    pages2 = glob.glob(os.path.join(kb, 'concepts/papers/*.md'))
    assert len(pages2) == len(pages)
    efetch_ids = [p['id'] for ep, p in fake_eutils[n_calls_before:] if ep == 'efetch.fcgi']
    assert all('40000001' not in ids for ids in efetch_ids)


def test_all_queries_failing_exits_nonzero(kb, monkeypatch):
    import daily_update
    import pubmed_client

    def down(*a, **k):
        raise pubmed_client.PubMedError('network down')
    monkeypatch.setattr(pubmed_client, 'esearch', down)
    assert daily_update.main(['--days', '1']) == 4


def test_multisource_intake_shares_gates_and_dedup(kb):
    import paper_intake
    write_page(kb, 'x', doi='10.1093/plphys/kiae123', title='Something already here in the KB')
    cands = [
        {'doi': '10.1093/PLPHYS/KIAE123', 'title': 'dup by doi case', 'abstract': '', 'journal': 'Plant Physiology'},
        {'doi': 'https://doi.org/10.1038/s41477-026-00001-1', 'source': 'crossref',
         'title': 'Auxin transport controls lateral root development in Arabidopsis thaliana: a PIN story',
         'abstract': 'Lateral root development in Arabidopsis requires auxin. pin3 mutant seedlings showed '
                     'fewer lateral roots and PIN3 overexpression increased root branching.',
         'journal': 'Nature Plants', 'year': '2026', 'authors': [{'name': 'A B'}]},
        {'doi': '10.1016/j.foo.2026.1', 'title': 'Broiler chicken growth performance with herbal feed',
         'abstract': 'Broiler chickens fed plant extract showed improved weight gain and serum lipid profile.',
         'journal': 'Poultry Science'},
    ]
    st = paper_intake.import_papers(cands, 'multisource', log=lambda *_: None)
    assert st['dup_existing'] == 1 and st['imported'] == 1
    page = glob.glob(os.path.join(kb, 'concepts/papers/ms-*.md'))[0]
    fm = _fm(page)
    assert fm['source'] == 'multisource' and fm['journal'] == 'Nature Plants'
    assert fm['doi'] == 'https://doi.org/10.1038/s41477-026-00001-1' or 's41477' in fm['doi']


def test_stats_and_digest(kb, fake_eutils):
    import daily_update
    import literature_stats
    import knowledge_digest
    assert daily_update.main(['--import', '--days', '1']) == 0
    # 造一条证据 + 一份全文，验证覆盖率与知识梳理
    open(os.path.join(kb, 'raw/papers/fulltext/10.1093_plphys_kiae123.txt'), 'w').write('full text')
    ev = os.path.join(kb, 'evidence', 'ev-1.md')
    with open(ev, 'w', encoding='utf-8') as fh:
        fh.write('---\ntitle: "x"\ncreated: 2026-12-12\ntype: evidence\nthemes: [stress-immunity]\n'
                 'source: "[[daily-40000003]]"\ndoi: "10.1093/plphys/kiae123"\nspecies: ["Oryza sativa"]\n'
                 'primary_species: "Oryza sativa"\nevidence_type: "genetic perturbation"\n'
                 'claim_role: "finding"\ngenes: [OsHKT1;5]\ncompounds: [abscisic acid]\n---\n\n'
                 '# x\n\n## Claim\nCRISPR knockout of OsHKT1;5 reduced salt tolerance.\n\n## Source\n')
    assert literature_stats.main(['--out', os.path.join(kb, 'reports')]) == 0
    summary = json.load(open(os.path.join(kb, 'reports/stats/summary.json'), encoding='utf-8'))
    assert summary['totals']['papers'] == 3   # 40000001/3/4（无既有页时 4 也入库）
    assert summary['totals']['fulltext'] == 1
    assert summary['totals']['evidence'] == 1
    md = open(os.path.join(kb, 'reports/literature_stats.md'), encoding='utf-8').read()
    assert '按期刊' in md and 'The Plant cell' in md
    assert os.path.exists(os.path.join(kb, 'reports/stats/journal_theme_matrix.csv'))

    assert knowledge_digest.main(['--out', os.path.join(kb, 'reports')]) == 0
    dg = open(os.path.join(kb, 'reports/knowledge_digest.md'), encoding='utf-8').read()
    assert 'OsHKT1;5' in dg and '[[daily-40000003]]' in dg and '遗传扰动' in dg
    assert os.path.exists(os.path.join(kb, 'reports/digest/stress-immunity.md'))


def test_duplicate_detection(kb):
    import kb_scan
    import literature_stats
    write_page(kb, 'a', doi='10.1/abc.1', title='Same paper imported twice under two names')
    write_page(kb, 'b', doi='10.1/ABC.1', title='Same paper imported twice under two names')
    S = literature_stats.compute(kb_scan.scan_papers(), [])
    assert S['totals']['duplicate_groups'] == 1

# -*- coding: utf-8 -*-
"""第二轮新增：SQLite 缓存、NLM 期刊校验（离线回放）、ISSN 检索子句、运行对比、Sci-Hub 已移除。"""
import json
import re
import os
import subprocess
import sys
import time

from conftest import REPO, write_page

sys.path.insert(0, os.path.join(REPO, 'tools'))


def test_kb_index_incremental(kb):
    import kb_scan
    write_page(kb, 'ms-a', doi='10.1/a', title='A', themes='[hormone-signaling]')
    write_page(kb, 'ms-b', doi='10.1/b', title='B')
    assert len(kb_scan.scan_papers()) == 2 and kb_scan.LAST_PARSED['paper'] == 2
    assert len(kb_scan.scan_papers()) == 2 and kb_scan.LAST_PARSED['paper'] == 0     # 全部命中缓存
    time.sleep(0.01)
    write_page(kb, 'ms-a', doi='10.1/a', title='A changed title', themes='[hormone-signaling]')
    os.remove(os.path.join(kb, 'concepts', 'papers', 'ms-b.md'))
    ps = kb_scan.scan_papers()
    assert [p['title'] for p in ps] == ['A changed title'] and kb_scan.LAST_PARSED['paper'] == 1
    import kb_index
    con = kb_index.connect()
    assert con.execute('SELECT COUNT(*) FROM papers').fetchone()[0] == 1
    con.close()


def test_kb_index_off_gives_same_result(kb, monkeypatch):
    import kb_scan
    write_page(kb, 'ms-a', doi='10.1/a', title='A')
    on = kb_scan.scan_papers()
    monkeypatch.setenv('KB_INDEX', 'off')
    off = kb_scan.scan_papers()
    assert on == off


NLM_SEARCH = {'Nature Plants': ['1'], 'Plant Cell': ['2', '3'], 'Nonexistent Journal': []}
NLM_SUMMARY = {
    '1': {'nlmuniqueid': '101651677', 'medlineta': 'Nat Plants', 'titlemainlist': [{'title': 'Nature plants.'}],
          'issnlist': [{'issn': '2055-0278', 'issntype': 'Electronic'}]},
    '2': {'nlmuniqueid': '9208688', 'medlineta': 'Plant Cell', 'titlemainlist': [{'title': 'The Plant cell.'}],
          'issnlist': [{'issn': '1040-4651', 'issntype': 'Print'}, {'issn': '1532-298X', 'issntype': 'Electronic'}]},
    '3': {'nlmuniqueid': '1', 'medlineta': 'Plant Cell Rep', 'titlemainlist': [{'title': 'Plant cell reports.'}],
          'issnlist': [{'issn': '0721-7714', 'issntype': 'Print'}]},
}


def _fake_nlm(monkeypatch):
    import pubmed_client

    def _post(endpoint, params, timeout=30):
        assert params['db'] == 'nlmcatalog'
        if endpoint == 'esearch.fcgi':
            name = params['term'].split('"')[1]
            return json.dumps({'esearchresult': {'idlist': NLM_SEARCH.get(name, [])}})
        ids = params['id'].split(',')
        return json.dumps({'result': dict({'uids': ids}, **{i: NLM_SUMMARY[i] for i in ids})})
    monkeypatch.setattr(pubmed_client, '_post', _post)
    monkeypatch.setattr(pubmed_client, '_throttle', lambda: None)


def test_validate_journals_offline(kb, monkeypatch):
    import validate_journals as vj
    _fake_nlm(monkeypatch)
    r = vj.lookup('Nature Plants')
    assert r['status'] == 'ok' and r['issn'] == '2055-0278' and r['medline_ta'] == 'Nat Plants'
    r = vj.lookup('Plant Cell')            # 两个候选，但 MedlineTA 精确匹配 → 唯一
    assert r['status'] == 'ok' and r['issn'] == '1040-4651'
    assert vj.lookup('Nonexistent Journal')['status'] == 'not_found'


def test_journal_clause_prefers_issn(kb, tmp_path, monkeypatch):
    import shutil
    import lit_config
    cfg = tmp_path / 'search.yaml'
    shutil.copy(lit_config.config_path(), cfg)
    (tmp_path / 'journal_issn.json').write_text(json.dumps(
        {'journals': {'Nature Plants': {'status': 'ok', 'issn': '2055-0278'}}}), encoding='utf-8')
    monkeypatch.setenv('KB_SEARCH_CONFIG', str(cfg))
    lit_config.reload()
    try:
        assert lit_config.config_path() == str(cfg)
        import journal_focus_search as jf
        clause = jf.journal_or_clause(['Nature Plants', 'Molecular Plant'])
        assert '"2055-0278"[is]' in clause and '"Molecular Plant"[Journal]' in clause
    finally:
        monkeypatch.delenv('KB_SEARCH_CONFIG')
        lit_config.reload()


def test_compare_runs_two_bases(kb, tmp_path):
    for name, n in (('old', 3), ('new', 5)):
        d = tmp_path / name / 'reports' / 'stats'
        d.mkdir(parents=True)
        (d / 'summary.json').write_text(json.dumps({
            'totals': {'papers': n}, 'themes': [{'theme': 't', 'title': 'T', 'papers': n, 'evidence': 1}],
            'journal_top': [{'journal': 'J', 'papers': n}]}), encoding='utf-8')
    r = subprocess.run([sys.executable, '-I', os.path.join(REPO, 'tools', 'compare_runs.py'),
                        '--bases', str(tmp_path / 'old'), str(tmp_path / 'new')],
                       capture_output=True, text=True, env=dict(os.environ, KB_BASE=kb))
    assert r.returncode == 0, r.stderr
    assert '| papers | 3 | 5 | +2 |' in r.stdout


def test_scihub_removed():
    hits = []
    for root, _dirs, files in os.walk(REPO):
        if '.git' in root or 'tests' in root:
            continue
        for f in files:
            if f.endswith(('.py', '.sh', '.yaml', '.json')):
                txt = open(os.path.join(root, f), encoding='utf-8', errors='ignore').read().lower()
                # 允许说明性文字（"不接 Sci-Hub"）与历史目录名；不允许域名、开关和下载函数
                if re.search(r'sci-hub\.[a-z]{2,}|[-_.]scihub\b|scihub\s*=|def \w*scihub|scihub\w*\(', txt):
                    hits.append(f)
    assert not hits, hits

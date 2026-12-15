# -*- coding: utf-8 -*-
"""第五轮：全文获取（统一定位器 / 台账复查 / 投放目录 / 缺口报告）与摘要级降级。全部离线，HTTP 用假对象。"""
import datetime as dt
import io
import json
import os
import subprocess
import sys

import pytest

from conftest import SCRIPTS, write_page

import fulltext_locate as fl

TODAY = dt.date.today().isoformat()
DOI = '10.1111/nph.70001'
TITLE = 'Jasmonate signalling controls root hair elongation in Arabidopsis thaliana seedlings'

ABSTRACT = (
    'Root hairs increase the absorptive surface of roots and respond to hormones. However, the mechanism '
    'linking jasmonate to root hair growth remains unclear. Here we show that MYC2 directly activates RSL4 '
    'expression to promote root hair elongation in Arabidopsis thaliana. Loss of MYC2 reduced root hair length '
    'by 40% under jasmonate treatment. Our results suggest that the MYC2-RSL4 module integrates hormone signals '
    'to shape root architecture.')

JATS = (b'<?xml version="1.0"?><article><front><article-meta><title-group><article-title>Preprint title'
        b'</article-title></title-group><abstract><p>' + b'Abstract text about roots. ' * 5 + b'</p></abstract>'
        b'</article-meta></front><body>'
        b'<sec><title>Introduction</title><p>' + b'Jasmonate regulates many processes in plants and roots. ' * 15 +
        b'</p></sec><sec><title>Results</title><p>' + b'We found that MYC2 binds the RSL4 promoter directly. ' * 15 +
        b'</p></sec></body></article>')


def make_pdf(text, pad=0):
    fitz = pytest.importorskip('fitz')
    doc = fitz.open()
    page = doc.new_page()
    page.insert_textbox(fitz.Rect(40, 40, 560, 800), text, fontsize=9)
    data = doc.tobytes()
    doc.close()
    return data + (b'%' + b'x' * pad + b'\n' if pad else b'')


class FakeHttp(object):
    """按 URL 子串返回预置响应；记录请求（含请求头）。"""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get(self, url, headers=None, timeout=40, max_bytes=None):
        self.calls.append((url, dict(headers or {})))
        for key, val in self.routes.items():
            if key in url:
                if isinstance(val, int):
                    return fl.Resp(val, url, b'', '')
                if isinstance(val, (dict, list)):
                    return fl.Resp(200, url, json.dumps(val).encode(), 'application/json')
                return fl.Resp(200, url, val, '')
        return fl.Resp(404, url, b'', '')


@pytest.fixture
def small_pdf(monkeypatch):
    monkeypatch.setattr(fl, 'MIN_PDF_BYTES', 300)


def _led():
    return {'dois': {}, 'meta': {}}


# ─────────────────────────── 通道链 ───────────────────────────
def test_chain_falls_through_to_openalex_preprint(kb, small_pdf):
    pdf = make_pdf('%s\nhttps://doi.org/%s\nResults ...' % (TITLE, DOI))
    http = FakeHttp({
        'europepmc/webservices/rest/search': {'resultList': {'result': [{}]}},   # 无 PMCID
        'api.openalex.org': {'best_oa_location': None, 'locations': [
            {'is_oa': True, 'pdf_url': 'https://repo.example.org/preprint.pdf', 'source': {'type': 'repository'}}]},
        'repo.example.org/preprint.pdf': pdf,
    })
    led = _led()
    res = fl.locate([{'doi': DOI, 'title': TITLE}], ['epmc', 'unpaywall', 'openalex'], led,
                    http=http, env={'mailto': ''}, today=TODAY)
    assert [(d, ch) for d, ch, _ in res['ok']] == [(DOI, 'openalex')]
    assert os.path.exists(os.path.join(fl.PDF_DIR, 'nph.70001.pdf'.join(['10.1111_', ''])))
    rec = led['dois'][DOI]
    assert rec['channels']['epmc']['reason'] == 'no_pmc'
    # 无邮箱：Unpaywall 本次根本不试、不写台账 → 配好邮箱后立即补查（旧 bug：记为已查、永不复查）
    assert 'unpaywall' not in rec['channels'] and ('unpaywall', '未设置 KB_CONTACT_EMAIL') in res['dropped']
    assert fl.channel_due(led, DOI, 'unpaywall', TODAY)
    assert fl.load_sources()[DOI]['channel'] == 'openalex'


def test_recheck_schedule(kb):
    led = _led()
    fl.record(led, DOI, 'openalex', 'no_oa', TODAY)
    fl.record(led, DOI, 'epmc', 'net_URLError', TODAY)
    fl.record(led, DOI, 'unpaywall', 'skip_no_email', TODAY)
    later = lambda n: (dt.date.today() + dt.timedelta(days=n)).isoformat()
    assert not fl.channel_due(led, DOI, 'openalex', later(44))
    assert fl.channel_due(led, DOI, 'openalex', later(45))          # 无 OA 的结论 45 天后复查
    assert not fl.channel_due(led, DOI, 'epmc', later(1)) and fl.channel_due(led, DOI, 'epmc', later(2))
    assert fl.channel_due(led, DOI, 'unpaywall', TODAY)
    fl.record(led, DOI, 'biorxiv', 'ok', TODAY)
    assert not fl.channel_due(led, DOI, 'biorxiv', later(999))


def test_unpaywall_rejects_pdf_of_another_paper(kb, small_pdf):
    wrong = make_pdf('A completely different study of maize kernel starch\n10.1016/j.other.2020.1')
    http = FakeHttp({'api.unpaywall.org': {'is_oa': True, 'best_oa_location': {
        'url_for_pdf': 'https://pub.example.org/x.pdf', 'host_type': 'publisher'}, 'oa_locations': []},
        'pub.example.org/x.pdf': wrong})
    got, why = fl.ch_unpaywall(http, {'doi': DOI, 'title': TITLE}, {'mailto': 'lab@uni.example.edu'})
    assert got is None and why == 'pdf_mismatch'
    assert 'email=lab%40uni.example.edu' in http.calls[0][0]


def test_biorxiv_published_doi_to_preprint_jats(kb):
    http = FakeHttp({
        'api.biorxiv.org/pubs/biorxiv/': {'collection': [{'preprint_doi': '10.1101/2024.01.02.123456',
                                                          'published_doi': DOI}]},
        'api.biorxiv.org/details/biorxiv/': {'collection': [
            {'version': '1', 'jatsxml': 'https://www.biorxiv.org/content/early/v1.source.xml'},
            {'version': '2', 'jatsxml': 'https://www.biorxiv.org/content/early/v2.source.xml'}]},
        'v2.source.xml': JATS,
    })
    led = _led()
    res = fl.locate([{'doi': DOI, 'title': TITLE}], ['biorxiv'], led, http=http, env={'mailto': ''}, today=TODAY)
    assert res['by_channel'] == {'biorxiv': 1}
    txt = open(os.path.join(fl.TXT_DIR, '10.1111_nph.70001.txt'), encoding='utf-8').read()
    assert '## Results' in txt and 'biorxiv preprint 10.1101/2024.01.02.123456' in txt
    assert any('v2.source.xml' in u for u, _ in http.calls)       # 取最新版本


def test_crossref_tdm_sends_publisher_token(kb, monkeypatch):
    monkeypatch.setenv('KB_ELSEVIER_API_KEY', 'test-key-123')
    xml = (b'<full-text-retrieval-response><ce:sections>'
           b'<ce:section><ce:section-title>Introduction</ce:section-title><ce:para>' + b'Plants respond to stress. ' * 40 +
           b'</ce:para></ce:section><ce:section><ce:section-title>Results</ce:section-title><ce:para>' +
           b'ABA accumulates in guard cells. ' * 40 + b'</ce:para></ce:section></ce:sections>'
           b'<ce:bibliography>REFS</ce:bibliography></full-text-retrieval-response>')
    http = FakeHttp({
        'api.crossref.org/works/': {'message': {'link': [
            {'URL': 'https://api.elsevier.com/content/article/PII:S0001?httpAccept=text/xml',
             'content-type': 'text/xml', 'intended-application': 'text-mining'},
            {'URL': 'https://www.sciencedirect.com/x', 'content-type': 'unspecified',
             'intended-application': 'similarity-checking'}]}},
        'api.elsevier.com': xml})
    got, why = fl.ch_crossref(http, {'doi': '10.1016/j.x.2024.1', 'title': ''}, {'mailto': ''})
    assert got is not None and got.kind == 'text', why
    assert '## Results' in got.data and 'REFS' not in got.data
    hdr = [h for u, h in http.calls if 'elsevier' in u][0]
    assert hdr['X-ELS-APIKey'] == 'test-key-123'


def test_crossref_no_tdm_link(kb):
    http = FakeHttp({'api.crossref.org/works/': {'message': {'link': []}}})
    assert fl.ch_crossref(http, {'doi': DOI}, {})[1] == 'no_tdm_link'


def test_institution_channel_ezproxy_and_daily_cap(kb, monkeypatch, small_pdf):
    monkeypatch.setenv('KB_EZPROXY_PREFIX', 'https://login.ezproxy.uni.example.edu/login?url=')
    pdf = make_pdf('%s\ndoi:%s' % (TITLE, DOI))
    landing = (b'<html><head><meta name="citation_pdf_url" '
               b'content="https://nph-onlinelibrary-wiley-com.ezproxy.uni.example.edu/doi/pdf/10.1111/nph.70001">'
               b'</head></html>')
    ihttp = FakeHttp({'login.ezproxy.uni.example.edu/login?url=https%3A%2F%2Fdoi.org%2F10.1111%2Fnph.70001': landing,
                      'ezproxy.uni.example.edu/doi/pdf/': pdf})
    env = {'institution_http': ihttp, 'institution_cap': 1}
    got, why = fl.ch_institution(None, {'doi': DOI, 'title': TITLE}, env)
    assert got is not None and got.source == 'institution', why
    got2, why2 = fl.ch_institution(None, {'doi': '10.1111/nph.70002', 'title': 'x'}, env)
    assert got2 is None and why2 == 'skip_daily_cap'
    assert fl.institution_http() is not None
    monkeypatch.delenv('KB_EZPROXY_PREFIX')
    assert fl.ch_institution(None, {'doi': DOI}, {'institution_http': None})[1] == 'skip_not_configured'


def test_backlog_priority_and_skips_existing(kb):
    write_page(kb, 'old', doi='10.1234/old', title='Old paper title on drought tolerance in rice', year='2015')
    write_page(kb, 'new', doi='10.1234/new', title='New paper title on drought tolerance in rice', year='2025')
    write_page(kb, 'have', doi='10.1234/have', title='Paper with full text about drought tolerance', year='2025')
    open(os.path.join(fl.PDF_DIR, '10.1234_have.pdf'), 'wb').write(b'%PDF-1.4')
    items = fl.backlog_items()
    assert [i['doi'] for i in items] == ['10.1234/new', '10.1234/old']


def test_epmc_failure_cache_expires(kb, tmp_path):
    import fetch_epmc_fulltext as fe
    old = (dt.date.today() - dt.timedelta(days=90)).isoformat()
    (tmp_path / fe.FAIL_CACHE).write_text('10.1/a\tno_pmc\t%s\n10.1/b\tno_pmc\t%s\n10.1/c\tno_pmc\n'
                                          % (old, TODAY), encoding='utf-8')
    assert set(fe.load_failed(str(tmp_path))) == {'10.1/b'}


# ─────────────────────────── 投放目录 ───────────────────────────
def test_inbox_matches_by_filename_pdf_doi_and_title(kb, tmp_path, monkeypatch):
    import fulltext_inbox as fi
    monkeypatch.setattr(fi, 'MIN_BYTES', 100)
    write_page(kb, 'p1', doi='10.1111/nph.70001', title=TITLE)
    write_page(kb, 'p2', doi='10.1093/jxb/erad123', title='Cytokinin oxidase controls grain number in barley spikes')
    write_page(kb, 'p3', doi='10.1105/tpc.24.00001', title='A receptor kinase perceives a peptide hormone in tomato leaves')
    os.makedirs(fi.INBOX_DIR, exist_ok=True)
    open(os.path.join(fi.INBOX_DIR, '10.1111_nph.70001.pdf'), 'wb').write(make_pdf('whatever'))
    open(os.path.join(fi.INBOX_DIR, 'download (3).pdf'), 'wb').write(
        make_pdf('Journal of Exp Bot\nhttps://doi.org/10.1093/jxb/erad123\n...'))
    ext = tmp_path / 'zotero' / 'ABCD1234'
    ext.mkdir(parents=True)
    (ext / 'Smith 2024.pdf').write_bytes(make_pdf('Research Article\nA receptor kinase perceives a peptide\n'
                                                  'hormone in tomato leaves\nSmith J'))
    (ext / 'unrelated.pdf').write_bytes(make_pdf('Something else entirely about fungi'))
    monkeypatch.setenv('KB_FULLTEXT_INBOX', str(tmp_path / 'zotero'))
    res = fi.ingest()
    got = {d: how for d, how, _ in res['ingested']}
    assert got == {'10.1111/nph.70001': 'filename', '10.1093/jxb/erad123': 'pdf_doi',
                   '10.1105/tpc.24.00001': 'title'}
    assert os.path.exists(os.path.join(fl.PDF_DIR, '10.1093_jxb_erad123.pdf'))
    assert os.path.isdir(os.path.join(fi.INBOX_DIR, '_ingested'))               # 库内：移走
    assert (ext / 'Smith 2024.pdf').exists()                                    # 外部：只复制
    assert len(res['unmatched']) == 1 and 'unrelated' in res['unmatched'][0][0]
    assert fl.load_sources()['10.1105/tpc.24.00001']['channel'] == 'inbox'
    res2 = fi.ingest()                                                          # 幂等
    assert res2['ingested'] == []


# ─────────────────────────── 摘要级降级 ───────────────────────────
def test_abstract_curation_and_downstream_labels(kb):
    import abstract_curate as ac
    import importlib
    path = write_page(kb, 'ms-root', doi=DOI, title=TITLE, themes='[hormone]',
                      extra='## 摘要\n%s\n\n## 相关文献\n' % ABSTRACT)
    assert ac.main(['--no-llm']) == 0
    text = open(path, encoding='utf-8').read()
    assert '**来源类型**: 摘要' in text and 'curation_level: abstract' in text
    assert 'MYC2 directly activates RSL4' in text
    assert 'However, the mechanism' not in text.split('### 核心发现')[1]        # 背景句不当结论
    assert 'Arabidopsis thaliana' in text.split('## 深度提炼')[1]
    import kb_scan
    p = [x for x in kb_scan.scan_papers() if x['slug'] == 'ms-root'][0]
    assert p['curation_level'] == 'abstract' and p['curated']
    # 证据层标注层级
    import batch_evidence_objects as beo
    paper = beo.scan_paper(path)
    assert paper['level'] == 'abstract'
    ev = beo.render_evidence('ms-root-f1', paper, paper['findings'][0], [], [], TODAY, paper['primary'])
    assert 'evidence_level: "abstract"' in ev
    # 综述引用标"摘要级"
    import knowledge_synthesis as ks
    assert '摘要级' in ks._cite({'slug': 's', 'quote': 'q', 'status': 'demonstrated', 'evidence_type': '',
                                 'extraction': 'regex', 'level': 'abstract'})
    # 全文到位后：深度提炼覆盖摘要级
    txt = os.path.join(fl.TXT_DIR, '10.1111_nph.70001.txt')
    open(txt, 'w', encoding='utf-8').write('# t\n\n## Results\n\n' + 'We found that MYC2 binds the RSL4 '
                                           'promoter and is required for root hair elongation. ' * 30)
    pmap = os.path.join(kb, 'map.tsv')
    open(pmap, 'w').write('%s\t%s\t%s\n' % (DOI, path, txt))
    r = subprocess.run([sys.executable, os.path.join(SCRIPTS, 'deep_curate_all.py'), '--pdf-map', pmap],
                       env=dict(os.environ, KB_BASE=kb, KB_LLM='off'), capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-1500:]
    text = open(path, encoding='utf-8').read()
    assert 'curation_level: fulltext' in text and '**来源类型**: XML全文' in text
    assert '来源类型**: 摘要' not in text and text.count('## 深度提炼') == 1
    # 已有全文的页面不会再做摘要级提炼
    assert ac.candidates(kb_scan.scan_papers(), fl.have_fulltext_keys()) == []


def test_abstract_without_english_abstract_is_skipped(kb):
    import abstract_curate as ac
    path = write_page(kb, 'ms-cn', doi='10.1/cn', title='中文标题的论文用于测试摘要缺失',
                      extra='## 摘要\n（摘要需从原文获取）\n')
    ac.main(['--no-llm'])
    assert '## 深度提炼' not in open(path, encoding='utf-8').read()


def test_fill_missing_abstract_from_pubmed(kb):
    import abstract_curate as ac
    import kb_scan
    path = write_page(kb, 'ms-noabs', doi=DOI, pmid='40000009', title=TITLE, extra='## 相关文献\n')
    pages = [p for p in kb_scan.scan_papers() if p['slug'] == 'ms-noabs']
    n = ac.fill_missing_abstracts(pages, fetch=lambda ids: {'40000009': {'abstract': ABSTRACT}})
    assert n == 1
    text = open(path, encoding='utf-8').read()
    assert text.index('## 摘要') < text.index('## 相关文献') and 'MYC2 directly activates' in text
    assert ac.curate_one(dict(pages[0]), use_llm=False) == 'ok'


# ─────────────────────────── 报告与管线 ───────────────────────────
def test_fulltext_gaps_report(kb, monkeypatch):
    import fulltext_gaps as fg
    monkeypatch.delenv('KB_CONTACT_EMAIL', raising=False)
    write_page(kb, 'a', doi='10.1016/j.a.2024.1', title='Paper A about nitrogen uptake in maize roots', year='2024')
    write_page(kb, 'b', doi='10.1111/nph.2', title='Paper B about nitrogen uptake in maize roots', year='2023')
    write_page(kb, 'c', doi='10.3389/fpls.3', title='Paper C about nitrogen uptake in maize roots', year='2022')
    open(os.path.join(fl.TXT_DIR, '10.3389_fpls.3.txt'), 'w').write('x' * 2000)
    led = fl.load_ledger()
    for ch, why in (('epmc', 'no_pmc'), ('unpaywall', 'skip_no_email'), ('openalex', 'no_oa')):
        fl.record(led, '10.1016/j.a.2024.1', ch, why)
    fl.record(led, '10.1111/nph.2', 'openalex', 'net_URLError')
    fl.save_ledger(led)
    assert fg.main([]) == 0
    md = open(os.path.join(kb, 'reports', 'fulltext_gaps.md'), encoding='utf-8').read()
    assert '无开放获取版本（需订阅）' in md and '网络/限流错误' in md and 'KB_CONTACT_EMAIL' in md
    assert '| Elsevier | 1 |' in md and 'Europe PMC XML' in md
    rows = open(os.path.join(kb, 'reports', 'stats', 'fulltext_todo.csv'), encoding='utf-8-sig').read()
    assert 'https://doi.org/10.1016/j.a.2024.1' in rows and '10.3389' not in rows
    cov = json.load(open(os.path.join(kb, 'reports', 'stats', 'fulltext_coverage.json')))
    assert cov['covered'] == 1 and cov['missing'] == 2


def test_pipeline_has_backlog_and_abstract_stages():
    import daily_full_pipeline as dfp
    keys = [s.key for s in dfp.build_stages(None)]
    assert keys.index('phase4d_backlog') < keys.index('phase5_deep_curate') < keys.index('phase5b_abstract_curate') \
        < keys.index('phase6_evidence')
    st = {s.key: s for s in dfp.build_stages(None)}
    assert st['phase4d_backlog'].when is None and st['phase5b_abstract_curate'].when is None


def test_cli_backlog_dry_run(kb):
    write_page(kb, 'a', doi='10.1234/a', title='Paper A about nitrogen uptake in maize roots')
    r = subprocess.run([sys.executable, os.path.join(SCRIPTS, 'fulltext_locate.py'), '--backlog', '--dry-run',
                        '--channels', 'epmc,unpaywall'], env=dict(os.environ, KB_BASE=kb, KB_CONTACT_EMAIL=''),
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert '[dry] 10.1234/a → epmc' in r.stdout and '跳过通道 unpaywall' in r.stdout


def test_no_scihub_in_new_modules():
    for f in ('fulltext_locate.py', 'fulltext_inbox.py', 'fulltext_gaps.py', 'abstract_curate.py'):
        src = io.open(os.path.join(SCRIPTS, f), encoding='utf-8').read().lower()
        assert 'sci-hub.' not in src and 'scihub(' not in src

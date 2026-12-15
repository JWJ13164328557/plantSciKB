# -*- coding: utf-8 -*-
"""第七轮：出版商文章页 PDF 通道（DOI 解析 → citation_pdf_url / 出版商规则 → 限速、robots、验证码退避、
PDF 校验、失败原因分类与缺口报告）。全部离线，HTTP 用假对象。"""
import json
import os

import pytest

from conftest import write_page

import fulltext_locate as fl

DOI = '10.1111/nph.70001'
TITLE = 'Jasmonate signalling controls root hair elongation in Arabidopsis thaliana seedlings'
WILEY = 'https://onlinelibrary.wiley.com/doi/%s' % DOI


def make_pdf(text):
    fitz = pytest.importorskip('fitz')
    doc = fitz.open()
    page = doc.new_page()
    page.insert_textbox(fitz.Rect(40, 40, 560, 800), text, fontsize=9)
    data = doc.tobytes()
    doc.close()
    return data


@pytest.fixture(autouse=True)
def small_pdf(monkeypatch):
    monkeypatch.setattr(fl, 'MIN_PDF_BYTES', 300)
    monkeypatch.delenv('KB_EZPROXY_PREFIX', raising=False)


def handle(url):
    return {'responseCode': 1, 'values': [{'type': 'URL', 'data': {'value': url}}]}


def article_html(pdf_meta='', extra=''):
    return ('<html><head><meta name="citation_title" content="%s">%s</head><body>%s</body></html>'
            % (TITLE, ('<meta name="citation_pdf_url" content="%s">' % pdf_meta) if pdf_meta else '', extra)).encode()


class Web(object):
    """按完整 URL 前缀返回响应：值为 (status, body) 或 (status, body, final_url) 或 dict(JSON)。记录请求。"""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get(self, url, headers=None, timeout=None, max_bytes=None):
        self.calls.append((url, dict(headers or {})))
        best = ''
        for k in self.routes:
            if url.startswith(k) and len(k) > len(best):
                best = k
        if not best:
            return fl.Resp(404, url, b'', '')
        v = self.routes[best]
        if isinstance(v, dict):
            return fl.Resp(200, url, json.dumps(v).encode(), 'application/json')
        st, body = v[0], v[1]
        return fl.Resp(st, v[2] if len(v) > 2 else url, body, '')

    def urls(self):
        return [u for u, _ in self.calls]


def env0(**kw):
    return dict({'pub_state': fl.PublisherState(gap=0), 'trace': []}, **kw)


ITEM = {'doi': DOI, 'title': TITLE}


def test_citation_pdf_url_success_with_validation():
    pdf = make_pdf('%s\nhttps://doi.org/%s\nResults' % (TITLE, DOI))
    web = Web({'https://doi.org/api/handles/': handle(WILEY),
               WILEY: (200, article_html(pdf_meta='https://onlinelibrary.wiley.com/doi/pdfdirect/' + DOI)),
               'https://onlinelibrary.wiley.com/doi/pdfdirect/': (200, pdf)})
    env = env0()
    got, why = fl.ch_publisher(web, ITEM, env)
    assert got is not None and why == '' and got.source == 'publisher:onlinelibrary.wiley.com'
    pdf_call = [h for u, h in web.calls if 'pdfdirect' in u][0]
    assert pdf_call.get('Referer') == WILEY                       # 和浏览器一样带上文章页来源
    assert any('DOI 解析' in t for t in env['trace']) and any('PDF 候选' in t for t in env['trace'])


def test_rule_candidate_when_no_meta_and_mismatch_rejected():
    other = make_pdf('A completely different paper about wheat rust fungi\nhttps://doi.org/10.1111/nph.99999')
    web = Web({'https://doi.org/api/handles/': handle(WILEY), WILEY: (200, article_html()),
               'https://onlinelibrary.wiley.com/doi/pdf': (200, other)})
    got, why = fl.ch_publisher(web, ITEM, env0())
    assert got is None and why == 'pdf_mismatch@onlinelibrary.wiley.com'
    assert any('/doi/pdfdirect/' + DOI in u for u in web.urls())      # 出版商规则生成了候选


def test_atypon_rule_and_springer_rule():
    r = fl.Resp(200, 'https://www.pnas.org/doi/full/10.1073/pnas.2300001120', b'<html></html>')
    assert 'https://www.pnas.org/doi/pdf/10.1073/pnas.2300001120' in fl.publisher_pdf_candidates(r)
    r = fl.Resp(200, 'https://link.springer.com/article/10.1007/s00425-024-04400-1', b'<html></html>')
    assert fl.publisher_pdf_candidates(r)[0] == 'https://link.springer.com/content/pdf/10.1007/s00425-024-04400-1.pdf'
    # EZproxy 改写后的域名仍能套用出版商规则
    r = fl.Resp(200, 'https://link-springer-com.ezproxy.example.edu/article/10.1007/abc', b'<html></html>')
    assert fl.publisher_pdf_candidates(r)[0].endswith('/content/pdf/10.1007/abc.pdf')


def test_paywall_html_instead_of_pdf():
    login = b'<html><body>Access through your institution. Purchase this article.</body></html>'
    web = Web({'https://doi.org/api/handles/': handle(WILEY), WILEY: (200, article_html()),
               'https://onlinelibrary.wiley.com/doi/pdf': (200, login)})
    got, why = fl.ch_publisher(web, ITEM, env0())
    assert got is None and why == 'paywall_html@onlinelibrary.wiley.com'


def test_captcha_backs_off_and_blocks_domain():
    challenge = b'<html><title>Just a moment...</title><div id="challenge-platform"></div></html>'
    web = Web({'https://doi.org/api/handles/': handle(WILEY), WILEY: (403, challenge)})
    env = env0()
    got, why = fl.ch_publisher(web, ITEM, env)
    assert got is None and why == 'captcha@onlinelibrary.wiley.com'
    n = len(web.calls)
    got, why = fl.ch_publisher(web, {'doi': '10.1111/nph.70002', 'title': 'x'}, env)
    assert why == 'domain_blocked@onlinelibrary.wiley.com'
    # 第二篇只做了 DOI 解析，没有再碰出版商（不重试、不换 UA、不绕过）
    assert [u for u in web.urls()[n:] if 'wiley.com' in u] == []
    assert fl.recheck_days(why) == 0 and fl.recheck_days('captcha@x') == 14


def test_article_page_with_recaptcha_script_is_not_a_challenge():
    pdf = make_pdf('%s\n%s' % (TITLE, DOI))
    page = article_html(pdf_meta='https://onlinelibrary.wiley.com/doi/pdfdirect/' + DOI,
                        extra='<script src="https://www.google.com/recaptcha/api.js"></script>challenge-platform')
    web = Web({'https://doi.org/api/handles/': handle(WILEY), WILEY: (200, page),
               'https://onlinelibrary.wiley.com/doi/pdfdirect/': (200, pdf)})
    got, why = fl.ch_publisher(web, ITEM, env0())
    assert got is not None, why


def test_robots_disallow_is_honoured():
    robots = b'User-agent: *\nDisallow: /doi/\n'
    web = Web({'https://doi.org/api/handles/': handle(WILEY),
               'https://onlinelibrary.wiley.com/robots.txt': (200, robots), WILEY: (200, article_html())})
    got, why = fl.ch_publisher(web, ITEM, env0())
    assert why == 'robots_disallow@onlinelibrary.wiley.com'
    assert WILEY not in web.urls()


def test_domain_cap_and_403_streak():
    web = Web({'https://doi.org/api/handles/': handle(WILEY), WILEY: (403, b'Forbidden')})
    env = {'pub_state': fl.PublisherState(gap=0, domain_cap=100), 'trace': []}
    reasons = [fl.ch_publisher(web, ITEM, env)[1] for _ in range(4)]
    assert reasons[:3] == ['http_403@onlinelibrary.wiley.com'] * 3
    assert reasons[3] == 'domain_blocked@onlinelibrary.wiley.com'      # 连续 3 次 403 → 本次停用该域名
    web2 = Web({'https://doi.org/api/handles/': handle(WILEY), WILEY: (200, article_html())})
    env2 = {'pub_state': fl.PublisherState(gap=0, domain_cap=1)}
    fl.ch_publisher(web2, ITEM, env2)
    assert fl.ch_publisher(web2, ITEM, env2)[1] == 'domain_cap@onlinelibrary.wiley.com'


def test_per_domain_gap_is_enforced():
    import time
    web = Web({'https://doi.org/api/handles/': handle(WILEY), WILEY: (200, article_html())})
    env = {'pub_state': fl.PublisherState(gap=0.3)}
    t = time.time()
    fl.ch_publisher(web, ITEM, env)
    fl.ch_publisher(web, ITEM, env)
    assert time.time() - t >= 0.3


def test_locate_with_publisher_channel_and_domain_reasons_do_not_trip_breaker(kb):
    pdf = make_pdf('%s\n%s' % (TITLE, DOI))
    routes = {'https://doi.org/api/handles/10.1038': handle('https://www.nature.com/articles/x'),
              'https://www.nature.com/articles/x': (403, b'Forbidden'),
              'https://doi.org/api/handles/10.1111': handle(WILEY), WILEY: (200, article_html()),
              'https://onlinelibrary.wiley.com/doi/pdfdirect/': (200, pdf)}
    web = Web(routes)
    items = [{'doi': '10.1038/s%d' % i, 'title': 'Nature paper %d' % i} for i in range(6)] + [ITEM]
    led = {'dois': {}, 'meta': {}}
    res = fl.locate(items, ['publisher'], led, http=web, env={'mailto': '', 'pub_state': fl.PublisherState(gap=0)},
                    workers=1, breaker=3, log=lambda m: None)
    assert 'publisher' not in (res.get('disabled') or {})          # 某个域名 403 不会停掉整个通道
    assert [d for d, ch, _ in res['ok']] == [DOI] and res['by_channel'] == {'publisher': 1}
    rec = led['dois'][fl.doi_key(DOI)]['channels']['publisher']
    assert rec['reason'] == 'ok' and rec['source'] == 'publisher:onlinelibrary.wiley.com'
    assert os.path.exists(os.path.join(fl.PDF_DIR, fl.doi_slug(DOI) + '.pdf'))
    srcs = open(os.path.join(fl.MAPS_DIR, 'fulltext_sources.tsv'), encoding='utf-8').read()
    assert '\tpublisher\t' in srcs


def test_publisher_in_default_channels_and_budget():
    import lit_config
    assert 'publisher' in fl.CHANNELS and fl.CHANNELS.index('publisher') < fl.CHANNELS.index('institution')
    assert fl.DEFAULT_CHANNEL_BUDGET['publisher'] > 0
    assert 'publisher' in (lit_config.load()['fulltext'].get('channels') or [])


def test_gaps_report_publisher_reasons_and_domain_table(kb, monkeypatch):
    import fulltext_gaps as fg
    monkeypatch.delenv('KB_CONTACT_EMAIL', raising=False)
    write_page(kb, 'a', doi='10.1111/nph.1', title='Paper A about nitrogen uptake in maize roots', year='2024')
    write_page(kb, 'b', doi='10.1016/j.b.2', title='Paper B about nitrogen uptake in maize roots', year='2023')
    write_page(kb, 'c', doi='10.1111/nph.3', title='Paper C about nitrogen uptake in maize roots', year='2023')
    led = fl.load_ledger()
    fl.record(led, '10.1111/nph.1', 'openalex', 'no_oa')
    fl.record(led, '10.1111/nph.1', 'publisher', 'paywall_html@onlinelibrary.wiley.com')
    fl.record(led, '10.1016/j.b.2', 'publisher', 'captcha@www.sciencedirect.com')
    fl.record(led, '10.1111/nph.3', 'publisher', 'ok', source='publisher:onlinelibrary.wiley.com')
    fl.save_ledger(led)
    assert fg.main([]) == 0
    md = open(os.path.join(kb, 'reports', 'fulltext_gaps.md'), encoding='utf-8').read()
    assert '出版商页：付费墙' in md and '出版商页：机器人验证' in md
    assert '出版商文章页通道（按域名）' in md
    line = [ln for ln in md.splitlines() if ln.startswith('| onlinelibrary.wiley.com |')][0]
    assert line.startswith('| onlinelibrary.wiley.com | 1 | 1 |')    # 成功 1、付费墙 1
    assert 'KB_PUBLISHER_GAP' in md


def test_probe_tool_prints_steps(capsys):
    import importlib.util
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'tools', 'probe_publisher.py')
    spec = importlib.util.spec_from_file_location('probe_publisher', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    web = Web({'https://doi.org/api/handles/': handle(WILEY), WILEY: (200, b'<html>Purchase this article</html>')})
    lines = []
    res = mod.probe(['https://doi.org/' + DOI], http=web, gap=0, out=lines.append)
    assert res == [(DOI, 'paywall@onlinelibrary.wiley.com')]
    text = '\n'.join(lines)
    assert 'DOI 解析' in text and 'GET ' + WILEY in text and '0/1 成功' in text


def test_network_down_still_trips_channel_breaker(kb):
    class Down(object):
        calls = 0

        def get(self, url, headers=None, timeout=None, max_bytes=None):
            Down.calls += 1
            return fl.Resp(0, url, b'', '', 'net_URLError')
    items = [{'doi': '10.5555/p%d' % i, 'title': 't'} for i in range(40)]
    res = fl.locate(items, ['publisher'], {'dois': {}, 'meta': {}}, http=Down(),
                    env={'mailto': '', 'pub_state': fl.PublisherState(gap=0)}, workers=1, breaker=3,
                    log=lambda m: None)
    assert 'publisher' in (res.get('disabled') or {}) and Down.calls < 20

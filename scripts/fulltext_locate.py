#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fulltext_locate.py — 统一全文定位器（只走合法渠道）
=====================================================
为什么重写（2026-12 第五轮）
----------------------------
真实库 7785 篇里只有 28.5% 有全文；没有全文的论文拿不到"深度提炼"，
于是没有证据、物种停在占位、主题综述只能用很少的论断。旧实现的问题：

1. 只对"当天新增的 DOI"尝试一次，71% 的存量缺口从不重试；
2. Unpaywall 查询失败（无联系邮箱 → 422）也记为"已查过"，配好邮箱后永不复查；
3. Europe PMC 的 no_pmc 被当成永久失败，但 PMC 收录常有 6~12 个月禁运期；
4. 缺少 bioRxiv/medRxiv 预印本、Crossref TDM 链接、机构订阅三条通道。

本模块把所有通道串成一条链，按顺序尝试，拿到第一份合格全文即停止：

    epmc       Europe PMC fullTextXML（PMC 开放子集，JATS → 带小节的纯文本）
    unpaywall  Unpaywall OA 位置（需 KB_CONTACT_EMAIL；未配置时**跳过且不记为已查**）
    openalex   OpenAlex 全部 locations（含仓储、预印本）
    biorxiv    bioRxiv/medRxiv：正式发表 DOI → 预印本 DOI → JATS XML / 全文 PDF
    crossref   Crossref TDM 链接（intended-application=text-mining；出版商 TDM 令牌可选）
    institution 机构订阅（EZproxy 前缀 / HTTP 代理 / cookies.txt，默认关闭，强限速+日上限）

每个 DOI 的每个通道都记入台账 raw/papers/maps/fulltext_ledger.json：
原因、日期、下次可重试日期。"没有 OA 版本"之类的结论过期后自动复查；
网络错误两天后重试；缺配置（无邮箱/无令牌）不记日期，配置好立即生效。

合格全文的判据：
  * PDF：%PDF 文件头、体积 ≥ 20 KB；能用 PyMuPDF 读时，前 3 页须出现该 DOI
    或标题中的大部分实词（防止落地页解析拿到别的论文/补充材料）。
  * 文本：≥ 1200 字符且至少 2 个小节。

输出与旧通道一致：PDF → raw/papers/all_pdfs/<doi_slug>.pdf；
文本 → raw/papers/fulltext/<doi_slug>.txt（并追加 _index.txt）。
来源登记 raw/papers/maps/fulltext_sources.tsv（doi、通道、文件、URL、日期），
供 fulltext_gaps.py 按通道归因、compare_runs 对比增益。

用法
----
    python fulltext_locate.py --from-file dois.txt            # 指定 DOI
    python fulltext_locate.py --backlog --budget 200          # 存量缺口（按优先级、到期才重试）
    python fulltext_locate.py --backlog --dry-run --budget 20 # 只看会尝试哪些
    python fulltext_locate.py --backlog --channels epmc,unpaywall --emit-new new.txt

不接 Sci-Hub 或任何来源不明的镜像：证据链必须能对外说明来源。
"""
import argparse
import datetime as _dt
import http.cookiejar
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from kb_paths import BASE, RAW_DIR  # noqa: E402

PDF_DIR = os.path.join(RAW_DIR, 'papers', 'all_pdfs')
TXT_DIR = os.path.join(RAW_DIR, 'papers', 'fulltext')
MAPS_DIR = os.path.join(RAW_DIR, 'papers', 'maps')
LEDGER_PATH = os.path.join(MAPS_DIR, 'fulltext_ledger.json')
SOURCES_PATH = os.path.join(MAPS_DIR, 'fulltext_sources.tsv')

CHANNELS = ('epmc', 'unpaywall', 'openalex', 'biorxiv', 'crossref', 'publisher', 'institution')
MIN_PDF_BYTES = 20000
MIN_TEXT_CHARS = 1200
MIN_SECTIONS = 2
PLACEHOLDER_MAILS = ('plantscikb@example.org', 'dev@example.com', '')

# 复查间隔（天）。键为原因前缀；未列出的原因按 default。
RECHECK_DAYS = {
    'ok': None,                 # 已拿到：不再尝试
    'skip': 0,                  # 缺配置/通道关闭/日上限：不记日期，下次立即可试
    'no_oa': 45, 'no_pmc': 60, 'not_in_biorxiv': 90, 'no_tdm_link': 90,
    'no_pdf_url': 45, 'not_found': 60,
    'http_401': 30, 'http_403': 30, 'http_404': 45, 'http_410': 90,
    'http_429': 2, 'http_5': 2, 'net': 2,
    'pdf_mismatch': 30, 'not_pdf': 30, 'too_small': 30, 'landing': 30, 'thin': 60,
    # 出版商落地页（原因形如 paywall_html@host）
    'captcha': 14, 'paywall': 60, 'robots_disallow': 90, 'domain_cap': 0, 'domain_blocked': 0,
    'default': 14,
}


def _today():
    return _dt.date.today().isoformat()


def _cfg(key, default=None):
    try:
        import lit_config
        v = (lit_config.load().get('fulltext') or {}).get(key)
        return default if v is None else v
    except Exception:
        return default


def recheck_days(reason):
    custom = _cfg('recheck_days', {}) or {}
    table = dict(RECHECK_DAYS, **custom)
    if reason in table:
        return table[reason]
    for k in sorted(table, key=len, reverse=True):
        if k != 'default' and reason.startswith(k):
            return table[k]
    return table['default']


def doi_slug(doi):
    return doi.strip().rstrip('./').replace('/', '_')


def doi_key(doi):
    return (doi or '').strip().rstrip('./').lower().replace('_', '/')


def contact_email():
    mail = (os.environ.get('KB_CONTACT_EMAIL') or '').strip()
    if not mail:
        try:
            import lit_config
            mail = lit_config.contact_email()
        except Exception:
            mail = ''
    return '' if mail in PLACEHOLDER_MAILS or '@' not in mail else mail


# ─────────────────────────── HTTP ───────────────────────────
UA = 'PlantSciKB-fulltext/2.0'
BROWSER_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')


class Resp(object):
    def __init__(self, status=0, url='', body=b'', ctype='', error=''):
        self.status, self.url, self.body, self.ctype, self.error = status, url, body, ctype, error

    @property
    def ok(self):
        return self.status == 200 and not self.error

    def reason(self):
        if self.error:
            return self.error
        return 'http_%s' % self.status

    def json(self):
        return json.loads(self.body.decode('utf-8', 'replace'))


class Http(object):
    """最小 HTTP 客户端；测试用假对象替换（只需实现 get）。"""

    def __init__(self, opener=None, ua=None, gap=0.0, timeout=None):
        import threading
        self.opener = opener or urllib.request.build_opener()
        self.ua = ua or UA
        self.gap = gap
        # 2026-12-14 真实运行：串行 + 40 秒超时，200 篇跑满 90 分钟。默认 20 秒（KB_FULLTEXT_TIMEOUT）。
        self.timeout = timeout or float(os.environ.get('KB_FULLTEXT_TIMEOUT', '20') or 20)
        self._last = 0.0
        self._lock = threading.Lock()

    def get(self, url, headers=None, timeout=None, max_bytes=60 * 1024 * 1024):
        timeout = timeout or self.timeout
        if self.gap:                       # 多线程下也保证同一客户端的请求间隔
            with self._lock:
                wait = self.gap - (time.time() - self._last)
                if wait > 0:
                    time.sleep(wait)
                self._last = time.time()
        h = {'User-Agent': self.ua}
        h.update(headers or {})
        try:
            req = urllib.request.Request(url, headers=h)
            with self.opener.open(req, timeout=timeout) as r:
                body = r.read(max_bytes)
                return Resp(getattr(r, 'status', 200), r.geturl(), body,
                            r.headers.get('Content-Type', ''))
        except urllib.error.HTTPError as e:
            try:                           # 保留少量错误页正文：区分验证码页与普通 403
                body = e.read(200000) or b''
            except Exception:
                body = b''
            return Resp(e.code, getattr(e, 'url', '') or url, body,
                        (e.headers.get('Content-Type', '') if e.headers else ''), '')
        except Exception as e:
            return Resp(0, url, b'', '', 'net_%s' % type(e).__name__)
        finally:
            self._last = time.time()


def institution_http():
    """机构访问的 HTTP 客户端：HTTP 代理 / cookies.txt。都未配置时返回 None。"""
    proxy = os.environ.get('KB_FULLTEXT_PROXY', '').strip()
    cookies = os.environ.get('KB_FULLTEXT_COOKIES', '').strip()
    prefix = os.environ.get('KB_EZPROXY_PREFIX', '').strip()
    if not (proxy or cookies or prefix):
        return None
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({'http': proxy, 'https': proxy}))
    jar = http.cookiejar.MozillaCookieJar()
    if cookies:
        try:
            jar.load(os.path.expanduser(cookies), ignore_discard=True, ignore_expires=True)
        except (OSError, http.cookiejar.LoadError) as exc:
            print('  ⚠ 读取 KB_FULLTEXT_COOKIES 失败: %s' % exc, file=sys.stderr)
    handlers.append(urllib.request.HTTPCookieProcessor(jar))
    gap = max(5.0, float(os.environ.get('KB_INSTITUTION_GAP', '6') or 6))
    return Http(urllib.request.build_opener(*handlers), ua=BROWSER_UA, gap=gap)


# ─────────────────────────── 内容校验 ───────────────────────────
_STOP = set('the and for with from that this into under over between during their via its are was were '
            'plant plants study analysis role roles new novel using based'.split())


def _title_words(title):
    return [w for w in re.findall(r'[a-z0-9]{4,}', (title or '').lower()) if w not in _STOP]


def pdf_matches(data, doi, title):
    """PDF 是否就是这篇论文。PyMuPDF 不可用或 PDF 无文字层时放行（无法判定）。"""
    try:
        import fitz
    except Exception:
        return True, ''
    try:
        doc = fitz.open(stream=data, filetype='pdf')
        text = ''
        for page in doc[:3]:
            text += page.get_text()
        doc.close()
    except Exception:
        return False, 'pdf_broken'
    low = re.sub(r'\s+', ' ', text.lower())
    if doi and doi.lower() in low.replace(' ', ''):
        return True, ''
    words = _title_words(title)
    if words and sum(1 for w in words if w in low) >= max(2, int(len(words) * 0.6 + 0.5)):
        return True, ''
    other_doi = re.search(r'10\.\d{4,9}/\S+', low)
    if len(text.strip()) < 200 and not other_doi:
        return True, ''              # 无文字层（扫描版）且没有反证：无法判定，放行
    if not words and not other_doi:
        return True, ''
    return False, 'pdf_mismatch'


def check_pdf(resp, doi, title):
    if not resp.ok:
        return resp.reason()
    data = resp.body
    if not data or data[:4] != b'%PDF':
        return 'not_pdf(html)' if (data or b'').lstrip()[:1] == b'<' else 'not_pdf'
    if len(data) < MIN_PDF_BYTES:
        return 'too_small'
    ok, why = pdf_matches(data, doi, title)
    return '' if ok else why


def _sections(text):
    return text.count('\n## ') + (1 if text.startswith('## ') else 0)


def xml_to_text(raw):
    """JATS 优先；其他出版商 XML（如 Elsevier）退回"按标题切段 + 去标签"。"""
    try:
        from fetch_epmc_fulltext import jats_to_text
        title, text = jats_to_text(raw)
        if len(text) >= MIN_TEXT_CHARS and _sections(text) >= MIN_SECTIONS:
            return title, text
    except Exception:
        pass
    s = raw.decode('utf-8', 'replace')
    s = re.sub(r'(?is)<(ce:bibliography|ref-list|back|xocs:meta|ce:figure|ce:table)\b.*?</\1>', ' ', s)
    s = re.sub(r'(?is)<(?:ce:)?section-title[^>]*>(.*?)</(?:ce:)?section-title>', r'\n\n## \1\n\n', s)
    s = re.sub(r'(?is)<title[^>]*>(.*?)</title>', r'\n\n## \1\n\n', s)
    s = re.sub(r'(?is)</(?:ce:)?para>|</p>', '\n\n', s)
    s = re.sub(r'<[^>]+>', ' ', s)
    s = re.sub(r'[ \t]{2,}', ' ', s)
    s = re.sub(r'\n{3,}', '\n\n', s).strip()
    m = re.search(r'^## .*$', s, re.M)
    return '', (s[m.start():] if m else s)


def text_ok(text):
    if len(text) < MIN_TEXT_CHARS:
        return 'thin'
    if _sections(text) < MIN_SECTIONS:
        return 'thin'
    return ''


# ─────────────────────────── 结果 ───────────────────────────
class Got(object):
    def __init__(self, kind, data, url, source, title=''):
        self.kind, self.data, self.url, self.source, self.title = kind, data, url, source, title


_META_PDF = [
    re.compile(r'<meta[^>]+(?:name|property)=["\'](?:citation_pdf_url|bepress_citation_pdf_url)["\']'
               r'[^>]*content=["\']([^"\']+)', re.I),
    re.compile(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*(?:name|property)=["\']'
               r'(?:citation_pdf_url|bepress_citation_pdf_url)["\']', re.I),
    re.compile(r'<link[^>]+type=["\']application/pdf["\'][^>]*href=["\']([^"\']+)', re.I),
    re.compile(r'<link[^>]+href=["\']([^"\']+)["\'][^>]*type=["\']application/pdf["\']', re.I),
    re.compile(r'href=["\']([^"\']+\.pdf(?:\?[^"\']*)?)["\']', re.I),
]


def landing_pdf_url(resp):
    """落地页 HTML → PDF 直链（只认确定性的元数据位置）。"""
    if not resp.ok:
        return '', resp.reason()
    html = resp.body[:800000].decode('utf-8', 'replace')
    for rx in _META_PDF:
        m = rx.search(html)
        if m:
            u = urllib.parse.urljoin(resp.url, m.group(1).strip().replace('&amp;', '&'))
            if u.startswith('http'):
                return u, ''
    return '', 'landing_no_pdf_link'


def try_candidates(http, cands, doi, title, attempts, max_landing=2):
    """候选 [{'url','kind':'pdf'|'landing','source'}] → Got 或 None（原因记入 attempts）。"""
    seen, landing = set(), 0
    for c in cands[:10]:
        url = c['url']
        if url in seen:
            continue
        seen.add(url)
        if c.get('kind') == 'landing':
            if landing >= max_landing:
                continue
            landing += 1
            r = http.get(url, headers={'Accept': 'text/html,application/xhtml+xml'})
            if r.ok and r.body[:4] == b'%PDF':
                why = check_pdf(r, doi, title)
                if not why:
                    return Got('pdf', r.body, url, c['source'])
                attempts.append(why)
                continue
            url, why = landing_pdf_url(r)
            if not url:
                attempts.append(why if why.startswith(('http', 'net')) else 'landing_no_pdf_link')
                continue
        r = http.get(url, headers={'Accept': 'application/pdf,application/octet-stream;q=0.9,*/*;q=0.5'})
        why = check_pdf(r, doi, title)
        if not why:
            return Got('pdf', r.body, url, c['source'])
        attempts.append(why)
    return None


def _worst(attempts, default):
    """多次尝试里挑最能说明问题的原因（网络错误优先，便于短期重试）。"""
    for pref in ('net', 'http_429', 'http_5'):
        for a in attempts:
            if a.startswith(pref):
                return a
    return attempts[-1] if attempts else default


# ─────────────────────────── 各通道 ───────────────────────────
EPMC_SEARCH = ('https://www.ebi.ac.uk/europepmc/webservices/rest/search'
               '?query=DOI:%s&format=json&resultType=lite&pageSize=1')
EPMC_XML = 'https://www.ebi.ac.uk/europepmc/webservices/rest/%s/fullTextXML'


def ch_epmc(http, item, env):
    pmcid = item.get('pmcid')
    if not pmcid:
        r = http.get(EPMC_SEARCH % urllib.parse.quote('"%s"' % item['doi']),
                     headers={'Accept': 'application/json'})
        if not r.ok:
            return None, r.reason()
        try:
            res = (r.json().get('resultList') or {}).get('result') or []
        except ValueError:
            return None, 'bad_json'
        pmcid = res[0].get('pmcid') if res else None
        if not pmcid:
            return None, 'no_pmc'
    r = http.get(EPMC_XML % pmcid, headers={'Accept': 'application/xml,text/xml'})
    if not r.ok:
        return None, 'no_pmc' if r.status == 404 else r.reason()
    title, text = xml_to_text(r.body)
    why = text_ok(text)
    if why:
        return None, why
    return Got('text', text, EPMC_XML % pmcid, 'Europe PMC %s' % pmcid, title), ''


def ch_unpaywall(http, item, env):
    mail = env.get('mailto') or ''
    if not mail:
        return None, 'skip_no_email'
    url = 'https://api.unpaywall.org/v2/%s?email=%s' % (
        urllib.parse.quote(item['doi'], safe='/'), urllib.parse.quote(mail))
    r = http.get(url, headers={'Accept': 'application/json'})
    if r.status == 404:
        return None, 'not_found'
    if not r.ok:
        return None, r.reason()
    try:
        d = r.json()
    except ValueError:
        return None, 'bad_json'
    if not d.get('is_oa'):
        return None, 'no_oa'
    cands = []
    locs = [d.get('best_oa_location') or {}] + list(d.get('oa_locations') or [])
    for loc in locs:
        host = loc.get('host_type') or 'oa'
        if (loc.get('url_for_pdf') or '').startswith('http'):
            cands.append({'url': loc['url_for_pdf'], 'kind': 'pdf', 'source': 'unpaywall:%s' % host})
    for loc in locs:
        u = loc.get('url_for_landing_page') or loc.get('url') or ''
        if u.startswith('http') and not loc.get('url_for_pdf'):
            cands.append({'url': u, 'kind': 'landing', 'source': 'unpaywall:%s' % host})
    if not cands:
        return None, 'no_pdf_url'
    attempts = []
    got = try_candidates(http, cands, item['doi'], item.get('title', ''), attempts)
    return (got, '') if got else (None, _worst(attempts, 'no_pdf_url'))


def ch_openalex(http, item, env):
    url = 'https://api.openalex.org/works/doi:%s' % urllib.parse.quote(item['doi'], safe='/')
    if env.get('mailto'):
        url += '?mailto=%s' % urllib.parse.quote(env['mailto'])
    r = http.get(url, headers={'Accept': 'application/json'})
    if r.status == 404:
        return None, 'not_found'
    if not r.ok:
        return None, r.reason()
    try:
        d = r.json()
    except ValueError:
        return None, 'bad_json'
    cands = []
    locs = [d.get('best_oa_location') or {}] + list(d.get('locations') or [])
    for loc in locs:
        src = 'openalex:%s' % ((loc.get('source') or {}).get('type') or 'location')
        if (loc.get('pdf_url') or '').startswith('http'):
            cands.append({'url': loc['pdf_url'], 'kind': 'pdf', 'source': src})
    for loc in locs:
        if loc.get('is_oa') and not loc.get('pdf_url') and (loc.get('landing_page_url') or '').startswith('http'):
            cands.append({'url': loc['landing_page_url'], 'kind': 'landing',
                          'source': 'openalex:%s' % ((loc.get('source') or {}).get('type') or 'location')})
    oa_url = (d.get('open_access') or {}).get('oa_url') or ''
    if oa_url.startswith('http'):
        cands.append({'url': oa_url, 'kind': 'landing', 'source': 'openalex:oa_url'})
    if not cands:
        return None, 'no_oa'
    attempts = []
    got = try_candidates(http, cands, item['doi'], item.get('title', ''), attempts)
    return (got, '') if got else (None, _worst(attempts, 'no_pdf_url'))


def _preprint_doi(http, doi):
    """正式发表 DOI → bioRxiv/medRxiv 预印本 DOI。返回 (server, preprint_doi, reason)。"""
    if doi.lower().startswith('10.1101/'):
        return 'biorxiv', doi, ''
    last = 'not_in_biorxiv'
    for server in ('biorxiv', 'medrxiv'):
        r = http.get('https://api.biorxiv.org/pubs/%s/%s' % (server, doi),
                     headers={'Accept': 'application/json'})
        if not r.ok:
            last = r.reason()
            continue
        try:
            coll = r.json().get('collection') or []
        except ValueError:
            continue
        for rec in coll:
            pdoi = rec.get('preprint_doi') or rec.get('biorxiv_doi') or rec.get('doi') or ''
            if pdoi.startswith('10.1101/'):
                return server, pdoi, ''
    return '', '', last


def ch_biorxiv(http, item, env):
    server, pdoi, why = _preprint_doi(http, item['doi'])
    if not pdoi:
        return None, why
    r = http.get('https://api.biorxiv.org/details/%s/%s' % (server, pdoi),
                 headers={'Accept': 'application/json'})
    versions = []
    if r.ok:
        try:
            versions = r.json().get('collection') or []
        except ValueError:
            versions = []
    versions.sort(key=lambda v: int(str(v.get('version') or 0) or 0), reverse=True)
    attempts = []
    if versions and (versions[0].get('jatsxml') or '').startswith('http'):
        rx = http.get(versions[0]['jatsxml'], headers={'Accept': 'application/xml,text/xml'})
        if rx.ok:
            title, text = xml_to_text(rx.body)
            if not text_ok(text):
                return Got('text', text, versions[0]['jatsxml'],
                           '%s preprint %s' % (server, pdoi), title), ''
            attempts.append('thin')
        else:
            attempts.append(rx.reason())
    ver = (versions[0].get('version') if versions else '') or '1'
    host = 'www.medrxiv.org' if server == 'medrxiv' else 'www.biorxiv.org'
    cands = [{'url': 'https://%s/content/%sv%s.full.pdf' % (host, pdoi, ver), 'kind': 'pdf',
              'source': '%s preprint %s' % (server, pdoi)}]
    # 预印本标题可能与正式版不同：只用 DOI 做一致性校验时不能依赖标题
    got = try_candidates(http, cands, pdoi, item.get('title', ''), attempts)
    return (got, '') if got else (None, _worst(attempts, 'not_pdf'))


def _tdm_headers(url):
    host = urllib.parse.urlparse(url).netloc.lower()
    out = {}
    path = os.environ.get('KB_TDM_HEADERS_FILE', '').strip()
    if path:
        try:
            with io.open(os.path.expanduser(path), encoding='utf-8') as fh:
                table = json.load(fh)
            for suffix, hdrs in table.items():
                if host == suffix or host.endswith('.' + suffix):
                    out.update(hdrs)
        except (OSError, ValueError) as exc:
            print('  ⚠ KB_TDM_HEADERS_FILE 读取失败: %s' % exc, file=sys.stderr)
    els = os.environ.get('KB_ELSEVIER_API_KEY', '').strip()
    if els and host.endswith('api.elsevier.com'):
        out.setdefault('X-ELS-APIKey', els)
        out.setdefault('Accept', 'text/xml')
    wiley = os.environ.get('KB_WILEY_TDM_TOKEN', '').strip()
    if wiley and host.endswith('api.wiley.com'):
        out.setdefault('Wiley-TDM-Client-Token', wiley)
    return out


def ch_crossref(http, item, env):
    url = 'https://api.crossref.org/works/%s' % urllib.parse.quote(item['doi'], safe='/')
    if env.get('mailto'):
        url += '?mailto=%s' % urllib.parse.quote(env['mailto'])
    r = http.get(url, headers={'Accept': 'application/json'})
    if r.status == 404:
        return None, 'not_found'
    if not r.ok:
        return None, r.reason()
    try:
        links = (r.json().get('message') or {}).get('link') or []
    except ValueError:
        return None, 'bad_json'
    links = [l for l in links if (l.get('intended-application') in ('text-mining', 'unspecified'))
             and (l.get('URL') or '').startswith('http')]
    if not links:
        return None, 'no_tdm_link'
    # PDF 优先，其次 XML；text-mining 优先于 unspecified
    links.sort(key=lambda l: (l.get('intended-application') != 'text-mining',
                              'pdf' not in (l.get('content-type') or ''),))
    attempts = []
    for l in links[:4]:
        u = l['URL']
        hdrs = _tdm_headers(u)
        ct = (l.get('content-type') or '').lower()
        hdrs.setdefault('Accept', ct if ct and ct != 'unspecified' else '*/*')
        resp = http.get(u, headers=hdrs)
        if not resp.ok:
            attempts.append(resp.reason())
            continue
        if resp.body[:4] == b'%PDF':
            why = check_pdf(resp, item['doi'], item.get('title', ''))
            if not why:
                return Got('pdf', resp.body, u, 'crossref-tdm'), ''
            attempts.append(why)
            continue
        if resp.body.lstrip()[:1] == b'<' and b'<html' not in resp.body[:2000].lower():
            title, text = xml_to_text(resp.body)
            if not text_ok(text):
                return Got('text', text, u, 'crossref-tdm', title), ''
            attempts.append('thin')
            continue
        attempts.append('not_pdf(html)')
    return None, _worst(attempts, 'no_tdm_link')


def ch_institution(http, item, env):
    ihttp = env.get('institution_http')
    if ihttp is None:
        return None, 'skip_not_configured'
    cap = int(env.get('institution_cap') or 0)
    used = env.setdefault('institution_used', 0)
    if cap and used >= cap:
        return None, 'skip_daily_cap'
    env['institution_used'] = used + 1
    target = 'https://doi.org/%s' % item['doi']
    prefix = os.environ.get('KB_EZPROXY_PREFIX', '').strip()
    url = prefix + urllib.parse.quote(target, safe='') if prefix else target
    r = ihttp.get(url, headers={'Accept': 'text/html,application/xhtml+xml'})
    if r.ok and r.body[:4] == b'%PDF':
        why = check_pdf(r, item['doi'], item.get('title', ''))
        return (Got('pdf', r.body, url, 'institution'), '') if not why else (None, why)
    pdf_url, why = landing_pdf_url(r)
    if not pdf_url:
        return None, why
    r2 = ihttp.get(pdf_url, headers={'Accept': 'application/pdf'})
    why = check_pdf(r2, item['doi'], item.get('title', ''))
    return (Got('pdf', r2.body, pdf_url, 'institution'), '') if not why else (None, why)


# ─────────────────────── 出版商落地页（第七轮） ───────────────────────
# 用户反馈（2026-12-14）："大部分期刊在官网文献页面都有 PDF 的下载接口"。
# 本通道：doi.org 跳转到出版商文章页 → 页面元数据 citation_pdf_url（Highwire/PRISM，
# 几乎所有出版商都有）→ 出版商 PDF 地址规则（Atypon /doi/pdf/、Springer /content/pdf/ …）→
# 用**你本人的访问权限**下载（校园 IP / VPN 直连；配置了 cookies.txt 或 HTTP 代理时一并使用）。
# 规矩：按域名限速（默认 ≥5 秒/次）、每域名每日上限、遵守 robots.txt；遇到验证码/机器人挑战
# **只退避**（本次停用该域名、14 天后再试），从不尝试绕过。PDF 必须对得上 DOI 或标题。
PUBLISHER_UA = BROWSER_UA + ' PlantSciKB/2.0'
_CAPTCHA = re.compile(r'captcha|cf-challenge|challenge-platform|cf_chl_|just a moment\.\.\.|'
                      r'are you a robot|verify you are human|unusual traffic|bot detection|'
                      r'perimeterx|px-captcha|datadome|distil_r_captcha', re.I)
_CHALLENGE_200 = re.compile(r'just a moment\.\.\.|cf-challenge|challenge-platform|are you a robot|'
                            r'verify you are human|unusual traffic|px-captcha|attention required', re.I)
_PAYWALL = re.compile(r'access through your institution|purchase (this )?(article|pdf)|buy (this )?article|'
                      r'get access|subscribe to (this )?journal|log ?in to (view|access)|'
                      r'rent this article|check access|institutional login|sign in to access', re.I)

# 出版商 PDF 地址规则：(域名后缀, 文章页路径正则, PDF 路径模板)。{doi} 为 DOI，{m1} 为第 1 个捕获组。
PUBLISHER_RULES = [
    ('onlinelibrary.wiley.com', r'/doi/(?:abs/|full/|epdf/)?(10\.[^?#]+)', '/doi/pdfdirect/{m1}'),
    ('onlinelibrary.wiley.com', r'/doi/(?:abs/|full/|epdf/)?(10\.[^?#]+)', '/doi/pdf/{m1}'),
    ('link.springer.com', r'/article/(10\.[^?#]+)', '/content/pdf/{m1}.pdf'),
    ('nature.com', r'/articles/([^/?#]+)', '/articles/{m1}.pdf'),
    ('biomedcentral.com', r'/articles/(10\.[^?#]+)', '/counter/pdf/{m1}'),
    ('sciencedirect.com', r'/science/article/(?:abs/)?pii/([A-Z0-9]+)', '/science/article/pii/{m1}/pdfft?isDTMRedir=true&download=true'),
    ('academic.oup.com', r'(/[a-z0-9]+/article/.+)$', '{m1}'),            # OUP：依赖 citation_pdf_url，这里只占位
    ('frontiersin.org', r'/articles/(10\.[^/?#]+)', '/articles/{m1}/pdf'),
    ('mdpi.com', r'^(/[^?#]+?)/?$', '{m1}/pdf'),
    # Atypon 平台（PNAS、Science、ACS、T&F、APS、Annual Reviews、ASPB 旧站、CSIRO、NRC 等）
    ('', r'/doi/(?:abs/|full/|epdf/|epub/)?(10\.[^?#]+)', '/doi/pdf/{m1}'),
]


class PublisherState(object):
    """跨线程共享：每域名的最近请求时间、今日次数、robots 判定、本次是否被挑战拦下。"""

    def __init__(self, gap=None, domain_cap=None):
        import threading
        self.gap = float(gap if gap is not None else os.environ.get('KB_PUBLISHER_GAP', '5') or 5)
        self.cap = int(domain_cap if domain_cap is not None else os.environ.get('KB_PUBLISHER_DOMAIN_MAX', '40') or 40)
        self.lock = threading.Lock()
        self.host_locks = {}
        self.last = {}
        self.count = {}
        self.blocked = {}        # host -> 原因（本次运行不再访问）
        self.robots = {}         # host -> RobotFileParser | None
        self.fails = {}          # host -> 连续 403 次数

    def host_lock(self, host):
        with self.lock:
            return self.host_locks.setdefault(host, __import__('threading').Lock())


def publisher_http():
    """出版商通道的 HTTP 客户端：配置了机构代理/cookies 时用机构客户端，否则用本机网络（校园 IP/VPN）
    并保留会话 cookies（多数出版商要求先访问文章页、再带同一会话下载 PDF）。"""
    ih = institution_http()
    if ih is not None:
        return ih
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    return Http(opener, ua=PUBLISHER_UA)


def _host(url):
    return urllib.parse.urlparse(url).netloc.lower()


def _host_match(host, suffix):
    """EZproxy 会把 onlinelibrary.wiley.com 改写成 onlinelibrary-wiley-com.ezproxy.xxx.edu.cn。"""
    return host.endswith(suffix) or (suffix.replace('.', '-') in host)


def _robots_ok(http, st, url):
    """robots.txt 允许本工具访问该路径？取不到 robots.txt 时按允许处理（标准做法）。"""
    import urllib.robotparser
    host = _host(url)
    if host not in st.robots:
        rp = None
        r = http.get('%s://%s/robots.txt' % (urllib.parse.urlparse(url).scheme or 'https', host),
                     headers={'Accept': 'text/plain'})
        if r.ok and r.body:
            rp = urllib.robotparser.RobotFileParser()
            rp.parse(r.body.decode('utf-8', 'replace').splitlines())
        st.robots[host] = rp
    rp = st.robots[host]
    return True if rp is None else rp.can_fetch('PlantSciKB', url)


def _polite_get(http, st, url, accept, trace=None, referer=''):
    """按域名限速 + 每日上限 + robots + 挑战检测。返回 (Resp|None, reason)。"""
    host = _host(url)
    if host in st.blocked:
        return None, 'domain_blocked@%s' % host
    with st.host_lock(host):
        if st.count.get(host, 0) >= st.cap:
            return None, 'domain_cap@%s' % host
        if not _robots_ok(http, st, url):
            if trace is not None:
                trace.append('robots.txt 不允许: %s' % url)
            return None, 'robots_disallow@%s' % host
        wait = st.gap - (time.time() - st.last.get(host, 0))
        if wait > 0:
            time.sleep(wait)
        hdr = {'Accept': accept, 'User-Agent': PUBLISHER_UA}
        if referer:
            hdr['Referer'] = referer
        r = http.get(url, headers=hdr)
        st.last[host] = time.time()
        st.count[host] = st.count.get(host, 0) + 1
    if trace is not None:
        trace.append('GET %s → %s %s%s' % (url, r.status or r.error, (r.ctype or '')[:30],
                                           ('（跳转到 %s）' % r.url) if r.url and r.url != url else ''))
    body_head = (r.body or b'')[:20000].decode('utf-8', 'replace') if r.body[:4] != b'%PDF' else ''
    # 200 页面里常有评论区的 reCAPTCHA 脚本：只有"强挑战特征且不是文章页"才判为挑战
    challenge_200 = (r.ok and body_head and _CHALLENGE_200.search(body_head)
                     and 'citation_title' not in body_head)
    if r.status in (403, 429, 503) or challenge_200:
        if challenge_200 or r.status == 429 or _CAPTCHA.search(body_head or ''):
            st.blocked[_host(r.url or url)] = 'captcha'
            return None, 'captcha@%s' % _host(r.url or url)
        st.fails[host] = st.fails.get(host, 0) + 1
        if st.fails[host] >= 3:
            st.blocked[host] = 'http_403×3'
        return None, 'http_%s@%s' % (r.status, host)
    st.fails[host] = 0
    if not r.ok:
        if r.error:                 # 断网/超时不是某个域名的问题：不带 @域名，让通道熔断照常生效
            return None, r.reason()
        return None, '%s@%s' % (r.reason(), host)
    return r, ''


def resolve_doi(http, doi, trace=None):
    """DOI → 出版商文章页地址（doi.org 句柄 API，不访问出版商）。失败时退回 https://doi.org/<doi>。"""
    r = http.get('https://doi.org/api/handles/%s' % urllib.parse.quote(doi, safe='/'),
                 headers={'Accept': 'application/json'})
    url = ''
    if r.ok:
        try:
            for v in r.json().get('values') or []:
                if v.get('type') == 'URL':
                    url = (v.get('data') or {}).get('value') or ''
                    break
        except ValueError:
            url = ''
    if trace is not None:
        trace.append('DOI 解析: %s → %s' % (doi, url or '（句柄 API 不可用，走 doi.org 跳转）'))
    return url if url.startswith('http') else 'https://doi.org/%s' % doi


def publisher_pdf_candidates(resp):
    """文章页 → PDF 候选地址：页面元数据优先，其次出版商地址规则。"""
    out = []
    u, _ = landing_pdf_url(resp)
    if u:
        out.append(u)
    final = resp.url or ''
    pu = urllib.parse.urlparse(final)
    host = pu.netloc.lower()
    for suffix, rx, tpl in PUBLISHER_RULES:
        if suffix and not _host_match(host, suffix):
            continue
        m = re.search(rx, pu.path)
        if not m:
            continue
        path = tpl.replace('{m1}', m.group(1))
        cand = urllib.parse.urlunparse((pu.scheme or 'https', pu.netloc, path.split('?')[0], '',
                                        path.split('?')[1] if '?' in path else '', ''))
        if cand != final and cand not in out:
            out.append(cand)
    return out[:4]


def ch_publisher(http, item, env):
    """出版商落地页 PDF（用本人的访问权限；见上方说明）。"""
    st = env.get('pub_state')
    if st is None:
        st = env.setdefault('pub_state', PublisherState())
    phttp = env.get('publisher_http') or env.get('institution_http') or http
    trace = env.get('trace')
    landing = resolve_doi(http, item['doi'], trace)        # 先拿到出版商地址，才能按出版商域名限速
    prefix = os.environ.get('KB_EZPROXY_PREFIX', '').strip()
    if prefix and not landing.startswith(prefix):
        landing = prefix + urllib.parse.quote(landing, safe='')
    r, why = _polite_get(phttp, st, landing, 'text/html,application/xhtml+xml', trace)
    if r is None:
        return None, why
    host = _host(r.url or landing)
    if r.body[:4] == b'%PDF':
        why = check_pdf(r, item['doi'], item.get('title', ''))
        return (Got('pdf', r.body, r.url, 'publisher:%s' % host), '') if not why else (None, '%s@%s' % (why, host))
    cands = publisher_pdf_candidates(r)
    html = r.body[:400000].decode('utf-8', 'replace')
    if trace is not None:
        trace.append('PDF 候选: %s' % (', '.join(cands) or '（无）'))
    if not cands:
        return None, ('paywall@%s' % host) if _PAYWALL.search(html) else ('landing_no_pdf_link@%s' % host)
    last = ''
    for c in cands:
        r2, why2 = _polite_get(phttp, st, c, 'application/pdf,application/octet-stream;q=0.9,*/*;q=0.5', trace,
                               referer=r.url or landing)
        if r2 is None:
            last = why2
            if why2.startswith(('captcha', 'domain_')):
                break
            continue
        if r2.body[:4] != b'%PDF':
            h2 = r2.body[:200000].decode('utf-8', 'replace')
            last = ('paywall_html@%s' % _host(r2.url or c)) if (_PAYWALL.search(h2) or '<html' in h2[:2000].lower()) \
                else ('not_pdf@%s' % _host(c))
            continue
        why3 = check_pdf(r2, item['doi'], item.get('title', ''))
        if not why3:
            return Got('pdf', r2.body, c, 'publisher:%s' % _host(c)), ''
        last = '%s@%s' % (why3, _host(c))
    if _PAYWALL.search(html) and (not last or last.startswith(('http_404', 'http_401', 'not_pdf'))):
        return None, 'paywall@%s' % host        # 文章页本身就显示"购买/机构登录"，规则候选 404 只是结果
    return None, last or 'landing_no_pdf_link@%s' % host


CHANNEL_FUNCS = {'epmc': ch_epmc, 'unpaywall': ch_unpaywall, 'openalex': ch_openalex,
                 'biorxiv': ch_biorxiv, 'crossref': ch_crossref, 'publisher': ch_publisher,
                 'institution': ch_institution}


# ─────────────────────────── 台账 ───────────────────────────
def load_ledger(path=None):
    try:
        with io.open(path or LEDGER_PATH, encoding='utf-8') as fh:
            d = json.load(fh)
        d.setdefault('dois', {})
        d.setdefault('meta', {})
        return d
    except (OSError, ValueError):
        return {'dois': {}, 'meta': {}}


def save_ledger(led, path=None):
    path = path or LEDGER_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with io.open(tmp, 'w', encoding='utf-8', newline='\n') as fh:
        json.dump(led, fh, ensure_ascii=False, indent=0, sort_keys=True)
    os.replace(tmp, path)


def _add_days(day, n):
    return (_dt.date.fromisoformat(day) + _dt.timedelta(days=n)).isoformat()


def record(led, doi, channel, reason, today=None, source=''):
    today = today or _today()
    rec = led['dois'].setdefault(doi_key(doi), {'doi': doi, 'first': today, 'channels': {}})
    rec['last'] = today
    if reason == 'ok':
        rec['channels'][channel] = {'reason': 'ok', 'date': today, 'next': ''}
        if source:
            rec['channels'][channel]['source'] = source
        rec['status'] = 'ok'
        rec['got'] = channel
        return
    days = recheck_days(reason)
    if reason.startswith('skip'):
        rec['channels'][channel] = {'reason': reason, 'date': '', 'next': ''}
    else:
        rec['channels'][channel] = {'reason': reason, 'date': today,
                                    'next': _add_days(today, days if days is not None else 0)}
    rec.setdefault('status', 'missing')


def channel_due(led, doi, channel, today=None):
    today = today or _today()
    rec = led['dois'].get(doi_key(doi))
    if not rec:
        return True
    c = rec.get('channels', {}).get(channel)
    if not c:
        return True
    if c.get('reason') == 'ok':
        return False
    return not c.get('next') or c['next'] <= today


def next_retry(led, doi, channels):
    rec = led['dois'].get(doi_key(doi)) or {}
    dates = []
    for ch in channels:
        c = (rec.get('channels') or {}).get(ch)
        if not c or not c.get('next'):
            return ''
        dates.append(c['next'])
    return min(dates) if dates else ''


# ─────────────────────────── 已有全文 ───────────────────────────
def have_fulltext_keys():
    keys = set()
    for d, ext in ((PDF_DIR, '.pdf'), (TXT_DIR, '.txt')):
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for n in names:
            if n.lower().endswith(ext) and not n.startswith('_'):
                m = re.search(r'(10\.\d{4,}.+?)\.(?:pdf|txt)$', n, re.I)
                if m:
                    keys.add(doi_key(m.group(1)))
    return keys


def save_got(item, got, today=None):
    """落盘并登记来源。返回写入的文件路径。"""
    today = today or _today()
    slug = doi_slug(item['doi'])
    if got.kind == 'pdf':
        os.makedirs(PDF_DIR, exist_ok=True)
        path = os.path.join(PDF_DIR, slug + '.pdf')
        tmp = path + '.tmp'
        with open(tmp, 'wb') as fh:
            fh.write(got.data)
        os.replace(tmp, path)
    else:
        os.makedirs(TXT_DIR, exist_ok=True)
        path = os.path.join(TXT_DIR, slug + '.txt')
        header = '# %s\n\n<!-- source: %s | %s -->\n\n' % (
            got.title or item.get('title') or item['doi'], got.source, item['doi'])
        tmp = path + '.tmp'
        with io.open(tmp, 'w', encoding='utf-8', newline='\n') as fh:
            fh.write(header + got.data.strip() + '\n')
        os.replace(tmp, path)
        with io.open(os.path.join(TXT_DIR, '_index.txt'), 'a', encoding='utf-8') as fh:
            fh.write('%s\t%s\n' % (item['doi'], got.source))
    log_source(item['doi'], channel_of(got.source), os.path.basename(path), got.url, today)
    return path


def channel_of(source):
    s = source.lower()
    if s.startswith('publisher:'):
        return 'publisher'
    for ch, keys in (('epmc', ('europe pmc',)), ('unpaywall', ('unpaywall',)),
                     ('openalex', ('openalex',)), ('biorxiv', ('biorxiv', 'medrxiv')),
                     ('crossref', ('crossref',)), ('institution', ('institution',)),
                     ('inbox', ('inbox',))):
        if any(k in s for k in keys):
            return ch
    return s.split(':')[0] or 'unknown'


def log_source(doi, channel, fname, url, today=None):
    os.makedirs(MAPS_DIR, exist_ok=True)
    new = not os.path.exists(SOURCES_PATH)
    with io.open(SOURCES_PATH, 'a', encoding='utf-8', newline='\n') as fh:
        if new:
            fh.write('doi\tchannel\tfile\turl\tdate\n')
        fh.write('%s\t%s\t%s\t%s\t%s\n' % (doi, channel, fname, (url or '').replace('\t', ' '),
                                            today or _today()))


def load_sources():
    out = {}
    try:
        with io.open(SOURCES_PATH, encoding='utf-8') as fh:
            next(fh, None)
            for line in fh:
                p = line.rstrip('\n').split('\t')
                if len(p) >= 5 and p[0]:
                    out[doi_key(p[0])] = {'channel': p[1], 'file': p[2], 'url': p[3], 'date': p[4]}
    except OSError:
        pass
    return out


# ─────────────────────────── 待补清单 ───────────────────────────
def backlog_items(papers=None, have=None):
    """库内无全文的论文 → 按优先级排序：核心期刊 > 新 > 有主题归属。"""
    import kb_scan
    papers = papers if papers is not None else kb_scan.scan_papers()
    have = have if have is not None else have_fulltext_keys()
    try:
        import lit_config
        is_core = lit_config.is_core_journal
    except Exception:
        is_core = None
    seen, out = set(), []
    for p in papers:
        k = p.get('doi_key') or doi_key(p.get('doi'))
        if not k or not k.startswith('10.') or k in have or k in seen:
            continue
        if p.get('article_kind') and p['article_kind'] not in ('research', 'review', ''):
            continue
        seen.add(k)
        core = False
        if is_core is not None:
            try:
                core = bool(is_core(p.get('journal', '')))
            except Exception:
                core = False
        out.append({'doi': p['doi'].strip().rstrip('./'), 'title': p.get('title', ''),
                    'journal': p.get('journal', ''), 'year': p.get('year', ''),
                    'themes': p.get('themes', []), 'core': core, 'pmcid': p.get('pmcid', '')})
    out.sort(key=lambda it: (not it['core'], -(int(it['year']) if str(it['year']).isdigit() else 0),
                             not it['themes'], it['doi']))
    return out


# ─────────────────────────── 主流程 ───────────────────────────
DEFAULT_CHANNEL_BUDGET = {'epmc': 400, 'unpaywall': 400, 'openalex': 400, 'biorxiv': 150,
                          'crossref': 150, 'publisher': 150, 'institution': 60}
HARD_ERRORS = ('net_', 'http_429', 'http_5', 'http_403', 'error_')


def usable_channels(channels, env):
    """去掉本次注定不可用的通道：无邮箱 → Unpaywall；未配置 → 机构。返回 (可用, [(通道, 原因)])。"""
    keep, dropped = [], []
    for ch in channels:
        if ch == 'unpaywall' and not env.get('mailto'):
            dropped.append((ch, '未设置 KB_CONTACT_EMAIL'))
        elif ch == 'institution' and env.get('institution_http') is None:
            dropped.append((ch, '未配置机构访问'))
        else:
            keep.append(ch)
    return keep, dropped


def locate(items, channels, led, http=None, env=None, dry_run=False, log=print, today=None,
           force=False, workers=None, max_minutes=None, early_stop_after=None, channel_budget=None,
           breaker=None):
    """并发走通道链。返回 {'ok': [(doi, channel, path)], 'missing': n, 'by_channel': {...}, 'stopped': 原因}。

    2026-12-14 真实运行：200 篇 × 6 通道串行，跑满 90 分钟、净收益 0。现在：
      * 不可用通道直接不试（无邮箱 → 无 Unpaywall；未配置 → 无机构通道）；
      * 多线程并发（workers，默认 6）；
      * 每个通道有本次尝试上限（channel_budget），用完即停用该通道；
      * 通道熔断：连续 breaker 次网络/限流/403 错误 → 本次停用该通道（不写台账，下次照常）；
      * 早停：已处理 early_stop_after 篇仍 0 收获 → 停止本次运行；
      * 总时限 max_minutes（默认 20 分钟）。
    """
    import threading
    from concurrent.futures import ThreadPoolExecutor
    today = today or _today()
    own_http = http is None
    http = http or Http(ua=UA + (' (mailto:%s)' % contact_email() if contact_email() else ''),
                        gap=float(os.environ.get('KB_FULLTEXT_GAP', '0.2') or 0.2))
    env = env if env is not None else {}
    env.setdefault('mailto', contact_email())
    if 'institution' in channels and 'institution_http' not in env:
        env['institution_http'] = institution_http()
        env.setdefault('institution_cap', int(os.environ.get('KB_INSTITUTION_DAILY_MAX', '60') or 60))
    if 'publisher' in channels:
        env.setdefault('pub_state', PublisherState())          # 各线程共享域名限速与挑战状态
        if own_http and 'publisher_http' not in env:
            # 校园 IP / VPN 直连；配置了 cookies.txt 或 HTTP 代理时一并使用（EZproxy 前缀仍走 institution 通道）
            env['publisher_http'] = publisher_http()
    channels, dropped = usable_channels(channels, env)
    for ch, why in dropped:
        log('  · 跳过通道 %s：%s' % (ch, why))
    workers = int(workers or _cfg('workers', 6) or 1)
    max_minutes = float(max_minutes if max_minutes is not None else _cfg('max_minutes', 20))
    early = int(early_stop_after if early_stop_after is not None else _cfg('early_stop_after', 60))
    breaker = int(breaker if breaker is not None else _cfg('breaker', 8))
    budget = dict(DEFAULT_CHANNEL_BUDGET, **(_cfg('channel_budget', {}) or {}))
    budget.update(channel_budget or {})
    deadline = time.time() + max_minutes * 60 if max_minutes > 0 else None
    started = time.time()

    have = have_fulltext_keys()
    res = {'ok': [], 'missing': 0, 'tried': 0, 'skipped_have': 0, 'skipped_notdue': 0,
           'by_channel': {}, 'reasons': {}, 'stopped': '', 'channels': channels,
           'dropped': dropped, 'attempts': {ch: 0 for ch in channels}, 'disabled': {}}
    lock = threading.Lock()
    consec = {ch: 0 for ch in channels}
    done = [0]

    def stop(reason):
        if not res['stopped']:
            res['stopped'] = reason
            log('  ■ 提前停止：%s' % reason)

    def live_channels():
        return [ch for ch in channels if ch not in res['disabled']]

    def take(ch):
        with lock:
            if ch in res['disabled']:
                return False
            if res['attempts'][ch] >= int(budget.get(ch, 10 ** 9)):
                res['disabled'][ch] = '本次预算 %d 次用完' % budget.get(ch)
                log('  · 通道 %s 本次预算用完（%d 次）' % (ch, res['attempts'][ch]))
                return False
            res['attempts'][ch] += 1
            return True

    def after(ch, why):
        with lock:
            # 出版商通道的失败按域名处理（某个出版商拦截不代表其他出版商不可用）：原因带 @host 时不计入通道熔断
            if why and why.startswith(HARD_ERRORS) and '@' not in why:
                consec[ch] += 1
                if consec[ch] >= breaker and ch not in res['disabled']:
                    res['disabled'][ch] = '连续 %d 次网络/限流错误（%s）' % (consec[ch], why)
                    log('  · 熔断通道 %s：连续 %d 次 %s，本次不再尝试' % (ch, consec[ch], why))
            else:
                consec[ch] = 0

    def process(item):
        if res['stopped']:
            return
        if deadline and time.time() > deadline:
            stop('达到本次时限 %.0f 分钟' % max_minutes)
            return
        due = [ch for ch in live_channels() if force or channel_due(led, item['doi'], ch, today)]
        if not live_channels():
            stop('所有通道都已停用（预算用完/熔断）')
            return
        if not due:
            with lock:
                res['skipped_notdue'] += 1
            return
        with lock:
            res['tried'] += 1
        if dry_run:
            log('  [dry] %s → %s' % (item['doi'], ','.join(due)))
            return
        got_any = False
        for ch in due:
            if res['stopped'] or not take(ch):
                continue
            try:
                got, why = CHANNEL_FUNCS[ch](http, item, env)
            except Exception as exc:          # 单个通道异常不拖垮整批
                got, why = None, 'error_%s' % type(exc).__name__
            after(ch, '' if got is not None else (why or ''))
            with lock:
                if got is not None:
                    path = save_got(item, got, today)
                    record(led, item['doi'], ch, 'ok', today, source=getattr(got, 'source', '') or '')
                    res['ok'].append((item['doi'], ch, path))
                    res['by_channel'][ch] = res['by_channel'].get(ch, 0) + 1
                    got_any = True
                else:
                    record(led, item['doi'], ch, why or 'unknown', today)
                    k = '%s:%s' % (ch, why)
                    res['reasons'][k] = res['reasons'].get(k, 0) + 1
            if got_any:
                break
        with lock:
            if not got_any:
                res['missing'] += 1
            done[0] += 1
            n = done[0]
            if n % 10 == 0:
                log('  ...已处理 %d/%d，新获全文 %d，用时 %ds；各通道尝试 %s' % (
                    n, len(items), len(res['ok']), time.time() - started,
                    ' '.join('%s=%d/%d' % (c, res['attempts'][c], res['by_channel'].get(c, 0))
                             for c in channels)))
                save_ledger(led)
            if early and n >= early and not res['ok']:
                stop('已处理 %d 篇仍 0 篇新全文（早停阈值 fulltext.early_stop_after=%d）' % (n, early))

    todo = []
    for item in items:
        if doi_key(item['doi']) in have:
            res['skipped_have'] += 1
        else:
            todo.append(item)
    if not channels:
        res['stopped'] = '没有可用通道'
        return res
    if workers <= 1 or dry_run:
        for item in todo:
            process(item)
            if res['stopped']:
                break
    else:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            list(ex.map(process, todo))
    res['elapsed'] = time.time() - started
    return res


def enabled_channels(spec=None):
    if spec:
        chs = [c.strip() for c in spec.split(',') if c.strip()]
    else:
        chs = list(_cfg('channels', list(CHANNELS)))
    bad = [c for c in chs if c not in CHANNEL_FUNCS]
    if bad:
        raise SystemExit('未知通道: %s（可选 %s）' % (','.join(bad), ','.join(CHANNELS)))
    return chs


def capability_notes(channels):
    notes = []
    if 'unpaywall' in channels and not contact_email():
        notes.append('Unpaywall 已跳过：未设置 KB_CONTACT_EMAIL（设置后这些 DOI 会在下次运行自动补查）')
    if 'institution' in channels and institution_http() is None:
        notes.append('机构通道未配置（KB_EZPROXY_PREFIX / KB_FULLTEXT_PROXY / KB_FULLTEXT_COOKIES 均为空）')
    if 'crossref' in channels and not (os.environ.get('KB_ELSEVIER_API_KEY') or
                                        os.environ.get('KB_WILEY_TDM_TOKEN') or
                                        os.environ.get('KB_TDM_HEADERS_FILE')):
        notes.append('Crossref TDM 未配置出版商令牌：只能拿到无需令牌的 TDM 链接')
    return notes


def main(argv=None):
    ap = argparse.ArgumentParser(description='统一全文定位（合法渠道）')
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument('--from-file', help='DOI 列表文件（每行一个）')
    src.add_argument('--backlog', action='store_true', help='库内所有缺全文的论文（按优先级）')
    ap.add_argument('--budget', type=int, default=0, help='本次最多尝试 N 篇（0=不限）')
    ap.add_argument('--channels', default='', help='逗号分隔，默认取 config fulltext.channels')
    ap.add_argument('--force', action='store_true', help='忽略台账的复查日期')
    ap.add_argument('--emit-new', default='', help='把本次新获全文的 DOI 写入此文件（供深度提炼）')
    ap.add_argument('--workers', type=int, default=None, help='并发线程数（默认 config fulltext.workers=6）')
    ap.add_argument('--max-minutes', type=float, default=None, help='本次总时限（默认 20 分钟）')
    ap.add_argument('--dry-run', action='store_true')
    a = ap.parse_args(argv)

    channels = enabled_channels(a.channels)
    probe_env = {'mailto': contact_email(),
                 'institution_http': institution_http() if 'institution' in channels else None}
    usable, _ = usable_channels(channels, probe_env)
    led = load_ledger()
    if a.from_file:
        with io.open(a.from_file, encoding='utf-8') as fh:
            dois = [l.strip() for l in fh if l.strip().startswith('10.')]
        titles = {}
        try:
            import kb_scan
            titles = {p['doi_key']: p for p in kb_scan.scan_papers() if p.get('doi_key')}
        except Exception:
            pass
        items = [{'doi': d.rstrip('./'), 'title': (titles.get(doi_key(d)) or {}).get('title', '')}
                 for d in dict.fromkeys(dois)]
    else:
        items = backlog_items()
        today = _today()
        # 只看可用通道是否到期：否则"无邮箱时 Unpaywall 永远到期"会让每篇论文都被选中
        items = [it for it in items if a.force or
                 any(channel_due(led, it['doi'], ch, today) for ch in usable)]
    if a.budget:
        items = items[:a.budget]
    print('全文定位：通道 %s；待尝试 %d 篇' % (' → '.join(channels), len(items)))
    for n in capability_notes(channels):
        print('  ⚠ ' + n)
    res = locate(items, channels, led, dry_run=a.dry_run, force=a.force,
                 workers=a.workers, max_minutes=a.max_minutes)
    if not a.dry_run:
        led['meta']['last_run'] = _today()
        save_ledger(led)
    if a.emit_new:
        with io.open(a.emit_new, 'w', encoding='utf-8') as fh:
            fh.write('\n'.join(d for d, _, _ in res['ok']))
    print('\n=== 全文定位完成 ===')
    print('  尝试 %d 篇；新获全文 %d；仍缺 %d；未到复查日跳过 %d；已有全文跳过 %d；用时 %.0fs'
          % (res['tried'], len(res['ok']), res['missing'], res['skipped_notdue'], res['skipped_have'],
             res.get('elapsed', 0)))
    if res.get('stopped'):
        print('  提前停止：%s' % res['stopped'])
    for ch, why in res.get('disabled', {}).items():
        print('  通道停用 %-10s %s' % (ch, why))
    if res.get('attempts'):
        print('  各通道 尝试/命中: ' + ' '.join('%s %d/%d' % (c, n, res['by_channel'].get(c, 0))
                                          for c, n in res['attempts'].items()))
    print('SUMMARY fulltext_new=%d tried=%d stopped=%d' % (len(res['ok']), res['tried'],
                                                         int(bool(res.get('stopped')))))
    for ch in channels:
        if res['by_channel'].get(ch):
            print('    %-12s +%d' % (ch, res['by_channel'][ch]))
    if res['reasons']:
        print('  未获原因（通道:原因）Top 10:')
        for k, v in sorted(res['reasons'].items(), key=lambda kv: -kv[1])[:10]:
            print('    %-36s %d' % (k, v))
    return 0


if __name__ == '__main__':
    sys.exit(main())

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pubmed_client.py — NCBI E-utilities 的唯一客户端（检索 + 批量抓取 + 解析）。

替代优化前散落在 daily_update / multi_source_search / journal_focus_search
里的三套 esearch/efetch 实现，解决：

1. **逐篇 efetch**：旧实现每个 PMID 起一次 curl，几百篇候选要几百次请求，
   线上 41/50 次运行被超时杀掉。现在按批（默认 100 个 PMID/次）抓取。
2. **无限速/无重试**：NCBI 无 key 限 3 次/秒，超限返回 429；旧代码直接
   当作"0 结果"。现在统一限速，429/5xx/网络错误指数退避重试。
3. **日期口径**：旧检索用 [Date - Publication]，回溯 1 天时会漏掉
   "今天才进入 PubMed、但出版日期在之前"的文章（大量提前在线文章如此）。
   默认改为 Entrez 日期（edat，见 config/search.yaml: retrieval.date_field）。
4. **API key / 联系邮箱**：支持 NCBI_API_KEY 与 KB_CONTACT_EMAIL。

网络函数 `_post` 可在测试中替换（tests/ 里离线回放 XML 夹具）。
"""
import json
import re
import sys
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta

try:
    from text_utils import xml_text
except Exception:  # pragma: no cover
    def xml_text(el):
        return '' if el is None else ' '.join(''.join(el.itertext()).split())

EUTILS = 'https://eutils.ncbi.nlm.nih.gov/entrez/eutils/'
TOOL = 'PlantSciKB'


class PubMedError(RuntimeError):
    pass


# ─────────────────────────── 传输层 ───────────────────────────
_lock = threading.Lock()
_last_call = [0.0]


def _cfg():
    try:
        import lit_config
        return lit_config
    except Exception:
        return None


def _api_key():
    c = _cfg()
    return c.ncbi_api_key() if c else ''


def _email():
    c = _cfg()
    return c.contact_email() if c else ''


def _throttle():
    gap = 0.11 if _api_key() else 0.35
    with _lock:
        wait = _last_call[0] + gap - time.time()
        if wait > 0:
            time.sleep(wait)
        _last_call[0] = time.time()


def _post(endpoint, params, timeout=30):
    """真实网络调用（测试中可被替换）。返回响应文本。"""
    import requests
    c = _cfg()
    ua = c.user_agent() if c else TOOL
    resp = requests.post(EUTILS + endpoint, data=params, timeout=(10, timeout),
                         headers={'User-Agent': ua})
    if resp.status_code == 429 or resp.status_code >= 500:
        raise PubMedError('HTTP %d' % resp.status_code)
    resp.raise_for_status()
    return resp.text


def call(endpoint, params, retries=3, timeout=30):
    """带限速 + 重试的 E-utilities 调用。term 放在 POST 体内，避免 414。"""
    p = dict(params)
    p.setdefault('tool', TOOL)
    if _email():
        p.setdefault('email', _email())
    if _api_key():
        p.setdefault('api_key', _api_key())
    last = None
    for attempt in range(retries + 1):
        _throttle()
        try:
            return _post(endpoint, p, timeout=timeout)
        except Exception as exc:  # 网络、429、5xx
            last = exc
            if attempt < retries:
                wait = min(30, 2 * (2 ** attempt))
                print('  ⚠ E-utilities %s 失败(%s)，%ds 后重试 %d/%d'
                      % (endpoint, str(exc)[:60], wait, attempt + 1, retries),
                      file=sys.stderr, flush=True)
                time.sleep(wait)
    raise PubMedError('%s 重试 %d 次仍失败: %s' % (endpoint, retries, last))


# ─────────────────────────── 检索 ───────────────────────────
def esearch(term, days=None, retmax=50, date_field=None, sort='date'):
    """返回 PMID 列表（字符串）。

    days=None 表示不加日期限制。date_field: edat(默认)/pdat/mdat。
    失败抛 PubMedError —— 调用方决定"记为失败"还是"降级"，而不是静默当 0 结果。
    """
    if date_field is None:
        c = _cfg()
        date_field = (c.retrieval('date_field', 'edat') if c else 'edat')
    params = {'db': 'pubmed', 'term': term, 'retmax': str(int(retmax)),
              'retmode': 'json', 'sort': sort}
    if days:
        if date_field == 'pdat':
            # 兼容旧口径：出版日期 >= 起点（含未来出版日期）
            start = (datetime.now() - timedelta(days=int(days))).strftime('%Y/%m/%d')
            params['term'] = '(%s) AND ("%s"[Date - Publication] : "3000"[Date - Publication])' % (term, start)
        else:
            params['datetype'] = date_field
            params['reldate'] = str(int(days))
    text = call('esearch.fcgi', params)
    try:
        data = json.loads(text)
    except ValueError:
        raise PubMedError('esearch 返回非 JSON（前 80 字符: %r）' % text[:80])
    res = data.get('esearchresult', {})
    if 'ERROR' in res:
        raise PubMedError('esearch 错误: %s' % res['ERROR'])
    return list(res.get('idlist', []))


def efetch(pmids, batch=None):
    """批量抓取 PubMed 记录，返回 {pmid: paper_dict}。单批失败不影响其他批。"""
    if batch is None:
        c = _cfg()
        batch = int(c.retrieval('efetch_batch', 100)) if c else 100
    ids = [str(p) for p in pmids if str(p).strip()]
    out = {}
    for i in range(0, len(ids), batch):
        chunk = ids[i:i + batch]
        try:
            xml = call('efetch.fcgi', {'db': 'pubmed', 'id': ','.join(chunk),
                                       'retmode': 'xml'}, timeout=60)
        except PubMedError as exc:
            print('  ⚠ efetch 批次 %d-%d 失败: %s' % (i, i + len(chunk), exc),
                  file=sys.stderr, flush=True)
            continue
        for paper in parse_pubmed_xml(xml):
            out[paper['pmid']] = paper
    return out


# ─────────────────────────── 解析 ───────────────────────────
_MONTHS = {m: i for i, m in enumerate(
    ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'], 1)}


def _pub_date(art):
    """出版年与 YYYY-MM（尽力而为）：PubDate/Year → MedlineDate → ArticleDate。"""
    pd = art.find('.//Article/Journal/JournalIssue/PubDate')
    year = month = ''
    if pd is not None:
        year = xml_text(pd.find('Year'))
        mon = xml_text(pd.find('Month')).lower()[:3]
        if mon.isdigit():
            month = '%02d' % int(mon)
        elif mon in _MONTHS:
            month = '%02d' % _MONTHS[mon]
        if not year:
            m = re.search(r'(19|20)\d{2}', xml_text(pd.find('MedlineDate')))
            year = m.group(0) if m else ''
    if not year:
        ad = art.find('.//Article/ArticleDate')
        if ad is not None:
            year = xml_text(ad.find('Year'))
            mon = xml_text(ad.find('Month'))
            if mon.isdigit():
                month = '%02d' % int(mon)
    return year, ('%s-%s' % (year, month) if year and month else year)


def parse_article(art, pmid_hint=''):
    """单个 <PubmedArticle> 元素 → paper dict。"""
    mc = art.find('./MedlineCitation')
    pmid = xml_text(mc.find('./PMID')) if mc is not None else ''
    pmid = pmid or str(pmid_hint or '')
    title = xml_text(art.find('.//ArticleTitle'))
    journal = xml_text(art.find('.//Journal/Title'))
    journal_abbrev = xml_text(art.find('.//Journal/ISOAbbreviation'))
    year, pub_date = _pub_date(art)

    abstract_parts = []
    for node in art.findall('.//Abstract/AbstractText'):
        label = node.get('Label', '')
        txt = xml_text(node)
        if txt:
            abstract_parts.append('%s: %s' % (label, txt) if label else txt)
    abstract = '\n\n'.join(abstract_parts)

    # DOI/PMCID 只读本文 ArticleIdList（不能递归进 ReferenceList，见 2026-11-03 事故）
    doi = pmcid = ''
    id_list = art.find('./PubmedData/ArticleIdList')
    if id_list is not None:
        for aid in id_list.findall('./ArticleId'):
            t = aid.get('IdType', '')
            if t == 'doi' and not doi:
                doi = (aid.text or '').strip()
            elif t == 'pmc' and not pmcid:
                pmcid = (aid.text or '').strip()
    if not doi:
        for el in art.findall('./MedlineCitation/Article/ELocationID'):
            if el.get('EIdType') == 'doi':
                doi = (el.text or '').strip()
                break

    authors = []
    for a in art.findall('./MedlineCitation/Article/AuthorList/Author')[:10]:
        last = xml_text(a.find('LastName'))
        given = xml_text(a.find('ForeName'))
        coll = xml_text(a.find('CollectiveName'))
        name = ' '.join(x for x in (given, last) if x).strip() or coll
        if name:
            authors.append(name)

    keywords = [t for t in (xml_text(m) for m in
                            art.findall('.//MeshHeading/DescriptorName')[:10]) if t]
    author_kw = [t for t in (xml_text(k) for k in art.findall('.//KeywordList/Keyword')) if t]
    pub_types = [t for t in (xml_text(p) for p in art.findall('.//PublicationTypeList/PublicationType')) if t]

    try:
        from species_registry import has_plant_species
        is_plant = has_plant_species(title + ' ' + abstract)
    except Exception:  # pragma: no cover
        is_plant = bool(re.search(r'\bplants?\b', (title + ' ' + abstract), re.I))

    return {
        'pmid': pmid, 'pmcid': pmcid, 'doi': doi, 'title': title,
        'journal': journal, 'journal_abbrev': journal_abbrev,
        'year': year, 'pub_date': pub_date,
        'first_author': authors[0] if authors else '',
        'authors': authors, 'abstract': abstract,
        'keywords': keywords, 'author_keywords': author_kw[:15],
        'pub_types': pub_types, 'is_plant': is_plant,
        'source': 'pubmed',
    }


def parse_pubmed_xml(xml):
    """efetch XML（可含多篇）→ paper dict 列表。解析失败返回 []。"""
    if isinstance(xml, str):
        xml = xml.encode('utf-8', 'replace')
    try:
        root = ET.fromstring(xml)
    except Exception as exc:
        print('  ⚠ PubMed XML 解析失败: %s' % exc, file=sys.stderr)
        return []
    arts = [root] if root.tag == 'PubmedArticle' else root.findall('.//PubmedArticle')
    return [parse_article(a) for a in arts]

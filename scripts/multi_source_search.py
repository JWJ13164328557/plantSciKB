#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
多源文献检索（补充通道）：Crossref / OpenAlex / Semantic Scholar /（可选）网页

用法:
    python3 multi_source_search.py [--days 30] [--max 20] [--sources crossref,openalex,s2,web]

输出: $KB_BASE/.pipeline_state/multi_source_candidates.json（统一格式，由
      daily_full_pipeline 的 phase3b 经 paper_intake 统一闸门导入）

2026-12 重构
------------
* 检索主题来自 config/search.yaml（channels 含 multisource 的主题），与 PubMed 通道同源；
* 候选文件不再写进代码目录 scripts/（旧版把运行数据和代码混在一起，还被 git 提交）；
* 跨来源合并按 DOI 归一化键（大小写/URL 前缀）—— 旧版同一 DOI 大小写不同会重复；
* 旧版每个查询都调一次 PubMed esearch 但结果被丢弃（只打印计数），白白消耗限额，已移除；
* Crossref 年份回退 published-online / issued（旧版只读 published-print，常为空）；
* 联系邮箱从配置/环境变量读取，不再写死占位邮箱。
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from kb_paths import STATE_DIR
import lit_config
from paper_ids import doi_key
from species_registry import build_search_or_clause_plain

OUTPUT = os.path.join(STATE_DIR, 'multi_source_candidates.json')
PLANT_SPECIES = build_search_or_clause_plain()


def build_queries():
    """[(topic_id, 关键词串)]。非 PubMed 引擎是相关度检索，物种约束交给入库闸门。"""
    return [(t['id'], lit_config.plain_topic_query(t, 'multisource') + ' plant')
            for t in lit_config.topics('multisource')]


SEARCH_QUERIES = [q for _t, q in build_queries()]   # 兼容旧名


def http_get(url, timeout=15, retries=2):
    """HTTP GET with retries. Uses curl subprocess so that the connect/TLS-handshake
    phase is bounded by --connect-timeout/--max-time (urllib's timeout doesn't govern
    the SSL handshake, which left api.openalex.org's ~18s handshake to stall batches)."""
    import subprocess as _sp
    for attempt in range(retries + 1):
        try:
            r = _sp.run(
                ['curl', '-sS', '--max-time', str(max(int(timeout), 15)),
                 '--connect-timeout', '8', '--http1.1',
                 '-A', lit_config.user_agent(), url],
                capture_output=True, text=True, timeout=int(timeout) + 10)
            if r.returncode != 0:
                err = (r.stderr or r.stdout or '').strip()[:120]
                raise RuntimeError(f"curl rc={r.returncode}: {err}")
            return json.loads(r.stdout or '{}')
        except Exception as e:
            if '429' in str(e) and attempt < retries:
                wait = 2 ** attempt * 2
                print(f"  ⚠ Rate limited, retry in {wait}s...", file=sys.stderr)
                time.sleep(wait)
                continue
            if attempt == retries:
                print(f"  ⚠ HTTP error: {e}", file=sys.stderr)
    return None


def pubmed_to_plain(query):
    """Convert PubMed query syntax to plain keyword text for non-PubMed APIs"""
    # Remove field specifiers like [Title/Abstract], [All Fields]
    plain = re.sub(r'\[[^\]]+\]', '', query)
    # Remove excessive parentheses
    plain = plain.replace('(', ' ').replace(')', ' ')
    # Unquote double-quoted terms
    plain = plain.replace('"', '')
    # Normalize spaces
    plain = ' '.join(plain.split())
    return plain[:500]


###############################################################################
# SOURCE 2: Semantic Scholar — semantic search + citation-aware
###############################################################################
def search_semantic_scholar(query, days=30, limit=20):
    """Semantic Scholar search — returns papers with DOI, title, year, abstract, OA status"""
    papers = []
    plain = pubmed_to_plain(query)  # Convert PubMed syntax to plain text
    encoded = urllib.parse.quote(plain[:300])
    fields = 'title,authors,year,abstract,externalIds,publicationVenue,openAccessPdf,isOpenAccess,publicationDate'
    url = f'https://api.semanticscholar.org/graph/v1/paper/search?query={encoded}&limit={limit}&fields={fields}'
    
    data = http_get(url, timeout=20, retries=3)  # Retry up to 3x for 429
    if not data:
        return papers
    
    cutoff = (datetime.now() - timedelta(days=days))
    for paper in data.get('data', []):
        pub_date = paper.get('publicationDate') or ''
        try:
            if pub_date:
                pd = datetime.strptime(pub_date[:10], '%Y-%m-%d')
                if pd < cutoff:
                    continue
        except:
            pass
        
        doi = (paper.get('externalIds') or {}).get('DOI', '')
        if not doi:
            continue
        
        venue = paper.get('publicationVenue') or {}
        papers.append({
            'source': 'semantic_scholar',
            'doi': doi,
            'title': paper.get('title', '') or '',
            'journal': venue.get('name', '') or '',
            'year': str(paper.get('year', '')),
            'abstract': paper.get('abstract', '') or '',
            'authors': [a.get('name', '') for a in (paper.get('authors') or [])[:5]],
            'is_oa': paper.get('isOpenAccess', False),
            'oa_pdf': (paper.get('openAccessPdf') or {}).get('url', ''),
        })
    return papers


###############################################################################
# SOURCE 3: OpenAlex — author/institution/concept expansion
###############################################################################
def search_openalex(query, days=30, limit=20):
    """OpenAlex search — rich metadata: authors, institutions, concepts"""
    papers = []
    plain = pubmed_to_plain(query)  # Convert PubMed syntax
    encoded = urllib.parse.quote(plain[:500])
    from_date = (datetime.now() - timedelta(days=days)).strftime('%Y-%m-%d')
    url = (f'https://api.openalex.org/works?search={encoded}'
           f'&filter=from_publication_date:{from_date},type:article,is_paratext:false'
           f'&per_page={limit}&sort=publication_date:desc')
    
    # 2026-09-14: api.openalex.org 在本 WSL 网络下 TCP/SSL 慢(常超时); 属补充来源,
    # 用短超时+少重试快速失败, 避免每查询等 20s 拖垮整批. PubMed/Crossref 为主通道.
    data = http_get(url, timeout=6, retries=1)
    if not data:
        return papers
    
    for work in data.get('results', []):
        doi = work.get('doi', '')
        if not doi:
            continue
        # Clean doi prefix
        doi_fixed = doi.replace('https://doi.org/', '')
        
        # Authors with institutions
        authors = []
        for a in (work.get('authorships') or [])[:5]:
            author_info = a.get('author', {})
            insts = [i.get('display_name', '') for i in (a.get('institutions') or [])[:2]]
            authors.append({
                'name': author_info.get('display_name', ''),
                'institutions': insts
            })
        
        # Primary location (journal)
        loc = work.get('primary_location') or {}
        source = loc.get('source') or {}
        
        # Concepts/topics
        concepts = [c.get('display_name', '') for c in (work.get('concepts') or [])[:5]]
        
        papers.append({
            'source': 'openalex',
            'doi': doi_fixed,
            'title': work.get('title', ''),
            'journal': source.get('display_name', ''),
            'year': str(work.get('publication_year', '')),
            'abstract': '',  # OpenAlex doesn't include abstracts in search results
            'authors': authors,
            'concepts': concepts,
            'is_oa': (work.get('open_access') or {}).get('is_oa', False),
            'cited_by': work.get('cited_by_count', 0),
        })
    return papers


###############################################################################
# SOURCE 4: PubMed/PMC (Core) — already primary via search_pubmed + fetch_full_paper
###############################################################################


###############################################################################
# SOURCE 5: Crossref — DOI/metadata verification, supplementary discovery
###############################################################################
def _crossref_year(item):
    for key in ('published-print', 'published-online', 'issued', 'created'):
        parts = (item.get(key) or {}).get('date-parts') or [[None]]
        if parts and parts[0] and parts[0][0]:
            return str(parts[0][0])
    return ''


def search_crossref(query, days=30, limit=20):
    """Crossref search — good for catching papers not in PubMed/OpenAlex"""
    papers = []
    encoded = urllib.parse.quote(query[:500])
    from_date = (datetime.now() - timedelta(days=days)).strftime('%Y-%m-%d')
    
    # Crossref REST API
    url = (f'https://api.crossref.org/works?query={encoded}'
           f'&filter=from-pub-date:{from_date},type:journal-article'
           f'&rows={limit}&sort=published&order=desc'
           + ('&mailto=' + urllib.parse.quote(lit_config.contact_email())
              if lit_config.contact_email() else ''))
    
    data = http_get(url, timeout=20)
    if not data:
        return papers
    
    for item in data.get('message', {}).get('items', []):
        doi = item.get('DOI', '')
        if not doi:
            continue
        
        authors = []
        for a in (item.get('author') or [])[:5]:
            authors.append(f"{a.get('given', '')} {a.get('family', '')}".strip())
        
        # Journal name
        journal = ''
        container = item.get('container-title', [])
        if container:
            journal = container[0]
        
        # Abstract
        abstract = item.get('abstract', '')
        # Crossref abstracts sometimes have HTML tags
        if abstract:
            abstract = re.sub(r'<[^>]+>', '', abstract)
        
        papers.append({
            'source': 'crossref',
            'doi': doi,
            'title': ' '.join(item.get('title', [''])),
            'journal': journal,
            'year': _crossref_year(item),
            'abstract': abstract[:3000],
            'authors': authors,
        })
    return papers


###############################################################################
# SOURCE 6: Web search — preprints, GitHub, project pages, supplementary info
###############################################################################
def search_web(query, limit=5):
    """
    Web search for non-traditional sources: bioRxiv/arXiv preprints, GitHub repos,
    project pages, supplementary data.
    Uses DuckDuckGo HTML (no API key needed).
    """
    papers = []
    encoded = urllib.parse.quote(f'site:biorxiv.org OR site:arxiv.org OR site:github.com {query}')
    url = f'https://html.duckduckgo.com/html/?q={encoded}'
    
    try:
        import urllib.request as req
        hdrs = {'User-Agent': 'Mozilla/5.0 (compatible; HermesKB/2.0)'}
        rq = req.Request(url, headers=hdrs)
        with req.urlopen(rq, timeout=15) as resp:
            html = resp.read().decode('utf-8', errors='ignore')
        
        # Parse DuckDuckGo HTML results
        from html.parser import HTMLParser
        
        class DDParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.results = []
                self.in_result = False
                self.in_link = False
                self.current = {}
                self.text_buf = []
                self.link_url = ''
            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if tag == 'div' and 'result' in attrs.get('class', ''):
                    self.in_result = True
                    self.current = {'source': 'web'}
                    self.text_buf = []
                if self.in_result and tag == 'a' and 'result__a' in attrs.get('class', ''):
                    self.in_link = True
                    self.link_url = attrs.get('href', '')
            def handle_data(self, data):
                if self.in_link:
                    self.current['title'] = data.strip()
                    self.current['url'] = self.link_url
                elif self.in_result:
                    self.text_buf.append(data.strip())
            def handle_endtag(self, tag):
                if tag == 'a':
                    self.in_link = False
                if tag == 'div' and self.in_result:
                    self.in_result = False
                    self.current['snippet'] = ' '.join(self.text_buf)[:500]
                    if self.current.get('title') and self.current.get('url'):
                        self.results.append(self.current.copy())
        
        parser = DDParser()
        parser.feed(html)
        
        for r in parser.results[:limit]:
            papers.append({
                'source': 'web',
                'doi': '',  # web results typically don't have DOI
                'title': r.get('title', ''),
                'url': r.get('url', ''),
                'snippet': r.get('snippet', ''),
            })
    except Exception as e:
        print(f"  ⚠ Web search error: {e}", file=sys.stderr)
    
    return papers


###############################################################################
# MAIN: Multi-source aggregation
###############################################################################
def _merge(all_candidates, p, src):
    key = doi_key(p.get('doi')) or p.get('url', '')
    if not key:
        return
    if p.get('doi'):
        p['doi'] = doi_key(p['doi'])
    cur = all_candidates.get(key)
    if cur is None:
        p.setdefault('sources', [src])
        all_candidates[key] = p
        return
    for field in ('abstract', 'journal', 'year', 'title'):
        if p.get(field) and not cur.get(field):
            cur[field] = p[field]
    if p.get('concepts'):
        cur['concepts'] = list(dict.fromkeys((cur.get('concepts') or []) + p['concepts']))
    if src not in cur.setdefault('sources', [cur.get('source', '')]):
        cur['sources'].append(src)


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description='多源文献检索（补充通道）')
    ap.add_argument('--days', type=int, default=None)
    ap.add_argument('--max', type=int, default=None)
    ap.add_argument('--sources', default='crossref',
                    help='逗号分隔: crossref,openalex,s2,web（默认只用 crossref）')
    ap.add_argument('--output', default=OUTPUT)
    # 兼容旧参数
    ap.add_argument('--skip-s2', action='store_true', help=argparse.SUPPRESS)
    ap.add_argument('--skip-web', action='store_true', help=argparse.SUPPRESS)
    ap.add_argument('--skip-openalex', action='store_true', help=argparse.SUPPRESS)
    return ap.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    days = args.days or int(lit_config.retrieval('multisource_lookback_days', 30))
    max_results = args.max or int(lit_config.retrieval('multisource_max_per_query', 20))
    sources = {x.strip() for x in args.sources.split(',') if x.strip()}
    if args.skip_s2:
        sources.discard('s2')
    if args.skip_web:
        sources.discard('web')
    if args.skip_openalex:
        sources.discard('openalex')
    queries = build_queries()
    print(f"🔍 Multi-source search: {days} days, {len(queries)} queries, sources={sorted(sources)}")
    print(f"📅 {datetime.now().strftime('%Y-%m-%d %H:%M')}\n")

    all_candidates = {}
    per_source = {}
    for qi, (tid, query) in enumerate(queries):
        print(f"Q{qi + 1} [{tid}]")
        runs = []
        if 's2' in sources:
            runs.append(('semantic_scholar', lambda q=query: search_semantic_scholar(q, days=days, limit=max_results)))
        if 'openalex' in sources:
            runs.append(('openalex', lambda q=query: search_openalex(q, days=days, limit=max_results)))
        if 'crossref' in sources:
            runs.append(('crossref', lambda q=query: search_crossref(q, days=days, limit=max_results)))
        if 'web' in sources and qi < 3:
            runs.append(('web', lambda q=query: search_web(q, limit=3)))
        for src, fn in runs:
            got = fn() or []
            per_source[src] = per_source.get(src, 0) + len(got)
            print(f"  {src}: {len(got)}")
            for p in got:
                p['search_topics'] = [tid]
                _merge(all_candidates, p, src)
        time.sleep(1)

    doi_papers = [v for v in all_candidates.values() if v.get('doi')]
    web_results = [v for v in all_candidates.values() if not v.get('doi')]
    print(f"\n📊 unique candidates: {len(all_candidates)} (DOI {len(doi_papers)}, web {len(web_results)})")
    print(f"   by source (raw hits): {per_source}")
    os.makedirs(os.path.dirname(args.output), exist_ok=True)
    tmp = args.output + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump({'date': datetime.now().strftime('%Y-%m-%d'), 'days': days,
                   'total': len(all_candidates), 'doi_papers': len(doi_papers),
                   'web_results': len(web_results), 'per_source': per_source,
                   'candidates': list(all_candidates.values())}, f, indent=2, ensure_ascii=False)
    os.replace(tmp, args.output)
    print(f"📄 Output: {args.output}")
    if sources and not any(per_source.values()) and sources - {'web'}:
        print('⚠ 所有来源均 0 结果（可能网络不可达）', file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())

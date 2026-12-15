#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""kb_scan.py — 只读扫描知识库，把论文页 / 证据页解析成结构化记录。

供 literature_stats.py（统计报表）与 knowledge_digest.py（知识点梳理）共用，
保证两份报表的口径一致（同一篇论文的期刊/年份/主题只解析一次、只用一种规则）。
"""
import glob
import os
import re

from kb_paths import BASE, CONCEPTS_DIR, LEGACY_CONCEPTS_DIR, EVIDENCE_DIR, PDF_DIR, RAW_DIR
import frontmatter as fmx
from paper_ids import doi_key, pmid_key, title_key

FULLTEXT_DIR = os.path.join(RAW_DIR, 'papers', 'fulltext')
_THIS_YEAR = __import__('datetime').date.today().year


def _unq(v):
    v = (v or '').strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in '"\'':
        v = v[1:-1]
    return v.replace('\\"', '"').strip()


def _section(body, heading):
    m = re.search(r'^##+\s*%s\s*\n(.*?)(?=^##\s|\Z)' % re.escape(heading), body, re.M | re.S)
    return m.group(1).strip() if m else ''


def _fulltext_keys():
    keys = set()
    for d, ext in ((PDF_DIR, '.pdf'), (FULLTEXT_DIR, '.txt')):
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for n in names:
            if n.lower().endswith(ext):
                m = re.search(r'(10\.\d{4,}[A-Za-z0-9._\-/()]+?)(?:\.pdf|\.txt)$', n, re.I)
                if m:
                    k = doi_key(m.group(1).replace('_', '/'))
                    if k:
                        keys.add(k)
    return keys


def paper_files():
    files = sorted(glob.glob(os.path.join(CONCEPTS_DIR, '*.md')))
    files += sorted(glob.glob(os.path.join(LEGACY_CONCEPTS_DIR, 'daily-*.md')))
    return files


def parse_paper(path, fulltext_keys=None):
    try:
        text = open(path, encoding='utf-8', errors='ignore').read()
    except OSError:
        return None
    fm, body = fmx.split(text)
    title = _unq(fmx.get(fm, 'title'))
    if not title:
        m = re.search(r'^#\s+(.+)$', body, re.M)
        title = m.group(1).strip() if m else os.path.basename(path)[:-3]
    journal = _unq(fmx.get(fm, 'journal'))
    year = _unq(fmx.get(fm, 'year'))
    m = re.search(r'\*\*期刊\*\*:?\s*(.+)', body)
    if m:
        line = re.sub(r'\*\*DOI\*\*.*', '', m.group(1)).strip()
        ym = re.search(r'\((\d{4})\)\s*$', line)
        if not year and ym:
            year = ym.group(1)
        if not journal:
            journal = re.sub(r'\s*\([^()]*\)\s*$', '', line).strip()
    year_raw = year or ''
    # 2026-12：真实库出现 2031 这类年份。合理区间 1900 ~ 今年+1（在线优先跨年），其余视为缺失，
    # 原值保留在 year_raw 供 tools/backfill_metadata.py 与统计报表的"年份异常"计数使用。
    if not (re.fullmatch(r'\d{4}', year or '') and 1900 <= int(year) <= _THIS_YEAR + 1):
        year = ''
    doi = _unq(fmx.get(fm, 'doi'))
    themes = [t for t in fmx.parse_list(fmx.get(fm, 'themes')) if t and t != 'other']
    curation = _section(body, '深度提炼')
    sm = re.search(r'\*\*物种\*\*:\s*(.+)', curation)
    species = []
    if sm:
        species = [x.strip() for x in sm.group(1).split(',')
                   if x.strip() and x.strip() not in ('—', '-', 'plant', 'Plant')]
    pm = re.search(r'\*\*主要物种\*\*:\s*(.+)', curation)
    findings = []
    fsec = re.search(r'### 核心发现\s*\n(.*?)(?=\n#{2,3}\s|\Z)', curation, re.S)
    if fsec:
        for ln in fsec.group(1).splitlines():
            ln = re.sub(r'^\s*(?:\d+[.)]|[-*])\s*', '', ln).strip()
            if ln and not ln.startswith('_'):
                findings.append(ln)
    src_type = ''
    st = re.search(r'\*\*来源类型\*\*:\s*(\S+)', curation)
    if st:
        src_type = st.group(1)
    dk = doi_key(doi)
    return {
        'path': path,
        'slug': os.path.basename(path)[:-3],
        'title': title,
        'journal': journal,
        'year': year,
        'year_raw': year_raw if year_raw != year else '',
        'doi': doi,
        'doi_key': dk,
        'pmid': pmid_key(_unq(fmx.get(fm, 'pmid'))),
        'title_key': title_key(title),
        'created': (_unq(fmx.get(fm, 'created')) or '')[:10],
        'source': _unq(fmx.get(fm, 'source')) or ('pubmed' if os.path.basename(path).startswith('daily-') else ''),
        'themes': themes,
        'theme_status': _unq(fmx.get(fm, 'theme_status')),
        'scope_status': _unq(fmx.get(fm, 'scope_status')),
        'pub_types': fmx.parse_list(fmx.get(fm, 'pub_types')),
        'article_kind': _unq(fmx.get(fm, 'article_kind')),
        'species': species,
        'primary_species': (pm.group(1).strip() if pm else (species[0] if species else '')),
        'curated': bool(fsec),
        'findings': findings,
        'curation_source': src_type,
        # 提炼层级：fulltext（PDF/XML 全文）| abstract（仅摘要，2026-12 第五轮）| ''（未提炼）
        'curation_level': (_unq(fmx.get(fm, 'curation_level'))
                           or ('abstract' if src_type.startswith('摘要') else ('fulltext' if fsec else ''))),
        'pmcid': _unq(fmx.get(fm, 'pmcid')).upper(),
        'fulltext': bool(dk and fulltext_keys is not None and dk in fulltext_keys),
    }


LAST_PARSED = {}


def _parse_many(kind, paths, parser):
    """经 SQLite 缓存（kb_index）解析；缓存不可用时逐文件解析。"""
    try:
        import kb_index
        if kb_index.enabled():
            recs, n = kb_index.cached_parse(kind, paths, parser)
            LAST_PARSED[kind] = n
            return recs
    except Exception as exc:          # 缓存是加速手段，坏了不能影响结果
        print('  ⚠ kb_index 缓存不可用，逐文件解析: %s' % exc)
    LAST_PARSED[kind] = len(paths)
    return [r for r in (parser(p) for p in paths) if r is not None]


def scan_papers(include_excluded=False):
    keys = _fulltext_keys()
    out = []
    for r in _parse_many('paper', paper_files(), parse_paper):
        r['fulltext'] = bool(r['doi_key'] and r['doi_key'] in keys)   # 依赖外部 PDF 目录，不缓存
        if not include_excluded and r['scope_status'].startswith('excluded'):
            continue
        out.append(r)
    return out


def scan_evidence():
    files = sorted(glob.glob(os.path.join(EVIDENCE_DIR, '*.md')))
    return _parse_many('evidence', files, parse_evidence)


def parse_evidence(f):
    try:
        text = open(f, encoding='utf-8', errors='ignore').read()
    except OSError:
        return None
    fm, body = fmx.split(text)
    claim = _section(body, 'Claim').replace('\n', ' ').strip()
    src = re.search(r'\[\[([^\]|]+)', fmx.get(fm, 'source'))
    return {
        'path': f,
        'slug': os.path.basename(f)[:-3],
        'themes': fmx.parse_list(fmx.get(fm, 'themes')),
        'species': fmx.parse_list(fmx.get(fm, 'species')),
        'primary_species': _unq(fmx.get(fm, 'primary_species')),
        'genes': fmx.parse_list(fmx.get(fm, 'genes')),
        'compounds': fmx.parse_list(fmx.get(fm, 'compounds')),
        'evidence_type': _unq(fmx.get(fm, 'evidence_type')),
        'claim_role': _unq(fmx.get(fm, 'claim_role')),
        'quality': _unq(fmx.get(fm, 'quality')),
        'created': (_unq(fmx.get(fm, 'created')) or '')[:10],
        'source': src.group(1) if src else '',
        'doi': _unq(fmx.get(fm, 'doi')),
        'claim': claim,
        'claim_status': _unq(fmx.get(fm, 'claim_status')),
        'claim_statement': _unq(fmx.get(fm, 'claim_statement')),
        'extraction': _unq(fmx.get(fm, 'extraction')) or 'regex',
        'evidence_level': _unq(fmx.get(fm, 'evidence_level')) or 'fulltext',
    }


def is_demonstrated(e):
    """证据是否为"本文证明"的论断：LLM 页看 claim_status，旧页看 claim_role。"""
    st = e.get('claim_status') or ''
    if st:
        return st == 'demonstrated'
    return e.get('claim_role', '') in ('', 'finding')


def scan_claims(papers=None):
    """读取 LLM 抽取 sidecar（raw/papers/extractions/*.json），每条论断附论文主题。

    返回 [{'id','slug','claim','status','evidence_type','quote','genes',...,'themes','year','journal'}]
    """
    import json
    papers = papers if papers is not None else scan_papers()
    by_slug = {p['slug']: p for p in papers}
    out = []
    for f in sorted(glob.glob(os.path.join(RAW_DIR, 'papers', 'extractions', '*.json'))):
        try:
            with open(f, encoding='utf-8') as fh:
                j = json.load(fh)
        except (OSError, ValueError):
            continue
        slug = j.get('slug') or os.path.basename(f)[:-5]
        p = by_slug.get(slug)
        if p is None:            # 论文页已隔离/排除：其论断不进入知识层
            continue
        for i, c in enumerate(j.get('claims') or [], 1):
            out.append(dict(c, id='%s#%d' % (slug, i), slug=slug, themes=p['themes'],
                            year=p['year'], journal=p['journal'], created=p['created'],
                            model=j.get('model', ''), level=j.get('level', 'fulltext')))
    return out


def theme_title(theme_id):
    try:
        import themes as th
        return th.THEME_META.get(theme_id, {}).get('title_zh') or theme_id
    except Exception:
        return theme_id


def theme_ids():
    try:
        import themes as th
        return list(th.THEMES)
    except Exception:
        return []


def kb_base():
    return BASE

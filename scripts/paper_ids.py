#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""paper_ids.py — 文献标识符归一化与"库内已有文献"索引（去重的唯一实现）。

优化前的去重问题
----------------
* daily_update / journal_focus_search / 多源导入各自读 doi 字段，**区分大小写**
  比较：PubMed 给 `10.1111/NPH.19000`、Crossref 给 `10.1111/nph.19000`，
  同一篇文献会被建两页（DOI 规范本身不区分大小写）。
* OpenAlex 的 DOI 带 `https://doi.org/` 前缀，有的页面写成 `doi: "..."`，
  有的写成 doi.org 链接——都没有统一剥离。
* 只按 DOI 去重：没有 DOI 的条目（预印本、部分会议论文）无法去重；
  同一 PMID 在 `daily-<pmid>` 与 `ms-<doi>` 两种页名下也查不出来。

本模块提供三种键：doi_key / pmid_key / title_key，以及 KBIndex 一次扫描全库。
"""
import os
import re
import unicodedata

try:
    from text_utils import normalize_doi as _fix_doi
except Exception:  # pragma: no cover
    _fix_doi = None

_DOI_PREFIX = re.compile(r'^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)', re.I)
_DOI_SHAPE = re.compile(r'^10\.\d{4,9}/\S+$')


def doi_key(doi):
    """DOI → 去重键（小写、去 URL 前缀/引号/尾部标点，修正可证明的导入事故）。

    非法或刊级 DOI 返回 ''（不参与去重，避免把不同文献错并）。
    """
    d = (doi or '').strip().strip('"\'`<> ')
    d = _DOI_PREFIX.sub('', d).strip()
    d = d.rstrip('.,;/)')
    if not d:
        return ''
    if _fix_doi is not None:
        fixed, reason = _fix_doi(d)
        if reason in ('journal_level', 'malformed', 'empty'):
            return ''
        d = fixed
    d = d.lower()
    return d if _DOI_SHAPE.match(d) else ''


def pmid_key(pmid):
    p = str(pmid or '').strip()
    return p if p.isdigit() else ''


def title_key(title):
    """标题 → 模糊去重键：去变音/大小写/标点/HTML 标签，长度 < 25 的标题不参与（太短易误并）。"""
    t = re.sub(r'<[^>]+>', ' ', title or '')
    t = unicodedata.normalize('NFKD', t)
    t = ''.join(c for c in t if not unicodedata.combining(c)).lower()
    t = re.sub(r'[^a-z0-9]+', '', t)
    return t if len(t) >= 25 else ''


_FM_RE = {
    'doi': re.compile(r'^doi:[ \t]*["\']?([^\s"\'\n]+)', re.I | re.M),
    'pmid': re.compile(r'^pmid:[ \t]*["\']?(\d+)', re.I | re.M),
    'title': re.compile(r'^title:[ \t]*(.+)$', re.I | re.M),
}


def _unquote(v):
    v = (v or '').strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in '"\'':
        v = v[1:-1]
    return v.replace('\\"', '"').replace("''", "'")


def read_page_ids(path, max_bytes=6000):
    """读概念页 frontmatter 中的 doi/pmid/title（只读头部，容错）。"""
    try:
        with open(path, encoding='utf-8', errors='ignore') as fh:
            head = fh.read(max_bytes)
    except OSError:
        return {}
    fm = head
    if head.startswith('---'):
        end = head.find('\n---', 3)
        if end > 0:
            fm = head[:end]
    out = {}
    for k, rx in _FM_RE.items():
        m = rx.search(fm)
        if m:
            out[k] = _unquote(m.group(1))
    if 'title' not in out:
        m = re.search(r'^#\s+(.+)$', head, re.M)
        if m:
            out['title'] = m.group(1).strip()
    return out


class KBIndex:
    """库内已有文献索引：一次扫描 concepts/ 全部 .md，按三种键查重。"""

    def __init__(self, concepts_root=None):
        self.by_doi = {}
        self.by_pmid = {}
        self.by_title = {}
        if concepts_root:
            self.scan(concepts_root)

    def scan(self, concepts_root):
        for root, _dirs, files in os.walk(concepts_root):
            for name in files:
                if name.endswith('.md'):
                    path = os.path.join(root, name)
                    self.add(read_page_ids(path), path)
        return self

    def add(self, ids, where='(this run)'):
        k = doi_key(ids.get('doi'))
        if k:
            self.by_doi.setdefault(k, where)
        k = pmid_key(ids.get('pmid'))
        if k:
            self.by_pmid.setdefault(k, where)
        k = title_key(ids.get('title'))
        if k:
            self.by_title.setdefault(k, where)

    def find(self, doi='', pmid='', title=''):
        """返回 (命中键类型, 已有页面路径)；未命中返回 ('', '')。"""
        k = doi_key(doi)
        if k and k in self.by_doi:
            return 'doi', self.by_doi[k]
        k = pmid_key(pmid)
        if k and k in self.by_pmid:
            return 'pmid', self.by_pmid[k]
        k = title_key(title)
        if k and k in self.by_title:
            return 'title', self.by_title[k]
        return '', ''

    def __contains__(self, doi):          # 兼容旧代码 `doi in existing_dois`
        k = doi_key(doi)
        return bool(k) and k in self.by_doi

    def __len__(self):
        return len(self.by_doi)

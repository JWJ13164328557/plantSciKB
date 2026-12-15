#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""paper_intake.py — 入库闸门链 + 概念页写入的唯一实现。

优化前有三条导入通道各写一套：
  * daily_update.py            期刊 → 植物 → 主题过滤 → 八主题 → 纯度
  * journal_focus_search.py    期刊 → 主题过滤 → 植物 → 纯度 → 八主题（顺序不同）
                               且 `title: {p['title'][:80]}` 未转义 —— 标题含冒号即写坏 YAML，
                               也不写 themes 字段（与"入库即写主题"契约矛盾）
  * daily_full_pipeline 多源导入 主题过滤 → 八主题 → 纯度，页面模板又是第三种
三套闸门顺序、拒收口径、页面格式都不同，统计与下游解析只能互相迁就。

现在：admit() 一条闸门链 + write_paper_page() 一个模板，三条通道共用。
每次拒收都返回漏斗桶名（与 daily_update 漏斗对账表一致），保证"检索数 = 各桶之和"。
"""
import os
import re
from datetime import datetime

from kb_paths import BASE, RAW_DIR, STATE_DIR, paper_path, find_paper
from text_utils import yaml_str
from paper_ids import doi_key, KBIndex

# 漏斗桶（顺序即闸门顺序）
FUNNEL_BUCKETS = (
    'fetch_failed', 'no_doi', 'dup_existing', 'journal_reject', 'not_plant',
    'theme_filter_reject', 'topic_reject', 'purity_reject',
)
FUNNEL_LABELS = {
    'cap_unprocessed': '超出单轮上限未处理',
    'budget_unprocessed': '预算用尽未处理',
    'fetch_failed': '抓取失败/空记录',
    'no_doi': '无 DOI',
    'dup_existing': '库里已存在（DOI/PMID/标题去重）',
    'journal_reject': '期刊不在放行名单',
    'not_plant': '标题摘要无植物/物种词',
    'theme_filter_reject': '主题过滤（非植物领域）',
    'topic_reject': '不属于八主题',
    'purity_reject': '纯度闸门（研究对象非植物/文本不足）',
}


def _try(modname, attr):
    try:
        mod = __import__(modname)
        return getattr(mod, attr)
    except Exception:
        return None


_assign = _try('themes', 'assign_for_import')


def load_index():
    """库内已有文献索引（concepts/ 下全部页面）。"""
    return KBIndex(os.path.join(BASE, 'concepts'))


class Verdict:
    __slots__ = ('ok', 'bucket', 'reason', 'suspect', 'journal_tier')

    def __init__(self, ok, bucket='', reason='', suspect=False, journal_tier=''):
        self.ok, self.bucket, self.reason = ok, bucket, reason
        self.suspect, self.journal_tier = suspect, journal_tier

    def __repr__(self):
        return 'Verdict(ok=%s, bucket=%s, reason=%s)' % (self.ok, self.bucket, self.reason)


def admit(p, index=None, require_doi=True, check_journal=True):
    """对一篇候选文献跑完整闸门链，返回 Verdict。

    标识符与去重在这里做；内容判定（期刊 / 植物 / 主题 / 纯度）统一委托
    scope_gate.decide()，与评测工具 tools/eval_gates.py 用的是同一份逻辑。
    """
    doi = p.get('doi') or ''
    if require_doi and not doi_key(doi):
        return Verdict(False, 'no_doi', 'DOI 缺失或非法: %r' % doi[:40])
    if index is not None:
        kind, where = index.find(doi=doi, pmid=p.get('pmid'), title=p.get('title') or '')
        if kind:
            return Verdict(False, 'dup_existing', '%s 重复: %s' % (kind, os.path.basename(str(where))))
    import scope_gate
    d = scope_gate.decide(p, check_journal=check_journal)
    return Verdict(d.ok, d.bucket, d.reason, suspect=d.suspect, journal_tier=d.journal_tier)


def assign_themes(p):
    if _assign is None:
        return set(), 'out-of-scope', None
    try:
        return _assign(p.get('title', ''), p.get('abstract', ''),
                       (p.get('keywords') or []) + (p.get('author_keywords') or []))
    except Exception:
        return set(), 'out-of-scope', None


def slug_for(p):
    if str(p.get('pmid') or '').isdigit():
        return 'daily-%s' % p['pmid']
    return 'ms-' + re.sub(r'[^a-zA-Z0-9]+', '-', doi_key(p.get('doi')) or p.get('doi', ''))[:60].strip('-')


def _fm_list(items):
    return '[%s]' % ', '.join(yaml_str(x) for x in items if x)


def render_page(p, source, today, themes_info, journal_tier=''):
    tset, tstat, tbasis = themes_info
    themes_fm = '[%s]' % ', '.join(sorted(tset)) if tset else '[]'
    pmid = str(p.get('pmid') or '')
    doi = (p.get('doi') or '').strip()
    authors = p.get('authors') or []
    if authors and isinstance(authors[0], dict):
        authors = [a.get('name', '') for a in authors]
    authors = [a for a in authors if a]
    kws = (p.get('keywords') or []) + (p.get('author_keywords') or [])
    fm = ['---',
          'title: %s' % yaml_str(p.get('title', '')),
          'created: %s' % today,
          'type: concept',
          'tags: [papers]',
          'themes: %s' % themes_fm,
          'theme_status: %s' % tstat,
          'theme_basis: %s' % (tbasis or 'none')]
    if pmid:
        fm.append('pmid: %s' % pmid)
    if p.get('pmcid'):
        fm.append('pmcid: %s' % p['pmcid'])
    fm.append('doi: %s' % doi)
    fm.append('journal: %s' % yaml_str(p.get('journal', '')))
    fm.append('year: %s' % yaml_str(str(p.get('year', '') or '')))
    if p.get('pub_types'):
        fm.append('pub_types: %s' % _fm_list(p['pub_types']))
    if journal_tier:
        fm.append('journal_tier: %s' % journal_tier)
    fm.append('source: %s' % source)
    fm.append('confidence: %s' % ('high' if source.startswith('pubmed') else 'moderate'))
    fm.append('---')
    title = p.get('title', '')
    body = ['', '# %s' % title, '', '## 论文信息',
            '- **期刊**: %s (%s)' % (p.get('journal', ''), p.get('year', ''))]
    if pmid:
        body.append('- **PMID**: [%s](https://pubmed.ncbi.nlm.nih.gov/%s/)' % (pmid, pmid))
    if doi:
        body.append('- **DOI**: [%s](https://doi.org/%s)' % (doi, doi))
    if p.get('first_author'):
        body.append('- **第一作者**: %s' % p['first_author'])
    body.append('- **作者**: %s' % (', '.join(authors[:8]) or '—'))
    body.append('- **来源**: %s' % source)
    body += ['', '## 摘要', (p.get('abstract') or '（摘要需从原文获取）').strip(), '',
             '## 关键词', ', '.join(kws[:15]) if kws else '—', '',
             '## 深度提炼', '',
             '**物种**: —',
             '**来源**: %s' % ' | '.join(x for x in (
                 ('PMID:%s' % pmid) if pmid else '', ('DOI:%s' % doi) if doi else '') if x),
             '']
    return '\n'.join(fm + body)


def written_ledger_path(today):
    return os.path.join(BASE, '_review', 'daily_runs', '%s_written.tsv' % today)


def record_written(slug, source, today):
    """所有导入通道共用的"写入底账"（2026-12-14 第六轮）。

    以前日报写入数来自各通道自报的计数（PubMed 写进 daily_runs/*.md，多源/期刊通道只在日志里），
    自检再与磁盘对账，口径不一（daily 与 multisource 计数重叠，出现无法解释的 +2）。
    现在唯一的写页函数在落盘后逐条登记 slug，自检按 slug 去重对账。
    """
    try:
        path = written_ledger_path(today)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'a', encoding='utf-8', newline='\n') as fh:
            fh.write('%s\t%s\t%s\n' % (slug, source, datetime.now().strftime('%H:%M:%S')))
    except OSError:
        pass


def write_paper_page(p, source, today=None, journal_tier='', write_raw=False):
    """写概念页；已存在（同 slug）时不覆盖。返回 (path, themes_info) 或 (None, None)。"""
    today = today or datetime.now().strftime('%Y-%m-%d')
    slug = slug_for(p)
    if find_paper(slug):
        return None, None
    info = assign_themes(p)
    path = paper_path(slug)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8', newline='\n') as fh:
        fh.write(render_page(p, source, today, info, journal_tier))
    os.replace(tmp, path)
    record_written(slug, source, today)
    if write_raw:
        raw_dir = os.path.join(RAW_DIR, 'articles')
        os.makedirs(raw_dir, exist_ok=True)   # 旧代码不建目录，首次运行即崩
        with open(os.path.join(raw_dir, slug + '.md'), 'w', encoding='utf-8') as fh:
            fh.write('---\ningested: %s\npmid: %s\ndoi: %s\ntitle: %s\n---\n\n# %s\n\n%s'
                     % (today, p.get('pmid', ''), p.get('doi', ''), yaml_str(p.get('title', '')),
                        p.get('title', ''), p.get('abstract', '')))
    return path, info


def audit_out_of_scope(rows, today=None):
    """out-of-scope 入库写审计表（覆盖率分子分母都要对得上）。"""
    if not rows:
        return
    today = today or datetime.now().strftime('%Y-%m-%d')
    path = os.path.join(BASE, '_review', 'out_of_scope_intake.tsv')
    os.makedirs(os.path.dirname(path), exist_ok=True)
    new = not os.path.exists(path)
    with open(path, 'a', encoding='utf-8', newline='\n') as fh:
        if new:
            fh.write('date\tdoi\tpmid\ttitle\n')
        for r in rows:
            fh.write('%s\t%s\t%s\t%s\n' % (today, r.get('doi', ''), r.get('pmid', ''),
                                           (r.get('title', '') or '').replace('\t', ' ')))


CONTENT_BUCKETS = ('journal_reject', 'not_plant', 'theme_filter_reject', 'topic_reject', 'purity_reject')


def log_reject(p, v, source=''):
    """内容层拒收写入 .pipeline_state/rejects-YYYY-MM.jsonl（标注抽样与误杀排查用）。"""
    if v.ok or v.bucket not in CONTENT_BUCKETS:
        return
    import json
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        f = os.path.join(STATE_DIR, 'rejects-%s.jsonl' % datetime.now().strftime('%Y-%m'))
        rec = {'date': datetime.now().strftime('%Y-%m-%d'), 'source': source, 'bucket': v.bucket,
               'reason': v.reason, 'doi': p.get('doi') or '', 'pmid': p.get('pmid') or '',
               'title': p.get('title') or '', 'journal': p.get('journal') or '',
               'abstract': (p.get('abstract') or '')[:3000]}
        with open(f, 'a', encoding='utf-8') as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + '\n')
    except OSError:
        pass


def import_papers(papers, source, index=None, today=None, log=print, write_raw=False):
    """通用导入：逐篇 admit → 写页。返回统计 dict（含漏斗桶）。"""
    index = index if index is not None else load_index()
    stats = {b: 0 for b in FUNNEL_BUCKETS}
    stats.update(imported=0, skipped_existing=0, suspect=0, out_of_scope=0)
    oos, imported = [], []
    for p in papers:
        v = admit(p, index)
        if not v.ok:
            stats[v.bucket] += 1
            log_reject(p, v, source)
            if v.bucket not in ('dup_existing', 'no_doi'):
                log('  ⛔ %s (%s): %s' % (v.bucket, v.reason[:30], (p.get('title') or '')[:50]))
            continue
        if v.suspect:
            stats['suspect'] += 1
            log('  ⚠ 纯度待审 (%s): %s' % (v.reason[:30], (p.get('title') or '')[:50]))
        path, info = write_paper_page(p, source, today, v.journal_tier, write_raw=write_raw)
        if not path:
            stats['skipped_existing'] += 1
            continue
        index.add({'doi': p.get('doi'), 'pmid': p.get('pmid'), 'title': p.get('title')}, path)
        if info[1] != 'mapped':
            oos.append(p)
        imported.append((p, path))
        stats['imported'] += 1
    audit_out_of_scope(oos, today)
    stats['out_of_scope'] = len(oos)
    stats['papers'] = imported
    return stats

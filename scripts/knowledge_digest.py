#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""knowledge_digest.py — 按研究领域梳理知识点（确定性汇总，不调用大模型）。

synthesis/ 下的综合页回答"某主题的共识/争议是什么"，但要先读完长文；
本报表是它的"索引卡片"：每个主题一节，列出

  * 规模：论文数、证据数、近 90 天新增
  * 研究对象：高频物种
  * 关键分子：高频基因 / 化合物（按**支持论文数**排序，不按出现次数，避免一篇论文刷榜）
  * 证据强度结构：遗传扰动 / 蛋白互作 / DNA 结合 … 各占多少
  * 代表性结论：优先强证据类型、再按时间新近，每条附 [[来源论文]] 便于回溯
  * 近期新增文献：最新入库的论文（期刊、年份）

产物：reports/knowledge_digest.md（以及 reports/digest/<theme>.md 分主题页）

用法:
    python3 scripts/knowledge_digest.py [--theme stress-immunity] [--findings 8] [--recent-days 90]

注意：代表性结论只取"本文证明"的论断（LLM 抽取页看 claim_status，旧页看 claim_role）；
作者推测单列为"待验证"。共识/冲突/开放问题见 knowledge_synthesis.py 的 reports/synthesis/。
"""
import argparse
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import kb_scan
from kb_paths import BASE

# 证据强度排序（越靠前越接近因果）
ETYPE_ORDER = ['genetic perturbation', 'protein interaction', 'DNA binding/regulation',
               'expression/regulation', 'phenotypic/association', 'omics/co-occurrence',
               'descriptive/observational']
ETYPE_ZH = {
    'genetic perturbation': '遗传扰动', 'protein interaction': '蛋白互作',
    'DNA binding/regulation': 'DNA 结合/调控', 'expression/regulation': '表达/调控',
    'phenotypic/association': '表型/关联', 'omics/co-occurrence': '组学/共现',
    'descriptive/observational': '描述/观察',
}
_JUNK = {'', '—', '-', 'plant', 'Plant', 'none', '（无）'}


def _rank(etype):
    return ETYPE_ORDER.index(etype) if etype in ETYPE_ORDER else len(ETYPE_ORDER)


def _support_counter(evs, field):
    """实体 → 支持它的不同论文数。"""
    support = defaultdict(set)
    for e in evs:
        for x in e[field]:
            if x not in _JUNK:
                support[x].add(e['source'] or e['slug'])
    return Counter({k: len(v) for k, v in support.items()})


def digest_theme(theme, papers, evidence, n_findings=8, recent_days=90, claims=None):
    ps = [p for p in papers if theme in p['themes']]
    evs = [e for e in evidence if theme in e['themes']]
    cutoff = (datetime.now() - timedelta(days=recent_days)).strftime('%Y-%m-%d')
    paper_by_slug = {p['slug']: p for p in ps}

    species = Counter()
    for e in evs:
        if e['primary_species'] not in _JUNK:
            species[e['primary_species']] += 1
    if not species:
        for p in ps:
            if p['primary_species'] not in _JUNK:
                species[p['primary_species']] += 1
    genes = _support_counter(evs, 'genes')
    compounds = _support_counter(evs, 'compounds')
    etypes = Counter(e['evidence_type'] or '未标注' for e in evs)

    findings = [e for e in evs if e['claim'] and kb_scan.is_demonstrated(e)]
    n_demo = len(findings)
    n_llm = sum(1 for e in evs if e.get('extraction') == 'llm')
    spec = [c for c in (claims or []) if theme in c['themes'] and c['status'] == 'speculated']
    spec.sort(key=lambda c: c.get('created', ''), reverse=True)
    n_abs = sum(1 for e in evs if e.get('evidence_level') == 'abstract')
    def _key(e):   # 全文级优先于摘要级，其次证据强度、新近
        c = e['created'].replace('-', '')
        return (e.get('evidence_level') == 'abstract', _rank(e['evidence_type']),
                -int(c) if c.isdigit() else 0)
    findings.sort(key=_key)
    picked, seen_src = [], set()
    for e in findings:                      # 每篇论文最多 1 条，避免单篇刷屏
        if e['source'] in seen_src:
            continue
        seen_src.add(e['source'])
        picked.append(e)
        if len(picked) >= n_findings:
            break
    if not picked:                          # 无证据层时退回论文页的"核心发现"
        for p in sorted(ps, key=lambda p: p['created'], reverse=True):
            if p['findings']:
                picked.append({'claim': p['findings'][0], 'source': p['slug'],
                               'evidence_type': '', 'created': p['created']})
            if len(picked) >= n_findings:
                break
    recent = sorted([p for p in ps if p['created'] >= cutoff],
                    key=lambda p: p['created'], reverse=True)
    return {
        'theme': theme, 'title': kb_scan.theme_title(theme),
        'papers': len(ps), 'evidence': len(evs), 'recent': recent,
        'species': species.most_common(8), 'genes': genes.most_common(15),
        'compounds': compounds.most_common(10), 'etypes': etypes,
        'findings': picked, 'paper_by_slug': paper_by_slug,
        'n_demo': n_demo, 'n_llm': n_llm, 'n_abs': n_abs, 'speculated': spec,
        'recent_days': recent_days,
    }


def render_theme(d, n_recent=10):
    L = ['## %s（`%s`）' % (d['title'], d['theme']), '',
         '论文 **%d** 篇 · 证据 **%d** 条 · 近 %d 天新增 **%d** 篇 · 综合页 [[%s]]'
         % (d['papers'], d['evidence'], d['recent_days'], len(d['recent']), d['theme']), '']
    if not d['papers']:
        L += ['（本主题暂无论文）', '']
        return L
    if d['species']:
        L.append('**主要研究物种**：' + '，'.join('%s（%d）' % kv for kv in d['species']))
        L.append('')
    if d['genes']:
        L.append('**高频基因**（支持论文数）：' + '，'.join('%s（%d）' % kv for kv in d['genes']))
        L.append('')
    if d['compounds']:
        L.append('**高频化合物**（支持论文数）：' + '，'.join('%s（%d）' % kv for kv in d['compounds']))
        L.append('')
    if d['evidence']:
        total = sum(d['etypes'].values())
        parts = []
        for et in ETYPE_ORDER + sorted(set(d['etypes']) - set(ETYPE_ORDER)):
            if d['etypes'].get(et):
                parts.append('%s %d（%.0f%%）' % (ETYPE_ZH.get(et, et), d['etypes'][et],
                                                 100.0 * d['etypes'][et] / total))
        L.append('**证据强度结构**：' + '；'.join(parts))
        strong = sum(d['etypes'].get(k, 0) for k in ETYPE_ORDER[:3])
        L.append('')
        L.append('> 因果级证据（遗传扰动 / 蛋白互作 / DNA 结合）占 %.0f%%；'
                 '本文证明的论断 %d 条，其余为方法/背景/推测；LLM 抽取 %d 条，其余为正则。'
                 % (100.0 * strong / total if total else 0, d['n_demo'], d['n_llm'])
                 + ('其中 %d 条来自仅有摘要的论文（摘要级）。' % d['n_abs'] if d.get('n_abs') else ''))
        L.append('')
    if d['findings']:
        L += ['### 代表性结论（仅"本文证明"）', '']
        for i, e in enumerate(d['findings'], 1):
            claim = e['claim'] if len(e['claim']) <= 320 else e['claim'][:317] + '…'
            tag = ('【%s】' % ETYPE_ZH.get(e['evidence_type'], e['evidence_type'])) if e['evidence_type'] else ''
            if e.get('evidence_level') == 'abstract':
                tag += '【摘要级】'
            p = d['paper_by_slug'].get(e['source'])
            meta = ' — %s %s' % (p['journal'], p['year']) if p and p['journal'] else ''
            L.append('%d. %s%s（[[%s]]%s）' % (i, tag, claim, e['source'], meta))
        L.append('')
    if d['speculated']:
        L += ['### 作者推测 / 待验证（不作为结论）', '']
        for c in d['speculated'][:5]:
            L.append('- %s（[[%s]]）' % (c['claim'], c['slug']))
        L.append('')
    L += ['共识 / 冲突 / 开放问题见 [知识综述](synthesis/%s.md)。' % d['theme'], '']
    if d['recent']:
        L += ['### 近期新增文献', '']
        for p in d['recent'][:n_recent]:
            safe = re.sub(r'[\[\]|]', ' ', p['title'])[:110]
            L.append('- %s · [[%s|%s]] — %s %s' % (p['created'], p['slug'], safe,
                                                  p['journal'] or '期刊未知', p['year']))
        if len(d['recent']) > n_recent:
            L.append('- …另 %d 篇' % (len(d['recent']) - n_recent))
        L.append('')
    return L


def main(argv=None):
    ap = argparse.ArgumentParser(description='按研究领域梳理知识点')
    ap.add_argument('--theme', help='只输出某个主题（主题 ID）')
    ap.add_argument('--findings', type=int, default=8, help='每主题代表性结论条数')
    ap.add_argument('--recent-days', type=int, default=90)
    ap.add_argument('--out', default=os.path.join(BASE, 'reports'))
    args = ap.parse_args(argv)

    papers = kb_scan.scan_papers()
    evidence = kb_scan.scan_evidence()
    claims = kb_scan.scan_claims(papers)
    themes = [args.theme] if args.theme else kb_scan.theme_ids()
    digests = [digest_theme(t, papers, evidence, args.findings, args.recent_days, claims) for t in themes]

    head = ['# 知识点梳理（按研究领域）', '',
            '> 自动生成于 %s；论文 %d 篇、证据 %d 条。"代表性结论"只取本文证明的论断，优先强证据类型且每篇论文至多 1 条；'
            '基因/化合物/物种在 LLM 抽取的页面来自模型，其余为正则自动标注，引用前请回原文核对。'
            % (datetime.now().strftime('%Y-%m-%d %H:%M'), len(papers), len(evidence)), '',
            '| 主题 | 论文 | 证据 | 近 %d 天新增 | Top 基因 |' % args.recent_days,
            '|---|---:|---:|---:|---|']
    for d in digests:
        head.append('| [%s](#%s) | %d | %d | %d | %s |' % (
            d['title'], d['theme'], d['papers'], d['evidence'], len(d['recent']),
            '、'.join(g for g, _ in d['genes'][:5]) or '—'))
    head.append('')
    body = []
    digest_dir = os.path.join(args.out, 'digest')
    os.makedirs(digest_dir, exist_ok=True)
    for d in digests:
        sec = render_theme(d)
        body += sec
        with open(os.path.join(digest_dir, d['theme'] + '.md'), 'w', encoding='utf-8', newline='\n') as fh:
            fh.write('# 知识点梳理：%s\n\n' % d['title'] + '\n'.join(sec[1:]).lstrip('\n') + '\n')
    out = os.path.join(args.out, 'knowledge_digest.md' if not args.theme else 'knowledge_digest_%s.md' % args.theme)
    os.makedirs(args.out, exist_ok=True)
    with open(out, 'w', encoding='utf-8', newline='\n') as fh:
        fh.write('\n'.join(head + body) + '\n')
    print('🧭 知识点梳理：%d 个主题 → %s' % (len(digests), out))
    return 0


if __name__ == '__main__':
    sys.exit(main())

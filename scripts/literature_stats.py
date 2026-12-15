#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""literature_stats.py — 知识库文献统计报表（按领域 / 期刊 / 年份 / 来源 / 物种）。

优化前没有任何一处能回答"库里有多少篇、来自哪些期刊、各领域多少篇、
每月新增多少、全文/提炼覆盖率多少、有没有重复"——这些数字只散落在
每天的日报里，且只统计"当天"。本脚本只读扫描全库，生成：

  reports/literature_stats.md        人读报表（Obsidian 可直接打开）
  reports/stats/papers.csv           每篇一行的明细（可用 Excel/pandas 二次分析）
  reports/stats/journals.csv         期刊 × 篇数 × 核心刊标记 × 主题分布
  reports/stats/themes.csv           主题 × 篇数 × 全文率 × 提炼率
  reports/stats/years.csv            出版年份分布
  reports/stats/monthly_intake.csv   每月入库数（按 created）
  reports/stats/duplicates.csv       疑似重复（DOI/PMID/标题 归一化键相同）
  reports/stats/summary.json         机器可读汇总

用法:
    python3 scripts/literature_stats.py [--since 2026-01-01] [--top 40] [--out reports]
"""
import argparse
import csv
import json
import os
import sys
from collections import Counter, defaultdict
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import kb_scan
from kb_paths import BASE

try:
    import lit_config
    _is_core = lit_config.is_core_journal
except Exception:  # pragma: no cover
    def _is_core(_name):
        return False


def _pct(a, b):
    return '%.1f%%' % (100.0 * a / b) if b else '—'


def _norm_journal_display(j):
    return (j or '').strip() or '（未知期刊）'


def find_duplicates(papers):
    groups = []
    for key in ('doi_key', 'pmid', 'title_key'):
        by = defaultdict(list)
        for p in papers:
            if p[key]:
                by[p[key]].append(p)
        for k, ps in by.items():
            if len(ps) > 1:
                groups.append((key, k, ps))
    # 同一组页面被多个键同时命中时只报一次
    seen, out = set(), []
    for key, k, ps in groups:
        sig = tuple(sorted(p['slug'] for p in ps))
        if sig in seen:
            continue
        seen.add(sig)
        out.append((key, k, ps))
    return out


def compute(papers, evidence, top=40):
    n = len(papers)
    theme_ids = kb_scan.theme_ids()
    by_theme = defaultdict(list)
    for p in papers:
        for t in p['themes']:
            by_theme[t].append(p)
    no_theme = [p for p in papers if not p['themes']]

    journals = Counter(_norm_journal_display(p['journal']) for p in papers)
    j_theme = defaultdict(Counter)
    j_latest = {}
    for p in papers:
        j = _norm_journal_display(p['journal'])
        for t in p['themes']:
            j_theme[j][t] += 1
        if p['year']:
            j_latest[j] = max(j_latest.get(j, ''), p['year'])
    years = Counter(p['year'] or '未知' for p in papers)
    monthly = Counter(p['created'][:7] for p in papers if p['created'])
    sources = Counter(p['source'] or '未标注' for p in papers)
    species = Counter()
    for p in papers:
        for s in p['species'][:3]:
            species[s] += 1
    ev_theme = Counter()
    for e in evidence:
        for t in e['themes']:
            ev_theme[t] += 1
    dups = find_duplicates(papers)
    core_n = sum(1 for p in papers if p['journal'] and _is_core(p['journal']))

    theme_rows = []
    for t in theme_ids + sorted(set(by_theme) - set(theme_ids)):
        ps = by_theme.get(t, [])
        theme_rows.append({
            'theme': t, 'title': kb_scan.theme_title(t), 'papers': len(ps),
            'share': _pct(len(ps), n),
            'fulltext': sum(1 for p in ps if p['fulltext']),
            'curated': sum(1 for p in ps if p['curated']),
            'evidence': ev_theme.get(t, 0),
            'core_journal_papers': sum(1 for p in ps if p['journal'] and _is_core(p['journal'])),
            'latest_year': max((p['year'] for p in ps if p['year']), default=''),
        })

    journal_rows = []
    for j, c in journals.most_common():
        tops = ', '.join('%s:%d' % (kb_scan.theme_title(t), k) for t, k in j_theme[j].most_common(3))
        journal_rows.append({'journal': j, 'papers': c, 'share': _pct(c, n),
                             'core': 'Y' if _is_core(j) else '',
                             'latest_year': j_latest.get(j, ''), 'top_themes': tops})

    return {
        'generated': datetime.now().isoformat(timespec='seconds'),
        'base': BASE,
        'totals': {
            'papers': n,
            'evidence': len(evidence),
            'journals': len([j for j in journals if j != '（未知期刊）']),
            'with_theme': n - len(no_theme),
            'no_theme': len(no_theme),
            'fulltext': sum(1 for p in papers if p['fulltext']),
            'curated': sum(1 for p in papers if p['curated']),
            'curated_abstract': sum(1 for p in papers if p.get('curation_level') == 'abstract'),
            'core_journal_papers': core_n,
            'unknown_journal': journals.get('（未知期刊）', 0),
            'duplicate_groups': len(dups),
            'bad_year': sum(1 for p in papers if p.get('year_raw')),
            'no_year': sum(1 for p in papers if not p['year'] and not p.get('year_raw')),
        },
        'themes': theme_rows,
        'journals': journal_rows,
        'journal_top': journal_rows[:top],
        'years': sorted(years.items(), key=lambda kv: kv[0], reverse=True),
        'monthly': sorted(monthly.items()),
        'sources': sources.most_common(),
        'species': species.most_common(25),
        'duplicates': dups,
        'journal_theme': j_theme,
    }


def render_md(S, since=None, top=40):
    T = S['totals']
    n = T['papers']
    L = ['# 文献统计报表', '',
         '> 自动生成于 %s，只读统计 `%s`。%s' % (
             S['generated'].replace('T', ' '), S['base'],
             ('统计范围：created ≥ %s。' % since) if since else '统计范围：全库（已排除 scope_status=excluded 的页面）。'),
         '', '## 总览', '',
         '| 指标 | 数值 | 占比 |', '|---|---:|---:|',
         '| 论文页 | %d | — |' % n,
         '| 证据对象 | %d | — |' % T['evidence'],
         '| 涉及期刊 | %d | — |' % T['journals'],
         '| 已归属八主题 | %d | %s |' % (T['with_theme'], _pct(T['with_theme'], n)),
         '| 核心期刊论文 | %d | %s |' % (T['core_journal_papers'], _pct(T['core_journal_papers'], n)),
         '| 有全文（PDF/XML） | %d | %s |' % (T['fulltext'], _pct(T['fulltext'], n)),
         '| 已提炼（有核心发现） | %d | %s |' % (T['curated'], _pct(T['curated'], n)),
         '| 　其中仅摘要级（无全文） | %d | %s |' % (T.get('curated_abstract', 0), _pct(T.get('curated_abstract', 0), n)),
         '| 期刊未知 | %d | %s |' % (T['unknown_journal'], _pct(T['unknown_journal'], n)),
         '| 年份缺失 / 异常（已排除出年份统计） | %d / %d | %s |' % (
             T['no_year'], T['bad_year'], _pct(T['no_year'] + T['bad_year'], n)),
         '| 疑似重复组 | %d | — |' % T['duplicate_groups'],
         '', '> 全文缺口与补救路径：`reports/fulltext_gaps.md`（每篇缺失原因、优先手动获取清单）。',
         '', '> 期刊/年份缺口：`python tools/backfill_metadata.py`（按 PMID/DOI 回填，默认预演）；'
         '未归属主题的文献画像与候选关键词：`reports/theme_gaps.md`。',
         '', '## 按研究领域（八主题）', '',
         '> 一篇论文最多归属 3 个主题，故各主题篇数之和可大于总数。', '',
         '| 主题 | 论文 | 占比 | 核心刊 | 全文 | 已提炼 | 证据 | 最新年份 |',
         '|---|---:|---:|---:|---:|---:|---:|---:|']
    for r in S['themes']:
        L.append('| %s | %d | %s | %d | %d (%s) | %d (%s) | %d | %s |' % (
            r['title'], r['papers'], r['share'], r['core_journal_papers'],
            r['fulltext'], _pct(r['fulltext'], r['papers']),
            r['curated'], _pct(r['curated'], r['papers']), r['evidence'], r['latest_year'] or '—'))
    L.append('| （未归属主题） | %d | %s | | | | | |' % (T['no_theme'], _pct(T['no_theme'], n)))

    L += ['', '## 按期刊（Top %d）' % top, '',
          '> ★ = config/search.yaml 中的核心期刊。完整列表见 `stats/journals.csv`。', '',
          '| # | 期刊 | 论文 | 占比 | 最新年份 | 主要主题 |', '|---:|---|---:|---:|---:|---|']
    for i, r in enumerate(S['journal_top'], 1):
        L.append('| %d | %s%s | %d | %s | %s | %s |' % (
            i, '★ ' if r['core'] else '', r['journal'], r['papers'], r['share'],
            r['latest_year'] or '—', r['top_themes'] or '—'))

    L += ['', '## 按出版年份', '', '| 年份 | 论文 |', '|---|---:|']
    for y, c in S['years'][:15]:
        L.append('| %s | %d |' % (y, c))

    L += ['', '## 每月入库（按 created）', '', '| 月份 | 新增 | |', '|---|---:|---|']
    mx = max([c for _m, c in S['monthly']] or [1])
    for m, c in S['monthly'][-18:]:
        L.append('| %s | %d | %s |' % (m, c, '█' * max(1, round(20 * c / mx))))

    L += ['', '## 按检索来源', '', '| 来源 | 论文 |', '|---|---:|']
    for s, c in S['sources']:
        L.append('| %s | %d |' % (s, c))

    if S['species']:
        L += ['', '## 研究物种 Top 25（来自深度提炼）', '', '| 物种 | 论文 |', '|---|---:|']
        for s, c in S['species']:
            L.append('| %s | %d |' % (s, c))

    L += ['', '## 疑似重复', '']
    if S['duplicates']:
        L.append('> 同一 DOI（不区分大小写）/ PMID / 归一化标题出现在多个页面。'
                 '可用 `tools/merge_exact_duplicates.py` 合并（默认 dry-run）。')
        L.append('')
        for key, k, ps in S['duplicates'][:50]:
            L.append('- `%s=%s`：%s' % (key, k[:60], ', '.join('[[%s]]' % p['slug'] for p in ps)))
        if len(S['duplicates']) > 50:
            L.append('- …其余 %d 组见 `stats/duplicates.csv`' % (len(S['duplicates']) - 50))
    else:
        L.append('未发现重复。')
    L += ['', '## 口径说明', '',
          '- 期刊/年份：优先 frontmatter 的 `journal`/`year`，否则解析正文「**期刊**: X (年份)」行。',
          '- 全文：`raw/papers/all_pdfs/*.pdf` 或 `raw/papers/fulltext/*.txt` 中有该 DOI 的文件。',
          '- 已提炼：「深度提炼」节含「### 核心发现」。',
          '- 主题：frontmatter `themes`（入库时由 themes.assign_for_import 判定）。', '']
    return '\n'.join(L)


def write_csvs(S, papers, out_dir):
    os.makedirs(out_dir, exist_ok=True)

    def w(name, header, rows):
        with open(os.path.join(out_dir, name), 'w', encoding='utf-8-sig', newline='') as fh:
            cw = csv.writer(fh)
            cw.writerow(header)
            cw.writerows(rows)

    w('papers.csv', ['slug', 'title', 'journal', 'core_journal', 'year', 'created', 'source',
                     'themes', 'doi', 'pmid', 'primary_species', 'fulltext', 'curated', 'n_findings'],
      [[p['slug'], p['title'], p['journal'], 'Y' if _is_core(p['journal']) else '', p['year'],
        p['created'], p['source'], ';'.join(p['themes']), p['doi'], p['pmid'],
        p['primary_species'], int(p['fulltext']), int(p['curated']), len(p['findings'])]
       for p in papers])
    w('journals.csv', ['journal', 'papers', 'share', 'core', 'latest_year', 'top_themes'],
      [[r['journal'], r['papers'], r['share'], r['core'], r['latest_year'], r['top_themes']]
       for r in S['journals']])
    w('themes.csv', ['theme', 'title', 'papers', 'share', 'core_journal_papers', 'fulltext',
                     'curated', 'evidence', 'latest_year'],
      [[r['theme'], r['title'], r['papers'], r['share'], r['core_journal_papers'], r['fulltext'],
        r['curated'], r['evidence'], r['latest_year']] for r in S['themes']])
    w('years.csv', ['year', 'papers'], S['years'])
    w('monthly_intake.csv', ['month', 'papers'], S['monthly'])
    w('duplicates.csv', ['key_type', 'key', 'pages'],
      [[k, v, ';'.join(p['slug'] for p in ps)] for k, v, ps in S['duplicates']])
    themes = kb_scan.theme_ids()
    w('journal_theme_matrix.csv', ['journal'] + themes,
      [[j] + [S['journal_theme'][j].get(t, 0) for t in themes]
       for j in [r['journal'] for r in S['journals']]])


def main(argv=None):
    ap = argparse.ArgumentParser(description='知识库文献统计报表')
    ap.add_argument('--since', help='只统计 created ≥ 该日期（YYYY-MM-DD）的论文')
    ap.add_argument('--top', type=int, default=40, help='报表中显示的期刊数')
    ap.add_argument('--out', default=os.path.join(BASE, 'reports'), help='输出目录')
    args = ap.parse_args(argv)

    papers = kb_scan.scan_papers()
    evidence = kb_scan.scan_evidence()
    if args.since:
        papers = [p for p in papers if p['created'] >= args.since]
        evidence = [e for e in evidence if e['created'] >= args.since]
    S = compute(papers, evidence, top=args.top)
    os.makedirs(args.out, exist_ok=True)
    md_path = os.path.join(args.out, 'literature_stats.md')
    with open(md_path, 'w', encoding='utf-8', newline='\n') as fh:
        fh.write(render_md(S, args.since, args.top))
    stats_dir = os.path.join(args.out, 'stats')
    write_csvs(S, papers, stats_dir)
    summary = {k: S[k] for k in ('generated', 'base', 'totals', 'themes', 'journal_top', 'years',
                                 'monthly', 'sources', 'species')}
    with open(os.path.join(stats_dir, 'summary.json'), 'w', encoding='utf-8') as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=2)
    # 按日留档，供 tools/compare_runs.py 做跨日期对比（同日重跑覆盖）
    hist = os.path.join(stats_dir, 'history')
    os.makedirs(hist, exist_ok=True)
    with open(os.path.join(hist, 'summary-%s.json' % datetime.now().strftime('%Y-%m-%d')),
              'w', encoding='utf-8') as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=1)
    T = S['totals']
    print('📊 论文 %d 篇 | 期刊 %d 种 | 证据 %d 条 | 全文 %d | 已提炼 %d | 重复组 %d'
          % (T['papers'], T['journals'], T['evidence'], T['fulltext'], T['curated'], T['duplicate_groups']))
    print('📄 %s' % md_path)
    print('📁 %s' % stats_dir)
    return 0


if __name__ == '__main__':
    sys.exit(main())

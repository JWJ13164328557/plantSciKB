#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""theme_gaps.py — 未归属八主题的文献画像，并给出可加入 themes.py 的候选关键词。

背景：真实库 7785 篇里 2290 篇（29%）没有主题。它们是"本来就不该在八主题里"
（农艺管理、生态、非研究页），还是"主题词表太窄"？这份报告把这个问题量化：

  1. 为什么没归属：theme_status（out-of-scope / unclassified / 空）、文献类型、是否缺摘要；
  2. 从哪来：期刊分布，以及相对已归属文献的富集倍数；
  3. 讲什么：标题+摘要里的词与二元词组，按"未归属中出现篇数"与"相对已归属的富集度"排序；
  4. 怎么补：对每个高频词，看它在**已归属**文献里落在哪个主题——
       集中于某一主题（≥60%）   → 建议加入该主题的关键词（THEME_KEYWORDS_HI/LO）；
       在已归属文献里几乎不出现 → 八主题外的研究方向，候选新主题或明确划为"主题外"。
     每条建议附 3 个示例标题，供人工判断。

只读知识库，产物：reports/theme_gaps.md、reports/stats/theme_gap_terms.csv。
改词表前后各跑一次 literature_stats + 本脚本，对比"未归属占比"。

用法：python3 scripts/theme_gaps.py [--top 60] [--min-docs 15]
"""
import argparse
import csv
import math
import os
import re
import sys
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import kb_scan
from kb_paths import BASE

STOP = set('''a about above after again against all also although among an and any are as at be because been
before being between both but by can could did do does done during each either et few for from further had has
have having here how however i if in into is it its itself may might more most much must no nor not of off on
once only or other our out over own per same several should since so some such than that the their them then
there these they this those through thus to too under until up upon very via was we were what when where
whether which while who whom why will with within without would yet using used use based study studies result
results show shows showed shown found find here present presented report reported reveal revealed suggest
suggests suggested indicate indicates indicated demonstrate demonstrated provide provides provided role roles
analysis analyses approach new novel two three one four significant significantly increased decreased higher
lower high low however addition well respectively total different important potential effect effects
including identified identify investigated investigate observed associated compared related level levels
plant plants species data paper review article research conclusion conclusions background methods aim aims
objective objectives under specific various key major main mechanism mechanisms process processes function
functions functional response responses regulation regulate regulates regulated regulatory gene genes protein
proteins expression expressed cell cells'''.split())
_TOK = re.compile(r"[a-z][a-z0-9\-]{2,}")


def _abstract(path):
    try:
        text = open(path, encoding='utf-8', errors='ignore').read()
    except OSError:
        return ''
    m = re.search(r'^##\s*(?:摘要|Abstract)\s*\n(.*?)(?=^##\s|\Z)', text, re.M | re.S | re.I)
    a = m.group(1).strip() if m else ''
    return '' if a.startswith('（摘要需从原文获取）') else a


def terms(text):
    toks = [t.strip('-') for t in _TOK.findall((text or '').lower())]
    toks = [t for t in toks if t and t not in STOP and not t.isdigit()]
    out = set(toks)
    out.update('%s %s' % (a, b) for a, b in zip(toks, toks[1:]))
    return out


def _known_keywords():
    try:
        import themes as th
        kws = set()
        for t in th.THEMES:
            kws.update(k.lower() for k in th.THEME_KEYWORDS_HI.get(t, []) + th.THEME_KEYWORDS_LO.get(t, []))
        return kws
    except Exception:
        return set()


def analyze(papers, top=60, min_docs=15, abstracts=None):
    abstracts = abstracts if abstracts is not None else {}
    un = [p for p in papers if not p['themes']]
    asg = [p for p in papers if p['themes']]
    reasons = Counter()
    for p in un:
        if p['article_kind'] and p['article_kind'] != 'research':
            reasons['非研究文献（%s）' % p['article_kind']] += 1
        elif p['theme_status'] == 'out-of-scope':
            reasons['已判主题外（out-of-scope）'] += 1
        elif not abstracts.get(p['slug']):
            reasons['缺摘要，无法判定'] += 1
        else:
            reasons['有摘要但未命中任何主题词'] += 1

    def jkey(p):
        return p['journal'] or '（未知期刊）'
    j_un, j_all = Counter(jkey(p) for p in un), Counter(jkey(p) for p in papers)
    journals = []
    for j, n in j_un.most_common(25):
        share_un, share_all = n / max(1, len(un)), j_all[j] / max(1, len(papers))
        journals.append({'journal': j, 'unassigned': n, 'total': j_all[j],
                         'unassigned_rate': n / j_all[j], 'enrichment': share_un / share_all if share_all else 0})

    df_un, df_as = Counter(), Counter()
    theme_by_term = defaultdict(Counter)
    examples = defaultdict(list)
    for p in un:
        for t in terms(p['title'] + ' ' + abstracts.get(p['slug'], '')):
            df_un[t] += 1
            if len(examples[t]) < 3:
                examples[t].append(p['title'][:110])
    for p in asg:
        for t in terms(p['title'] + ' ' + abstracts.get(p['slug'], '')):
            if t in df_un:
                df_as[t] += 1
                for th in p['themes']:
                    theme_by_term[t][th] += 1
    known = _known_keywords()
    rows = []
    nu, na = max(1, len(un)), max(1, len(asg))
    for t, n in df_un.items():
        if n < min_docs:
            continue
        a = df_as[t]
        enr = (n / nu) / ((a + 1) / na)
        dist = theme_by_term[t]
        best, best_n = (dist.most_common(1)[0] if dist else ('', 0))
        conc = best_n / a if a else 0
        # 保留两类：① 相对已归属文献富集（八主题外的方向）；
        # ② 在已归属文献里高度集中于某个主题（词表漏收的该主题词）。其余是通用词。
        if enr < 1.5 and not (a >= 5 and conc >= 0.6):
            continue
        if a >= 5 and conc >= 0.6:
            sugg = '加入 %s 关键词' % best
        elif a < 5 or enr >= 8:
            sugg = '八主题外方向：候选新主题，或明确划为主题外'
        else:
            sugg = '跨主题，需人工判断'
        rows.append({'term': t, 'unassigned_docs': n, 'assigned_docs': a, 'enrichment': round(enr, 1),
                     'score': math.log(n) * max(min(enr, 20), 5 * conc if sugg.startswith('加入') else 0),
                     'top_theme': best, 'theme_concentration': round(conc, 2),
                     'already_keyword': t in known, 'suggestion': sugg, 'examples': examples[t]})
    # 先按富集度×覆盖排序；二元词组优先于被它包含的单词（更具体）
    rows.sort(key=lambda r: -r['score'])
    picked, seen_words = [], set()
    for r in rows:
        if ' ' not in r['term'] and r['term'] in seen_words:
            continue
        picked.append(r)
        seen_words.update(r['term'].split())
        if len(picked) >= top:
            break
    return {'n': len(papers), 'unassigned': len(un), 'reasons': reasons, 'journals': journals,
            'terms': picked}


def render(R):
    n, u = R['n'], R['unassigned']
    L = ['# 未归属八主题的文献画像', '',
         '> 论文 %d 篇，未归属 **%d** 篇（%.1f%%）。下表帮助判断：是词表太窄（可加关键词），'
         '还是本就在八主题之外。建议改动先在 `themes.py` 小步加词，再重跑统计看占比变化。'
         % (n, u, 100.0 * u / n if n else 0), '', '## 为什么没归属', '', '| 原因 | 篇数 | 占未归属 |', '|---|---:|---:|']
    for k, v in R['reasons'].most_common():
        L.append('| %s | %d | %.1f%% |' % (k, v, 100.0 * v / u if u else 0))
    L += ['', '## 期刊分布（未归属最多的 25 个）', '',
          '| 期刊 | 未归属 | 该刊总数 | 该刊未归属率 | 富集倍数 |', '|---|---:|---:|---:|---:|']
    for j in R['journals']:
        L.append('| %s | %d | %d | %.0f%% | %.1f |' % (j['journal'], j['unassigned'], j['total'],
                                                     100 * j['unassigned_rate'], j['enrichment']))
    L += ['', '> 未归属率高的期刊若本身是农学/生态/食品类，多半是"主题外"；若是 Plant Cell 这类核心刊，说明词表有缺口。', '',
          '## 高频且富集的词（候选关键词）', '',
          '"已归属篇数"指同一个词在已归属文献里出现的篇数；"集中度"= 其中落在最常见主题的比例。', '',
          '| 词 | 未归属篇数 | 已归属篇数 | 富集 | 最常见主题（集中度） | 已在词表 | 建议 |', '|---|---:|---:|---:|---|---|---|']
    for r in R['terms']:
        L.append('| %s | %d | %d | %.1f | %s | %s | %s |' % (
            r['term'], r['unassigned_docs'], r['assigned_docs'], r['enrichment'],
            ('%s（%.0f%%）' % (r['top_theme'], 100 * r['theme_concentration'])) if r['top_theme'] else '—',
            '是' if r['already_keyword'] else '', r['suggestion']))
    L += ['', '## 建议明细（含示例标题）', '']
    by_s = defaultdict(list)
    for r in R['terms']:
        by_s[r['suggestion']].append(r)
    for s, rs in sorted(by_s.items()):
        L += ['### ' + s, '']
        for r in rs[:15]:
            L.append('- **%s**（未归属 %d 篇）：%s' % (r['term'], r['unassigned_docs'],
                                                  '；'.join('“%s”' % e for e in r['examples'])))
        L.append('')
    L += ['> "已在词表"为"是"却仍大量未归属，通常是 LO 低置信词（需 ≥2 个才归属）或被 claim 守卫过滤，'
          '可考虑升级为 HI 词。']
    return '\n'.join(L) + '\n'


def main(argv=None):
    ap = argparse.ArgumentParser(description='未归属八主题文献画像')
    ap.add_argument('--top', type=int, default=60)
    ap.add_argument('--min-docs', type=int, default=15)
    ap.add_argument('--out', default=os.path.join(BASE, 'reports'))
    a = ap.parse_args(argv)
    papers = kb_scan.scan_papers()
    abstracts = {p['slug']: _abstract(p['path']) for p in papers}
    R = analyze(papers, a.top, a.min_docs, abstracts)
    os.makedirs(os.path.join(a.out, 'stats'), exist_ok=True)
    with open(os.path.join(a.out, 'theme_gaps.md'), 'w', encoding='utf-8', newline='\n') as fh:
        fh.write(render(R))
    with open(os.path.join(a.out, 'stats', 'theme_gap_terms.csv'), 'w', encoding='utf-8-sig', newline='') as fh:
        w = csv.writer(fh)
        w.writerow(['term', 'unassigned_docs', 'assigned_docs', 'enrichment', 'top_theme',
                    'theme_concentration', 'already_keyword', 'suggestion', 'examples'])
        for r in R['terms']:
            w.writerow([r[k] for k in ('term', 'unassigned_docs', 'assigned_docs', 'enrichment', 'top_theme',
                                       'theme_concentration', 'already_keyword', 'suggestion')]
                       + [' | '.join(r['examples'])])
    print('🧩 未归属 %d/%d 篇；候选词 %d 个 → %s' % (R['unassigned'], R['n'], len(R['terms']),
                                                 os.path.join(a.out, 'theme_gaps.md')))
    return 0


if __name__ == '__main__':
    sys.exit(main())

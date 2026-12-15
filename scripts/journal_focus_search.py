#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
journal_focus_search.py — 白名单期刊 × 主题 双重限定检索（第二通道）

    核心期刊 [Journal] ∩ 主题词[Title/Abstract] → PubMed 检索 → 统一闸门 → 入库

只在植物/农学/组学核心刊范围内检索，天然排除医学/能源/社科污染，
也是"关注期刊"最新文献的主要来源。

用法:
    python3 scripts/journal_focus_search.py --days 7 --max 20 [--core-only] [--dry-run] [--import]

配置: config/search.yaml
    journals.core     期刊范围（--core-only 时使用；否则用 JCR 植物/组学子集）
    topics[*]         channels 含 journal 的主题
    retrieval.journal_group_size / journal_max_per_query

2026-12 重构修复的问题
----------------------
1. `--max` 被忽略：旧 _esearch_post 写死 retmax=50。
2. 主题词不加引号、不限字段：`single nucleus OR blue light` 被 PubMed 拆成
   AND 并在全部字段（含作者单位）里匹配。现统一 "短语"[Title/Abstract]。
3. 导入页 `title: {title[:80]}` 未转义（标题含冒号即写坏 YAML），且不写 themes。
   现改用 paper_intake 统一模板与闸门。
4. 网络失败静默当 0 结果；现在计数并在全部失败时以退出码 4 结束。
"""
import argparse
import os
import re
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import lit_config
import pubmed_client
import paper_intake
from kb_paths import STATE_DIR

try:
    from jcr_whitelist import JOURNAL_JCR_PLANT
except Exception:
    JOURNAL_JCR_PLANT = []

# 兼容旧名
CORE_JOURNALS = lit_config.core_journals()
TOPICS = [lit_config.pubmed_topic_clause(t, 'journal') for t in lit_config.topics('journal')]


def get_journals(core_only=False):
    """期刊集: core_only=True 用配置里的核心刊；否则用 JCR 名单中植物/组学相关子集。"""
    if core_only:
        return lit_config.core_journals()
    return [j for j in JOURNAL_JCR_PLANT
            if re.search(r'plant|botan|crop|agron|hortic|forest|genome|genetic|breed|'
                         r'transcript|mol|cell|patholog|physiolog', j, re.I)
            and len(j) < 50]


def _journal_term(j):
    """有 ISSN（config 显式或 NLM 校验缓存）就用 "xxxx-xxxx"[is]，精确且不受期刊改名/缩写影响；
    否则退回 "名称"[Journal]（名称必须与 NLM 目录一致，否则静默 0 命中——见 tools/validate_journals.py）。"""
    issn = lit_config.journal_issn(j)
    if issn:
        return '"%s"[is]' % issn
    return '"%s"[Journal]' % j.replace('"', '')


def journal_or_clause(journals):
    """期刊列表 → OR 子句。"""
    return '(' + ' OR '.join(_journal_term(j) for j in journals) + ')'


def build_queries(journals, group_size):
    groups = [journals[i:i + group_size] for i in range(0, len(journals), group_size)]
    out = []
    for gi, jg in enumerate(groups):
        for t in lit_config.topics('journal'):
            q = '(%s AND %s)' % (journal_or_clause(jg), lit_config.pubmed_topic_clause(t, 'journal'))
            out.append(('g%d/%s' % (gi + 1, t['id']), q))
    return groups, out


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description='白名单期刊 × 主题 双限定检索')
    ap.add_argument('--days', type=int, default=7)
    ap.add_argument('--max', type=int, default=None, help='每个检索式最多返回条数')
    ap.add_argument('--core-only', action='store_true', help='只用 config 中的核心期刊')
    ap.add_argument('--dry-run', action='store_true', help='只打印检索计划')
    ap.add_argument('--import', dest='do_import', action='store_true', help='写入知识库')
    return ap.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    maxr = args.max or int(lit_config.retrieval('journal_max_per_query', 20))
    group = int(lit_config.retrieval('journal_group_size', 20))
    journals = get_journals(args.core_only)
    groups, queries = build_queries(journals, group)
    print('期刊数: %d (core_only=%s), 主题数: %d, 天数: %d, 每式上限: %d'
          % (len(journals), args.core_only, len(lit_config.topics('journal')), args.days, maxr))
    print('计划检索 %d 次（%d 组 × %d 主题，每组 ≤%d 刊）'
          % (len(queries), len(groups), len(lit_config.topics('journal')), group))
    if args.dry_run:
        if groups:
            print('  期刊子句示例: %s ...' % journal_or_clause(groups[0])[:200])
        for t in lit_config.topics('journal')[:3]:
            print('  主题子句[%s]: %s' % (t['id'], lit_config.pubmed_topic_clause(t, 'journal')[:200]))
        return 0

    all_ids, failed = set(), []
    for qid, q in queries:
        try:
            ids = pubmed_client.esearch(q, days=args.days, retmax=maxr)
        except pubmed_client.PubMedError as exc:
            failed.append(qid)
            print('  ⚠ %s 失败: %s' % (qid, str(exc)[:80]))
            continue
        if ids:
            print('  [%s] %d hits' % (qid, len(ids)))
        all_ids.update(ids)
    print('\n去重后 PMID 总数: %d（检索式失败 %d/%d）' % (len(all_ids), len(failed), len(queries)))

    os.makedirs(STATE_DIR, exist_ok=True)
    out = os.path.join(STATE_DIR, 'journal_focus_search.ids')
    with open(out, 'w', encoding='utf-8') as f:
        f.write('\n'.join(sorted(all_ids)))
    print('已写入 %s' % out)

    if args.do_import and all_ids:
        index = paper_intake.load_index()
        todo = [p for p in sorted(all_ids) if not index.find(pmid=p)[0]]
        print('\n导入阶段: %d 个 PMID（库内已有 %d 个，跳过抓取）'
              % (len(todo), len(all_ids) - len(todo)))
        papers = list(pubmed_client.efetch(todo).values())
        st = paper_intake.import_papers(papers, 'pubmed-journal', index=index,
                                        today=datetime.now().strftime('%Y-%m-%d'),
                                        write_raw=True)
        rej = {k: v for k, v in st.items() if k in paper_intake.FUNNEL_BUCKETS and v}
        print('导入完成: %d 篇新增概念页；拒收/跳过: %s；out-of-scope %d'
              % (st['imported'], rej or '无', st['out_of_scope']))
        print('SUMMARY imported=%d fetched=%d pmids=%d' % (st['imported'], len(papers), len(all_ids)))
    if queries and len(failed) == len(queries):
        print('❌ 全部检索式失败', file=sys.stderr)
        return 4
    return 0


if __name__ == '__main__':
    sys.exit(main())

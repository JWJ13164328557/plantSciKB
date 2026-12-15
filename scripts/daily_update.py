#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
每日植物学文献自动检索与完整导入（PubMed 主通道）

用法:
    python3 daily_update.py [--days 1] [--max 50] [--budget 秒] [--import]

2026-12 重构要点
----------------
* 检索式、期刊名单 → config/search.yaml（lit_config），不再在代码里写死；
* 网络 → pubmed_client：批量 efetch（旧版逐篇 curl，几百次请求常被超时杀掉）、
  限速 + 重试、默认按 Entrez 日期(edat)检索，回溯 1 天不再漏"提前在线"文章；
* 去重 → paper_ids.KBIndex：DOI 不区分大小写 + PMID + 标题三重键；
  已在库的 PMID 在抓取前就跳过，省掉无用请求；
* 闸门与页面模板 → paper_intake（三条导入通道共用一套）。
* 全部检索式失败时以退出码 4 结束，而不是"静默 0 篇"。
"""
import argparse
import os
import re
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from kb_paths import BASE  # 统一根目录解析: KB_BASE/APP_DIR 环境变量优先
from text_utils import clip_sentences
import lit_config
import pubmed_client
import paper_intake
from paper_ids import KBIndex
from species_registry import build_search_and_clause

CONCEPTS_DIR = os.path.join(BASE, 'concepts', 'papers')   # SCHEMA: papers/
METHODS_DIR = os.path.join(BASE, 'concepts', 'methods')   # SCHEMA: methods/

try:
    from jcr_whitelist import journal_in_jcr  # noqa: F401  (兼容旧调用方)
except ImportError:  # pragma: no cover
    def journal_in_jcr(journal_name):
        return False

PLANT_SPECIES = build_search_and_clause()


def _save_funnel(retrieved, funnel, passed):
    """漏斗落盘 .pipeline_state/funnel/<date>.json（tools/compare_runs.py 读取）。"""
    import json
    from kb_paths import STATE_DIR
    d = os.path.join(STATE_DIR, 'funnel')
    try:
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, time.strftime('%Y-%m-%d') + '.json'), 'w', encoding='utf-8') as fh:
            json.dump(dict(funnel, retrieved=retrieved, passed=passed,
                           date_field=lit_config.retrieval('date_field', 'edat')), fh, indent=1)
    except OSError:
        pass


def build_queries(channel='pubmed'):
    """config 主题 → PubMed 检索式（主题词 AND 物种限定）。返回 [(topic_id, query)]。"""
    return [(t['id'], '(%s AND %s)' % (lit_config.pubmed_topic_clause(t, channel), PLANT_SPECIES))
            for t in lit_config.topics(channel)]


# ── 兼容旧名：其他脚本 / 测试可能仍引用这些常量 ──
SEARCH_QUERIES = [q for _tid, q in build_queries()]
JOURNAL_EXACT = set(lit_config.allow_journals())
JOURNAL_EXACT_LOWER = {j.lower() for j in JOURNAL_EXACT}
JOURNAL_KEYWORDS = lit_config.journal_keywords()


def get_existing_dois():
    """库内已有文献索引（兼容旧接口：支持 `doi in get_existing_dois()`）。"""
    return KBIndex(os.path.join(BASE, 'concepts'))


def search_pubmed(query, days=1, max_results=10):
    """兼容旧接口：失败返回 []（新代码请直接用 pubmed_client.esearch）。"""
    try:
        return pubmed_client.esearch(query, days=days, retmax=max_results)
    except pubmed_client.PubMedError as exc:
        print('  ⚠ esearch 失败: %s' % exc, file=sys.stderr)
        return []


def fetch_full_paper(pmid):
    """兼容旧接口：抓取单篇。"""
    return pubmed_client.efetch([pmid]).get(str(pmid))


def parse_pubmed_article(xml_bytes, pmid=''):
    """兼容旧接口：解析 efetch XML 的第一篇。"""
    papers = pubmed_client.parse_pubmed_xml(xml_bytes)
    if not papers:
        return None
    p = papers[0]
    if pmid and not p.get('pmid'):
        p['pmid'] = str(pmid)
    return p


def _read_frontmatter(path, max_bytes=65536):
    """只读起始到第二个 '---' 的 frontmatter，不按固定字节数截断。"""
    buf = []
    total = 0
    with open(path, encoding='utf-8', errors='ignore') as fh:
        for line in fh:
            buf.append(line)
            total += len(line)
            if len(buf) > 1 and line.strip() in ('---', '...'):
                break
            if total >= max_bytes:
                break
    return ''.join(buf)


def _count_pages_created_today():
    """当日 created 字段等于今天的页面数（唯一可复核的"实际新增"口径）。"""
    day = datetime.now().strftime('%Y-%m-%d')
    n = 0
    try:
        names = os.listdir(CONCEPTS_DIR)
    except OSError:
        return 0
    for name in names:
        if not name.endswith('.md'):
            continue
        try:
            head = _read_frontmatter(os.path.join(CONCEPTS_DIR, name))
        except OSError:
            continue
        m = re.search(r'^created:\s*"?(\d{4}-\d{2}-\d{2})', head, re.M)
        if m and m.group(1) == day:
            n += 1
    return n


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description='PubMed 主题×物种检索与导入')
    ap.add_argument('--days', type=int, default=None,
                    help='回溯天数（默认取 config retrieval.lookback_days，缺省 1）')
    ap.add_argument('--max', type=int, default=None,
                    help='每个检索式最多返回条数（默认 config retrieval.max_per_query）')
    ap.add_argument('--budget', type=int, default=0, help='软时间预算（秒，0=不限）')
    ap.add_argument('--import', dest='do_import', action='store_true', help='写入知识库')
    return ap.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    days = args.days if args.days is not None else int(lit_config.retrieval('lookback_days', 1))
    max_results = args.max if args.max is not None else int(lit_config.retrieval('max_per_query', 50))
    budget = args.budget
    auto_import = args.do_import
    started_at = time.time()
    today = datetime.now().strftime('%Y-%m-%d')

    def budget_left():
        return float('inf') if budget <= 0 else budget - (time.time() - started_at)

    queries = build_queries('pubmed')
    print(f"🔍 检索最近 {days} 天植物学文献（{len(queries)} 个主题检索式，"
          f"日期口径 {lit_config.retrieval('date_field', 'edat')}）...")
    print(f"📅 {datetime.now().strftime('%Y-%m-%d %H:%M')}  配置: {lit_config.config_path()}")

    index = get_existing_dois()
    print(f"📚 库内已有: DOI {len(index.by_doi)} / PMID {len(index.by_pmid)}")
    all_pmids = set()
    pmid_topics = {}
    query_failures = []
    for tid, q in queries:
        try:
            ids = pubmed_client.esearch(q, days=days, retmax=max_results)
        except pubmed_client.PubMedError as exc:
            query_failures.append(tid)
            print(f"  ⚠ 检索式 {tid} 失败: {exc}", file=sys.stderr)
            continue
        print(f"  [{tid}] {len(ids)} 篇")
        all_pmids.update(ids)
        for i in ids:
            pmid_topics.setdefault(i, []).append(tid)

    print(f"📊 PubMed 候选: {len(all_pmids)} 篇")

    funnel = {k: 0 for k in ('cap_unprocessed', 'budget_unprocessed') + paper_intake.FUNNEL_BUCKETS}
    journal_rejects = {}
    new_papers, purity_rejects, purity_suspects, topic_rejects = [], [], [], []

    cap = max(100, max_results * len(queries))
    candidate_pmids = sorted(all_pmids)[:cap]
    funnel['cap_unprocessed'] = len(all_pmids) - len(candidate_pmids)
    # 抓取前先按 PMID 去重：已在库的不再请求
    to_fetch = []
    for pmid in candidate_pmids:
        if index.find(pmid=pmid)[0]:
            funnel['dup_existing'] += 1
        else:
            to_fetch.append(pmid)

    batch = int(lit_config.retrieval('efetch_batch', 100))
    fetched = {}
    exhausted = False
    for i in range(0, len(to_fetch), batch):
        if budget_left() <= 5:
            exhausted = True
            funnel['budget_unprocessed'] = len(to_fetch) - i
            print(f"⚠ PARTIAL: 预算 {budget}s 用尽，已抓取 {i}/{len(to_fetch)} 篇候选", flush=True)
            break
        fetched.update(pubmed_client.efetch(to_fetch[i:i + batch], batch=batch))
    processed = to_fetch[:len(to_fetch) - funnel['budget_unprocessed']]

    for pmid in processed:
        p = fetched.get(pmid)
        if not p or not p.get('title'):
            funnel['fetch_failed'] += 1
            continue
        p['search_topics'] = pmid_topics.get(pmid, [])
        v = paper_intake.admit(p, index)
        if not v.ok:
            funnel[v.bucket] += 1
            paper_intake.log_reject(p, v, 'pubmed-daily')
            row = {'pmid': pmid, 'title': p['title'], 'journal': p.get('journal'), 'reasons': [v.reason]}
            if v.bucket == 'journal_reject':
                j = (p.get('journal') or '?').strip() or '?'
                journal_rejects[j] = journal_rejects.get(j, 0) + 1
            elif v.bucket == 'topic_reject':
                topic_rejects.append(row)
                print(f"     ⛔ 主题相关性拒收: {v.reason} | {p['title'][:45]}")
            elif v.bucket == 'purity_reject':
                purity_rejects.append(row)
                print(f"     ⛔ 纯度闸门拒收: {v.reason} | {p['title'][:45]}")
            elif v.bucket == 'theme_filter_reject':
                print(f"     ⛔ 主题过滤拒绝 (非植物): {v.reason} | {p['title'][:45]}")
            continue
        if v.suspect:
            purity_suspects.append({'pmid': pmid, 'title': p['title'],
                                    'journal': p.get('journal'), 'reasons': [v.reason]})
        p['_journal_tier'] = v.journal_tier
        index.add({'doi': p.get('doi'), 'pmid': pmid, 'title': p['title']})  # 本轮内去重
        new_papers.append(p)
        print(f"  ✅ {p['title'][:65]}")
        print(f"     {p['journal']} ({p['year']}) | PMID:{p['pmid']} | {p['first_author']}")

    funnel_passed = len(new_papers)
    funnel_sum = sum(funnel.values()) + funnel_passed
    funnel_ok = (funnel_sum == len(all_pmids))
    print("📐 漏斗: 检索=%d | " % len(all_pmids)
          + " ".join("%s=%d" % (k, v) for k, v in funnel.items() if v)
          + " passed=%d | 合计=%d %s" % (funnel_passed, funnel_sum, 'OK' if funnel_ok else 'INCONSISTENT'))
    _save_funnel(len(all_pmids), funnel, funnel_passed)
    if journal_rejects:
        top = sorted(journal_rejects.items(), key=lambda kv: -kv[1])[:12]
        print("📰 期刊被拒 TOP: " + "; ".join("%s×%d" % (k[:40], v) for k, v in top))
    print(f"\n📋 待导入: {len(new_papers)} 篇")

    imported_papers, skipped_papers, oos_rows = [], [], []
    imported = 0
    if auto_import and new_papers:
        print("\n📥 导入完整论文...")
        for p in new_papers:
            path, info = paper_intake.write_paper_page(p, 'pubmed', today, p.get('_journal_tier', ''),
                                                       write_raw=True)
            if not path:
                print(f"     skip existing: daily-{p['pmid']}")
                skipped_papers.append(p)
                continue
            if info[1] != 'mapped':
                oos_rows.append(p)
            imported += 1
            imported_papers.append(p)
        paper_intake.audit_out_of_scope(oos_rows, today)
        print(f"✅ 导入: {imported} 篇（其中 out-of-scope {len(oos_rows)} 篇，已入审计表）")
        _update_index_md(imported_papers)
    print(f"SUMMARY imported={imported} candidates={len(new_papers)} "
          f"pmids={len(candidate_pmids)} partial={int(exhausted)} "
          f"query_failed={len(query_failures)}/{len(queries)}")

    buf = []
    buf.append(f"# 每日文献更新报告\n\n{today}\n\n")
    buf.append(f"检索: {len(all_pmids)} 篇\n")
    buf.append(f"候选（通过过滤）: {len(new_papers)} 篇\n")
    if query_failures:
        buf.append(f"\n⚠ **检索式失败 {len(query_failures)}/{len(queries)}**："
                   f"{', '.join(query_failures)}（网络或 NCBI 限流，结果不完整）\n")
    buf.append("\n### 检索漏斗\n\n")
    buf.append("| 环节 | 篇数 |\n|---|---:|\n")
    buf.append(f"| 检索命中 | {len(all_pmids)} |\n")
    for k, v in funnel.items():
        if v:
            buf.append(f"| {paper_intake.FUNNEL_LABELS.get(k, k)} | {v} |\n")
    buf.append(f"| **通过并待导入** | **{funnel_passed}** |\n")
    buf.append(f"| 合计 | {funnel_sum} |\n\n")
    if not funnel_ok:
        buf.append(f"⚠ **漏斗对账不平**：合计 {funnel_sum} ≠ 检索 {len(all_pmids)}，"
                   f"差额 {len(all_pmids) - funnel_sum} 篇无归属，需排查。\n\n")
    else:
        buf.append("漏斗对账：合计等于检索数，每一篇都有归属。\n\n")
    if journal_rejects:
        top = sorted(journal_rejects.items(), key=lambda kv: -kv[1])[:12]
        buf.append("**期刊被拒 TOP（白名单缺口诊断，可加入 config/search.yaml 的 journals.allow）**\n\n")
        for j, n in top:
            buf.append(f"- {j} ×{n}\n")
        buf.append("\n")
    if auto_import:
        buf.append(f"实际新增页面: {imported} 篇\n")
        buf.append(f"跳过已存在页面: {len(skipped_papers)} 篇\n")
        created_today = _count_pages_created_today()
        buf.append(f"全库当日 created 页面（含 multisource/其他通道）: {created_today} 篇\n")
        if created_today != imported:
            buf.append(f"差额: {created_today - imported} 篇（由其他导入通道写入，"
                       f"本脚本 imported 只统计本通道）\n")
            if created_today < imported:
                buf.append("⚠ 磁盘新增少于导入计数：可能有页面写入失败或 created 字段异常。\n")
    else:
        buf.append("实际新增页面: 未执行（未启用 --import）\n")
    buf.append("\n## 本次实际新增\n\n")
    if imported_papers:
        for p in imported_papers:
            buf.append(f"- {p['title']} ({p['journal']} {p['year']}) PMID:{p['pmid']}\n")
    else:
        buf.append("（无）\n")
    for title, rows, note in (
            ("已存在而跳过（未新增）", [{'title': p['title'], 'journal': p['journal'], 'pmid': p['pmid'],
                                        'reasons': []} for p in skipped_papers], ''),
            ("八主题相关性拒收", topic_rejects, ''),
            ("纯度闸门拒收（研究对象非植物）", purity_rejects, ''),
            ("纯度待审（信号冲突，导入后复核）", purity_suspects,
             "> 这些条目的信号互相矛盾，已先行导入以便人工判断；若其页面随后被 phase5_5/phase5_6 隔离，"
             "会从 concepts/papers 移出，并在报告的「当日隔离与回抓」一节登记。\n\n")):
        if rows:
            buf.append(f"\n## {title}\n\n{note}")
            for r in rows:
                why = ', '.join(x for x in r['reasons'][:3] if x)
                buf.append(f"- {r['title']} ({r['journal']}) PMID:{r['pmid']}"
                           + (f" — {why}" if why else '') + "\n")

    _write_and_merge_report(BASE, ''.join(buf), rehearsal=not auto_import)
    print(f"\n📄 报告: {BASE}/daily_report.md")
    print(f"PURITY rejected={len(purity_rejects)} suspect={len(purity_suspects)}")
    if queries and len(query_failures) == len(queries):
        print("❌ 全部检索式失败（网络/NCBI 不可达），以退出码 4 结束", file=sys.stderr)
        return 4
    return 0


def _update_index_md(imported_papers):
    idx_path = os.path.join(BASE, 'index.md')
    if not imported_papers or not os.path.exists(idx_path):
        return
    with open(idx_path, 'r', encoding='utf-8') as f:
        lines = f.readlines()
    for i, line in enumerate(lines):
        if '## Comparisons' in line:
            for j, p in enumerate(imported_papers):
                lines.insert(i + j, f"- [[daily-{p['pmid']}]] — {clip_sentences(p['title'], 90)} "
                                    f"({p['journal']} {p['year']})\n")
            break
    with open(idx_path, 'w', encoding='utf-8') as f:
        f.writelines(lines)


def _write_and_merge_report(base, body, rehearsal=False):
    """落盘单次运行底账，并把当日所有运行合并成 daily_report.md。

    单次底账：_review/daily_runs/<date>_<HHMMSS>.md（只增不改，可审计）
    合并报告：daily_report.md（最新运行在最前，每次运行独立成节）

    rehearsal=True（未 --import 的演练运行）落 _review/daily_runs_dry/，
    不参与 daily_report.md 合并 —— 生产日报只统计真正写入文献的运行。
    """
    import glob
    runs_dir = os.path.join(base, '_review',
                            'daily_runs_dry' if rehearsal else 'daily_runs')
    os.makedirs(runs_dir, exist_ok=True)
    stamp = datetime.now().strftime('%Y-%m-%d_%H%M%S')
    run_path = os.path.join(runs_dir, stamp + '.md')
    # 同一秒内二次调用（重试/测试）不能覆盖上一次的底账。
    n = 1
    while os.path.exists(run_path):
        n += 1
        run_path = os.path.join(runs_dir, '%s_%d.md' % (stamp, n))
    with open(run_path, 'w', encoding='utf-8') as fh:
        fh.write(body)

    if rehearsal:
        print(f"🧪 演练运行（未导入），底账已存 {run_path}，不并入 daily_report.md")
        return

    today = datetime.now().strftime('%Y-%m-%d')
    runs = sorted(glob.glob(os.path.join(runs_dir, today + '_*.md')), reverse=True)
    parts = ['# 每日文献更新报告\n\n',
             '%s\n\n' % today,
             '> 本日共 %d 次运行，按时间倒序合并；每次运行单独成节，互不覆盖。\n' % len(runs)]
    for rp in runs:
        txt = open(rp, encoding='utf-8').read()
        # 去掉单次底账自带的 H1 与日期行，避免合并后出现多个一级标题
        txt = re.sub(r'^# 每日文献更新报告\s*\n\s*\n?\d{4}-\d{2}-\d{2}\s*\n', '', txt, count=1)
        hhmmss = os.path.basename(rp).split('_', 1)[1][:-3]
        parts.append('\n## 运行 %s:%s:%s\n\n' % (hhmmss[:2], hhmmss[2:4], hhmmss[4:6]))
        parts.append(txt.rstrip() + '\n')
    with open(os.path.join(base, 'daily_report.md'), 'w', encoding='utf-8') as fh:
        fh.write(''.join(parts))


if __name__ == '__main__':
    sys.exit(main())

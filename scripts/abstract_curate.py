#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
abstract_curate.py — 只有摘要的论文：摘要级提炼（优雅降级）
=============================================================
为什么需要：深度提炼只处理有全文的论文。真实库里约 70% 没有全文，这些页面
既没有"核心发现"、也就不生成证据，物种停在占位，主题综述完全看不到它们。

做法（拿不到全文时的次优解，并且**明确标注层级**）：
  * 读论文页的 `## 摘要`（PubMed 英文摘要）；
  * 抽取 1~4 条结论句：LLM 可用时按与全文相同的结构化 schema 抽取（引句须是摘要原文）；
    否则用信号句规则（比全文版多认 "Here we show / Our results suggest" 等摘要句式）；
  * 物种按"题目 + 摘要"识别（减少物种占位）；
  * 写入 `## 深度提炼`，其中 `**来源类型**: 摘要`、frontmatter `curation_level: abstract`。

下游如何对待摘要级：
  * 证据页带 `evidence_level: "abstract"`；主题综述与知识点梳理在引用处标"摘要级"，
    共识若只由摘要级论断支持会单独注明；
  * 全文后来到位时，deep_curate_all 会整段覆盖并把 curation_level 改为 fulltext。

不会覆盖已有全文提炼；非研究类（更正/社论等）跳过。

用法：
    python abstract_curate.py                 # 处理全部待提炼页（默认每次上限见 config fulltext.abstract_curate_max）
    python abstract_curate.py --limit 50 --dry-run
    python abstract_curate.py --dois dois.txt
"""
import argparse
import io
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from kb_paths import BASE  # noqa: E402
import kb_scan  # noqa: E402
import frontmatter as fmx  # noqa: E402
import fulltext_locate as fl  # noqa: E402
import article_kind  # noqa: E402
from species_patterns import order_species  # noqa: E402

try:
    import llm_extract
except Exception:  # pragma: no cover
    llm_extract = None

MIN_ABSTRACT_CHARS = 300
MAX_FINDINGS = 4

_SIGNALS = [
    (r'\bhere,?\s+we\s+(show|report|demonstrate|identif|reveal|found|find|uncover|describe)', 5),
    (r'\bwe\s+(found|show|demonstrat|reveal|identif|discover|observ|confirm|conclude|uncover)', 5),
    (r'\b(our|these|the)\s+(results|data|findings|analyses)\s+(show|demonstrat|reveal|indicat|suggest|confirm|support|provide)', 4),
    (r'\bthis\s+study\s+(reveals|demonstrates|shows|identifies|provides|uncovers|establishes)', 4),
    (r'\b(taken\s+together|in\s+conclusion|in\s+summary|collectively|overall)\s*,', 4),
    (r'\b(is|are|was|were)\s+(required|necessary|essential|critical|crucial|sufficient)\s+(for|to)\b', 3),
    (r'\bplays?\s+an?\s+(critical|crucial|key|essential|important|pivotal|central)\s+role', 4),
    (r'\b(directly|specifically|significantly)\s+(regulates|controls|modulates|activates|inhibits|suppresses|promotes|enhances)', 4),
    (r'\b(interacts?\s+with|binds?\s+(to\s+)?the|phosphorylates?|ubiquitinates?)\s+[A-Z]', 4),
    (r'\b(overexpression|knockout|knockdown|silencing|mutation|loss)\s+of\s+[A-Za-z0-9-]+.{0,80}?'
     r'(resulted|led|increased|decreased|enhanced|reduced|promoted|inhibited|caused|conferred)', 4),
    (r'\b(increased|decreased|enhanced|reduced|improved|impaired)\s+(the\s+)?[a-z ]{3,40}\s+(by|in|of)\b', 2),
]
_BACKGROUND = re.compile(r'^\s*(however|although|despite|previous(ly)?|it\s+(is|has\s+been)\s+'
                         r'(known|reported|suggested)|little\s+is\s+known|the\s+mechanism)', re.I)


def abstract_findings(text, limit=MAX_FINDINGS):
    """摘要 → 结论句（按信号强度排序，保留原文顺序中的前 limit 条）。"""
    sents = re.split(r'(?<=[.!?])\s+(?=[A-Z(])', re.sub(r'\s+', ' ', text or '').strip())
    scored = []
    for i, s in enumerate(sents):
        s = s.strip()
        if len(s) < 40 or len(s) > 500 or _BACKGROUND.search(s):
            continue
        score = sum(w for rx, w in _SIGNALS if re.search(rx, s, re.I))
        if score >= 3:
            scored.append((score, i, s))
    top = sorted(scored, key=lambda x: (-x[0], x[1]))[:limit]
    return [s for _, _, s in sorted(top, key=lambda x: x[1])]


def _abstract(body):
    sec = kb_scan._section(body, '摘要') or kb_scan._section(body, 'Abstract')
    sec = re.sub(r'（摘要需从原文获取）', '', sec).strip()
    # 只要英文正文（中文摘要是翻译，引句要能对回原文）
    if len(re.findall(r'[A-Za-z]', sec)) < MIN_ABSTRACT_CHARS * 0.6:
        return ''
    return sec


def fill_missing_abstracts(pages, log=print, fetch=None):
    """页面没有英文摘要但有 PMID 时，从 PubMed 补回 `## 摘要` 段（真实库约 1400 页缺摘要段）。

    返回补回篇数。fetch 默认 pubmed_client.efetch（测试注入假函数）。
    """
    need = {}
    for p in pages:
        if not p.get('pmid'):
            continue
        try:
            with io.open(p['path'], encoding='utf-8', errors='ignore') as fh:
                body = fmx.split(fh.read())[1]
        except OSError:
            continue
        if not _abstract(body):
            need[str(p['pmid'])] = p
    if not need:
        return 0
    if fetch is None:
        import pubmed_client
        fetch = pubmed_client.efetch
    recs = fetch(list(need))
    n = 0
    for pmid, rec in (recs or {}).items():
        p = need.get(str(pmid))
        ab = (rec.get('abstract') or '').strip()
        if not p or len(ab) < MIN_ABSTRACT_CHARS:
            continue
        with io.open(p['path'], encoding='utf-8', errors='ignore') as fh:
            content = fh.read()
        if re.search(r'^## 摘要[ \t]*\n', content, re.M):
            content = re.sub(r'(^## 摘要[ \t]*\n)(.*?)(?=^## |\Z)',
                             lambda m: m.group(1) + ab + '\n\n', content, count=1, flags=re.M | re.S)
        else:
            pos = min([i for i in (content.find('\n## 深度提炼'), content.find('\n## 相关文献')) if i > 0]
                      or [len(content)])
            content = content[:pos].rstrip() + '\n\n## 摘要\n' + ab + '\n' + content[pos:]
        tmp = p['path'] + '.tmp'
        with io.open(tmp, 'w', encoding='utf-8', newline='\n') as fh:
            fh.write(content)
        os.replace(tmp, p['path'])
        n += 1
    log('  从 PubMed 补回摘要 %d/%d 篇' % (n, len(need)))
    return n


PLACEHOLDER_SPECIES = {'', 'plant', 'plants', 'plant (unspecified)', '未识别', '—', '-', 'unknown'}


def is_placeholder_species(p):
    return (p.get('primary_species') or '').strip().lower() in PLACEHOLDER_SPECIES


def refresh_species(papers, limit=1000, fetch_missing=True, fetch=None, dry_run=False, log=print):
    """已提炼但物种为占位（plant/未识别）的页面：补摘要后按"题目 + 摘要"重识别物种（第六轮，低成本）。

    真实库 44.5% 的页面物种是占位，主因是页面缺摘要（物种只按题目/摘要判定，不用全文兜底，
    见 deep_curate_all 的说明）。这里只做两件便宜的事：按 PMID 从 PubMed 补回摘要、重跑同一套
    物种识别；仍识别不出的保持占位，不猜。返回 {'checked','updated','fetched'}。
    """
    todo = [p for p in papers if p.get('curated') and is_placeholder_species(p)][:limit or None]
    st = {'checked': len(todo), 'updated': 0, 'fetched': 0}
    if not todo:
        return st
    if fetch_missing and not dry_run:
        try:
            st['fetched'] = fill_missing_abstracts(todo, log=log, fetch=fetch)
        except Exception as exc:
            log('  ⚠ 补回摘要失败: %s: %s' % (type(exc).__name__, exc))
    for p in todo:
        try:
            with io.open(p['path'], encoding='utf-8', errors='ignore') as fh:
                content = fh.read()
        except OSError:
            continue
        body = fmx.split(content)[1]
        abstract = _abstract(body)
        species = order_species(title=p.get('title', ''), abstract=abstract, fulltext='', limit=5)
        if not species or species == ['Plant (unspecified)']:
            continue
        new = re.sub(r'^\*\*主要物种\*\*:.*$', '**主要物种**: %s' % species[0], content, count=1, flags=re.M)
        new = re.sub(r'^\*\*物种\*\*:.*$', '**物种**: %s' % ', '.join(species), new, count=1, flags=re.M)
        if new != content:
            st['updated'] += 1
            if not dry_run:
                tmp = p['path'] + '.tmp'
                with io.open(tmp, 'w', encoding='utf-8', newline='\n') as fh:
                    fh.write(new)
                os.replace(tmp, p['path'])
    log('  物种占位重识别：检查 %d 篇，补回摘要 %d 篇，更新物种 %d 篇' % (st['checked'], st['fetched'], st['updated']))
    return st


def candidates(papers, have, only=None):
    out = []
    for p in papers:
        if p.get('curated'):
            continue                          # 已有全文级或摘要级提炼
        if p.get('doi_key') and p['doi_key'] in have:
            continue                          # 有全文：交给 deep_curate_all
        if only is not None and p.get('doi_key') not in only:
            continue
        if p.get('article_kind') and not article_kind.is_evidence_eligible(p['article_kind']):
            continue
        out.append(p)
    return out


def curate_one(p, use_llm=True, dry_run=False):
    """返回 'ok' / 'no_abstract' / 'no_findings' / 'nonresearch'。"""
    with io.open(p['path'], encoding='utf-8', errors='ignore') as fh:
        content = fh.read()
    fm, body = fmx.split(content)
    if '### 核心发现' in content:
        return 'skip_curated'
    abstract = _abstract(body)
    if not abstract:
        return 'no_abstract'
    title = p.get('title', '')
    kind = article_kind.kind_of(fm)
    if kind == 'research':
        kind, _ = article_kind.classify(title=title, doi=p.get('doi', ''), journal=p.get('journal', ''),
                                        body=abstract)
    if not article_kind.is_evidence_eligible(kind):
        return 'nonresearch'
    species = order_species(title=title, abstract=abstract, fulltext='', limit=5)
    primary = species[0] if species and species != ['Plant (unspecified)'] else 'Plant'

    note = '摘要信号句（规则）'
    findings, others = [], []
    ex = None
    if use_llm and llm_extract is not None:
        ex = llm_extract.extract_claims(abstract, title=title, doi=p.get('doi', ''))
    if ex is not None and ex.claims:
        if not dry_run:
            llm_extract.write_sidecar(p['slug'], p.get('doi', ''), ex, level='abstract')
        findings = [llm_extract.finding_line(c) for c in ex.demonstrated()][:MAX_FINDINGS]
        others = [c for c in ex.claims if c['status'] != 'demonstrated'][:4]
        note = 'LLM 结构化抽取（%s，仅摘要，引句已校验）' % ex.model
    else:
        findings = abstract_findings(abstract)
    if not findings and not others:
        return 'no_findings'
    block = '### 核心发现\n' + ('\n'.join('%d. %s' % (i + 1, f) for i, f in enumerate(findings))
                                if findings else '_（摘要中无本文证明的论断）_')
    if others:
        block += '\n\n### 推测与背景（不生成证据）\n' + '\n'.join(
            '- [%s] %s' % ({'speculated': '推测', 'cited': '引用前人'}.get(c['status'], c['status']), c['claim'])
            for c in others)
    section = ('## 深度提炼\n\n**主要物种**: %s\n**物种**: %s\n**方法**: （摘要级，未判定）\n'
               '**来源**: DOI:%s\n**来源类型**: 摘要（无全文；全文到位后自动以深度提炼覆盖）\n'
               '**抽取方式**: %s\n\n%s\n' % (primary, ', '.join(species) if species else '—',
                                          p.get('doi', ''), note, block))
    if '## 深度提炼' in content:
        content = re.sub(r'## 深度提炼.*?(?=\n## (?!深度)|\Z)', lambda _m: section.strip(), content, flags=re.S)
    else:
        pos = content.find('## 相关文献')
        content = (content[:pos] + section + '\n' + content[pos:]) if pos > 0 else (
            content.rstrip() + '\n\n' + section)
    fm2, body2 = fmx.split(content)
    if fm2:
        content = '---' + _fm_set(fm2, 'curation_level', 'abstract') + body2
    if not dry_run:
        tmp = p['path'] + '.tmp'
        with io.open(tmp, 'w', encoding='utf-8', newline='\n') as fh:
            fh.write(content)
        os.replace(tmp, p['path'])
    return 'ok'


def _fm_set(fm, key, value):
    pat = re.compile(r'^%s\s*:.*$' % re.escape(key), re.M)
    line = '%s: %s' % (key, value)
    return pat.sub(line, fm, count=1) if pat.search(fm) else fm.rstrip('\n') + '\n' + line + '\n'


def main(argv=None):
    ap = argparse.ArgumentParser(description='摘要级提炼（无全文论文的降级处理）')
    ap.add_argument('--limit', type=int, default=None, help='本次最多处理 N 篇（默认 config fulltext.abstract_curate_max=800）')
    ap.add_argument('--dois', default='', help='只处理这些 DOI（文件，每行一个）')
    ap.add_argument('--no-llm', action='store_true', help='只用规则（不消耗 LLM 预算）')
    ap.add_argument('--fetch-missing', action='store_true',
                    help='页面缺英文摘要但有 PMID 时先从 PubMed 补回（联网）')
    ap.add_argument('--refresh-species', type=int, default=0, metavar='N',
                    help='另外对最多 N 篇"已提炼但物种为占位"的页面重识别物种（0=不做）')
    ap.add_argument('--dry-run', action='store_true')
    a = ap.parse_args(argv)
    limit = a.limit if a.limit is not None else int(fl._cfg('abstract_curate_max', 800))
    only = None
    if a.dois:
        with io.open(a.dois, encoding='utf-8') as fh:
            only = {fl.doi_key(l) for l in fh if l.strip()}
    papers = kb_scan.scan_papers()
    todo = candidates(papers, fl.have_fulltext_keys(), only)
    todo.sort(key=lambda p: (p.get('year') or '0', p.get('created') or ''), reverse=True)
    if limit:
        todo = todo[:limit]
    if a.fetch_missing and todo and not a.dry_run:
        try:
            fill_missing_abstracts(todo)
        except Exception as exc:          # 补摘要失败不影响已有摘要的页面
            print('  ⚠ 补回摘要失败: %s: %s' % (type(exc).__name__, exc))
    stats = {}
    for i, p in enumerate(todo, 1):
        try:
            st = curate_one(p, use_llm=not a.no_llm, dry_run=a.dry_run)
        except Exception as exc:
            st = 'error_%s' % type(exc).__name__
        stats[st] = stats.get(st, 0) + 1
        if i % 200 == 0:
            print('  ...%d/%d 摘要级提炼 %d' % (i, len(todo), stats.get('ok', 0)), flush=True)
    print('=== 摘要级提炼 ===')
    print('  候选 %d 篇（无全文且未提炼）；写入 %d；无英文摘要 %d；摘要无结论句 %d；非研究类 %d'
          % (len(todo), stats.get('ok', 0), stats.get('no_abstract', 0), stats.get('no_findings', 0),
             stats.get('nonresearch', 0)))
    if a.refresh_species:
        refresh_species(kb_scan.scan_papers(), limit=a.refresh_species, fetch_missing=a.fetch_missing,
                        dry_run=a.dry_run)
    errs = {k: v for k, v in stats.items() if k.startswith('error')}
    if errs:
        print('  错误: %s' % errs)
    return 0


if __name__ == '__main__':
    sys.exit(main())

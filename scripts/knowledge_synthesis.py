#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""knowledge_synthesis.py — 主题级知识综述：共识 / 冲突 / 开放问题，每条带出处。

与 knowledge_digest（索引卡片：规模、高频分子、代表性结论）互补，本模块回答
"这个领域现在确定了什么、哪里说法不一致、还有什么没解决"。

论断池（每条论断都能回溯到 [[论文]] 与原文引句）
  * LLM 抽取 sidecar（raw/papers/extractions/*.json）：status 已区分
    demonstrated（本文证明）/ speculated（作者推测）/ cited（引用前人）；
  * 证据页（evidence/*.md）：旧的正则证据，只取"本文证明"类，且标注 extraction=regex。

两种综述方式
  * 规则法（默认兜底，无需 API）：
      - 共识：同一对分子（基因-基因 / 基因-化合物）被 ≥2 篇不同论文以**同向**作用证明；
      - 冲突：同一对分子在不同论文中被证明为**相反**作用（促进 vs 抑制）；
      - 开放问题：作者自述的推测/未解问题（speculated 论断、"remains unclear" 等句）。
  * LLM 法（llm.synthesis=auto 且有凭据）：把论断池（编号）交给模型归纳，
    输出必须引用论断编号；本地校验：编号必须存在、共识必须 ≥2 篇不同论文且全部为
    demonstrated、冲突两侧来自不同论文——不满足的条目丢弃。模型只能组织证据，不能新增证据。

产物：reports/synthesis/<theme>.md 与 reports/synthesis/index.md
用法：python3 scripts/knowledge_synthesis.py [--theme hormone] [--no-llm]
"""
import argparse
import hashlib
import json
import os
import re
import sys
from collections import defaultdict
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import kb_scan
from kb_paths import BASE, STATE_DIR

ETYPE_ORDER = ['genetic perturbation', 'protein interaction', 'DNA binding/regulation',
               'expression/regulation', 'phenotypic/association', 'omics/co-occurrence',
               'descriptive/observational']
ETYPE_ZH = {'genetic perturbation': '遗传扰动', 'protein interaction': '蛋白互作',
            'DNA binding/regulation': 'DNA 结合/调控', 'expression/regulation': '表达/调控',
            'phenotypic/association': '表型/关联', 'omics/co-occurrence': '组学/共现',
            'descriptive/observational': '描述/观察'}
STATUS_ZH = {'demonstrated': '本文证明', 'speculated': '作者推测', 'cited': '引用前人'}

_POS = re.compile(r'\b(promot|activat|induc|enhanc|increas|up-?regulat|positive(ly)?\b|stabiliz|'
                  r'is required for|are required for|necessary for|facilitat|stimulat)', re.I)
_NEG = re.compile(r'\b(repress|inhibit|suppress|decreas|reduc|down-?regulat|negative(ly)?\b|'
                  r'destabiliz|antagoniz|attenuat|impair|block|degrad)', re.I)
_OPEN = re.compile(r'\b(remains? (unclear|unknown|elusive|to be (determined|elucidated|established))|'
                   r'is (still )?(unclear|unknown|poorly understood)|future (studies|work|research)|'
                   r'further (studies|work|research|investigation)|it is possible that|we (propose|hypothesi[sz]e|speculate))',
                   re.I)
_JUNK_ENT = {'', 'plant', 'dna', 'rna', 'atp', 'gfp', 'yfp', 'gus', 'none'}


# ─────────────────────────── 论断池 ───────────────────────────
def build_pool(theme, papers, evidence, claims):
    """返回主题论断池：LLM 论断优先；无 sidecar 的论文用证据页（regex）补。"""
    pool = []
    llm_slugs = set()
    for c in claims:
        if theme in c['themes']:
            llm_slugs.add(c['slug'])
            pool.append({'id': c['id'], 'slug': c['slug'], 'text': c['claim'], 'quote': c['quote'],
                         'status': c['status'], 'evidence_type': c['evidence_type'],
                         'genes': c.get('genes', []), 'compounds': c.get('compounds', []),
                         'species': c.get('species', []), 'year': c.get('year', ''),
                         'created': c.get('created', ''), 'extraction': 'llm',
                         'level': c.get('level', 'fulltext')})
    for e in evidence:
        if theme not in e['themes'] or not e['claim'] or e['source'] in llm_slugs:
            continue
        if kb_scan.is_demonstrated(e):
            status = 'demonstrated'
        elif _OPEN.search(e['claim']):
            status = 'speculated'
        else:
            continue
        pool.append({'id': e['slug'], 'slug': e['source'] or e['slug'], 'text': e['claim'],
                     'quote': e['claim'], 'status': status,
                     'evidence_type': e['evidence_type'], 'genes': e['genes'],
                     'compounds': e['compounds'], 'species': e['species'],
                     'year': '', 'created': e['created'], 'extraction': e.get('extraction', 'regex'),
                     'level': e.get('evidence_level', 'fulltext')})
    return pool


def _ents(c):
    out = []
    for x in list(c['genes']) + list(c['compounds']):
        k = x.strip()
        if k.lower() not in _JUNK_ENT and k not in out:
            out.append(k)
    return out


_CLAUSE = re.compile(r';|,?\s+(?:indicating|suggesting|showing|demonstrating|revealing)\s+that\s+|\.\s+', re.I)


def _polarity(text):
    """作用方向：+ 促进 / - 抑制 / '' 无法判定。

    "Loss of X reduces Y; X promotes Y" 这类句子同时含两种动词，整句判定会落空；
    这里从最后一个分句往前找第一个方向明确的分句（结论通常在最后）。"""
    for clause in reversed([c for c in _CLAUSE.split(text or '') if c and c.strip()]):
        pos, neg = bool(_POS.search(clause)), bool(_NEG.search(clause))
        if pos != neg:
            return '+' if pos else '-'
    return ''


# ─────────────────────────── 规则法 ───────────────────────────
def rule_synthesis(pool, max_items=12):
    demo = [c for c in pool if c['status'] == 'demonstrated']
    pairs = defaultdict(list)                      # (a, b) -> [(polarity, claim)]
    for c in demo:
        ents = _ents(c)[:6]
        pol = _polarity(c['text'])
        for i in range(len(ents)):
            for j in range(i + 1, len(ents)):
                pairs[tuple(sorted((ents[i], ents[j]), key=str.lower))].append((pol, c))
    consensus, conflicts = [], []
    for (a, b), lst in pairs.items():
        by_pol = defaultdict(dict)
        for pol, c in lst:
            by_pol[pol].setdefault(c['slug'], c)
        for pol in ('+', '-'):
            if len(by_pol[pol]) >= 2:
                consensus.append({'statement': '%s 与 %s：%d 篇论文一致证明%s作用' % (
                    a, b, len(by_pol[pol]), '正向（促进/激活）' if pol == '+' else '负向（抑制/降低）'),
                    'claims': list(by_pol[pol].values()), 'n_papers': len(by_pol[pol])})
        if by_pol['+'] and by_pol['-'] and set(by_pol['+']) != set(by_pol['-']):
            conflicts.append({'statement': '%s 与 %s：作用方向不一致' % (a, b),
                              'side_a': list(by_pol['+'].values()), 'side_b': list(by_pol['-'].values()),
                              'note': '规则法按动词极性判定，可能是条件/组织/物种不同，需人工核对'})
    consensus.sort(key=lambda x: -x['n_papers'])
    # 单分子层面的共识：同一基因被 ≥3 篇论文以强证据证明
    gene_papers = defaultdict(dict)
    for c in demo:
        if c['evidence_type'] in ETYPE_ORDER[:3]:
            for g in c['genes']:
                if g.lower() not in _JUNK_ENT:
                    gene_papers[g].setdefault(c['slug'], c)
    for g, d in sorted(gene_papers.items(), key=lambda kv: -len(kv[1])):
        if len(d) >= 3 and len(consensus) < max_items:
            consensus.append({'statement': '%s 的功能有 %d 篇论文的因果级证据（遗传扰动/蛋白互作/DNA 结合）'
                              % (g, len(d)), 'claims': list(d.values()), 'n_papers': len(d)})
    open_q, seen = [], set()
    for c in pool:
        if c['status'] == 'speculated' or (c['status'] != 'cited' and _OPEN.search(c['quote'] or '')):
            if c['slug'] in seen:
                continue
            seen.add(c['slug'])
            open_q.append({'question': c['text'], 'claims': [c], 'why': '作者自述的推测/未解问题'})
    open_q.sort(key=lambda q: q['claims'][0].get('created', ''), reverse=True)
    return {'method': 'rule', 'summary': '', 'consensus': consensus[:max_items],
            'conflicts': conflicts[:max_items], 'open_questions': open_q[:max_items]}


# ─────────────────────────── LLM 法 ───────────────────────────
SYN_SCHEMA = {
    'type': 'object', 'additionalProperties': False,
    'required': ['summary', 'consensus', 'conflicts', 'open_questions'],
    'properties': {
        'summary': {'type': 'string'},
        'consensus': {'type': 'array', 'items': {
            'type': 'object', 'additionalProperties': False,
            'required': ['statement', 'claim_ids'],
            'properties': {'statement': {'type': 'string'},
                           'claim_ids': {'type': 'array', 'items': {'type': 'string'}}}}},
        'conflicts': {'type': 'array', 'items': {
            'type': 'object', 'additionalProperties': False,
            'required': ['statement', 'side_a_ids', 'side_b_ids', 'possible_reasons'],
            'properties': {'statement': {'type': 'string'},
                           'side_a_ids': {'type': 'array', 'items': {'type': 'string'}},
                           'side_b_ids': {'type': 'array', 'items': {'type': 'string'}},
                           'possible_reasons': {'type': 'string'}}}},
        'open_questions': {'type': 'array', 'items': {
            'type': 'object', 'additionalProperties': False,
            'required': ['question', 'why', 'claim_ids'],
            'properties': {'question': {'type': 'string'}, 'why': {'type': 'string'},
                           'claim_ids': {'type': 'array', 'items': {'type': 'string'}}}}},
    },
}

SYN_INSTRUCTIONS = """You synthesize the state of knowledge for one research theme in plant science, for a Chinese-speaking research group.

You receive numbered claims extracted from papers. Each has: id, paper, status (demonstrated = shown by that paper's own data; speculated = authors' hypothesis; cited = background), evidence type, text.

Write in Chinese (keep gene/compound/species names as written). Produce:
- summary: 3-5 sentences on what the field in this corpus is mainly doing and what is settled.
- consensus: statements supported by demonstrated claims from AT LEAST TWO DIFFERENT papers. Cite every supporting claim id. Do not count the same paper twice.
- conflicts: places where demonstrated claims from different papers disagree (opposite effects, incompatible mechanisms). Put each side's claim ids in side_a_ids / side_b_ids, and give possible_reasons (different species, tissue, condition, method) that the claims themselves suggest; say "未知" if nothing suggests a reason.
- open_questions: unresolved questions worth testing, grounded in speculated claims or in gaps between demonstrated claims. Cite the claim ids that motivate each question, and state why it is open.

Use only the claims given. Never cite an id that is not listed. Prefer fewer, well-supported items over many weak ones (at most 10 per list). If there is no real consensus or conflict, return an empty list."""


def _select_for_llm(pool, limit):
    def key(c):
        st = {'demonstrated': 0, 'speculated': 1, 'cited': 2}.get(c['status'], 3)
        et = ETYPE_ORDER.index(c['evidence_type']) if c['evidence_type'] in ETYPE_ORDER else 9
        return (st, et, -int((c.get('created') or '0').replace('-', '') or 0))
    per_paper = defaultdict(int)
    out = []
    for c in sorted(pool, key=key):
        if per_paper[c['slug']] >= 4:              # 单篇最多 4 条，避免一篇论文主导综述
            continue
        per_paper[c['slug']] += 1
        out.append(c)
        if len(out) >= limit:
            break
    return out


def validate_llm(data, pool):
    by_id = {c['id']: c for c in pool}
    dropped = 0

    def resolve(ids):
        return [by_id[i] for i in dict.fromkeys(ids or []) if i in by_id]

    res = {'method': 'llm', 'summary': (data.get('summary') or '').strip(),
           'consensus': [], 'conflicts': [], 'open_questions': []}
    for it in data.get('consensus') or []:
        cs = [c for c in resolve(it.get('claim_ids')) if c['status'] == 'demonstrated']
        if len({c['slug'] for c in cs}) < 2:
            dropped += 1
            continue
        res['consensus'].append({'statement': it['statement'], 'claims': cs,
                                 'n_papers': len({c['slug'] for c in cs})})
    for it in data.get('conflicts') or []:
        a, b = resolve(it.get('side_a_ids')), resolve(it.get('side_b_ids'))
        if not a or not b or {c['slug'] for c in a} == {c['slug'] for c in b}:
            dropped += 1
            continue
        res['conflicts'].append({'statement': it['statement'], 'side_a': a, 'side_b': b,
                                 'note': it.get('possible_reasons') or ''})
    for it in data.get('open_questions') or []:
        cs = resolve(it.get('claim_ids'))
        if not cs:
            dropped += 1
            continue
        res['open_questions'].append({'question': it['question'], 'why': it.get('why') or '',
                                      'claims': cs})
    res['dropped'] = dropped
    return res


def llm_synthesis(theme_title, pool, log=print):
    import llm_extract
    if not llm_extract.available('synthesis'):
        return None
    import lit_config
    chosen = _select_for_llm(pool, int(lit_config.llm('synthesis_max_claims')))
    if len({c['slug'] for c in chosen if c['status'] == 'demonstrated'}) < 2:
        return None
    lines = ['[%s] paper=%s status=%s type=%s :: %s' % (
        c['id'], c['slug'], c['status'], c['evidence_type'] or '-', c['text'][:400]) for c in chosen]
    user = 'Theme: %s\n\n<claims>\n%s\n</claims>' % (theme_title, '\n'.join(lines))
    h = hashlib.sha1(('syn-v1|%s|%s' % (lit_config.llm('model'), user)).encode()).hexdigest()
    cache = os.path.join(STATE_DIR, 'llm_cache', 'syn-' + h + '.json')
    data = None
    if os.path.exists(cache):
        try:
            data = json.load(open(cache, encoding='utf-8'))
        except ValueError:
            data = None
    if data is None:
        try:
            data, _model = llm_extract.call_json(SYN_INSTRUCTIONS, user, SYN_SCHEMA)
        except Exception as exc:
            log('  ⚠ LLM 综述失败，退回规则法: %s: %s' % (type(exc).__name__, str(exc)[:120]))
            return None
        os.makedirs(os.path.dirname(cache), exist_ok=True)
        with open(cache, 'w', encoding='utf-8') as fh:
            json.dump(data, fh, ensure_ascii=False)
    return validate_llm(data, chosen)


# ─────────────────────────── 渲染 ───────────────────────────
def _cite(c, quote_len=160):
    q = (c.get('quote') or '').strip()
    q = q if len(q) <= quote_len else q[:quote_len - 1] + '…'
    et = ETYPE_ZH.get(c['evidence_type'], c['evidence_type'] or '')
    tag = '%s·%s%s%s' % (STATUS_ZH.get(c['status'], c['status']), et,
                         '' if c.get('extraction') == 'llm' else '·正则',
                         '·摘要级' if c.get('level') == 'abstract' else '')
    return '[[%s]]（%s）“%s”' % (c['slug'], tag, q)


def render(theme, title, pool, syn):
    demo = sum(1 for c in pool if c['status'] == 'demonstrated')
    spec = sum(1 for c in pool if c['status'] == 'speculated')
    llm_n = sum(1 for c in pool if c.get('extraction') == 'llm')
    papers = len({c['slug'] for c in pool})
    abs_n = sum(1 for c in pool if c.get('level') == 'abstract')
    L = ['# 知识综述：%s（`%s`）' % (title, theme), '',
         '> 自动生成于 %s · 方法：%s · 论断池 %d 条（本文证明 %d / 作者推测 %d），来自 %d 篇论文，'
         '其中 LLM 结构化抽取 %d 条、正则证据 %d 条。每条结论附 [[来源论文]] 与原文引句；'
         '规则法的"共识/冲突"按分子对 + 动词极性判定，仅作线索，引用前请回原文核对。'
         % (datetime.now().strftime('%Y-%m-%d %H:%M'),
            'LLM 归纳 + 本地校验' if syn['method'] == 'llm' else '规则法（未调用 LLM）',
            len(pool), demo, spec, papers, llm_n, len(pool) - llm_n), '']
    if abs_n:
        L += ['> 其中 %d 条来自**仅有摘要**的论文（摘要级提炼，标"摘要级"）：可作线索，结论强度低于全文证据。' % abs_n, '']
    if syn.get('summary'):
        L += ['## 概况', '', syn['summary'], '']
    L += ['## 共识（≥2 篇论文独立证明）', '']
    if not syn['consensus']:
        L += ['（暂无满足条件的共识）', '']
    for i, it in enumerate(syn['consensus'], 1):
        only_abs = it['claims'] and all(c.get('level') == 'abstract' for c in it['claims'])
        L.append('%d. **%s**%s' % (i, it['statement'], '（⚠ 仅摘要级支持，待全文核实）' if only_abs else ''))
        for c in it['claims'][:6]:
            L.append('   - ' + _cite(c))
    L += ['', '## 冲突与不一致', '']
    if not syn['conflicts']:
        L += ['（未发现不同论文间的相反结论）', '']
    for i, it in enumerate(syn['conflicts'], 1):
        L.append('%d. **%s**' % (i, it['statement']))
        L += ['   - 一方：' + _cite(c) for c in it['side_a'][:4]]
        L += ['   - 另一方：' + _cite(c) for c in it['side_b'][:4]]
        if it.get('note'):
            L.append('   - 可能原因：' + it['note'])
    L += ['', '## 开放问题', '']
    if not syn['open_questions']:
        L += ['（论断池中没有作者自述的推测或未解问题）', '']
    for i, it in enumerate(syn['open_questions'], 1):
        L.append('%d. **%s**' % (i, it['question']))
        if it.get('why'):
            L.append('   - 依据：' + it['why'])
        for c in it['claims'][:4]:
            L.append('   - ' + _cite(c))
    if syn.get('dropped'):
        L += ['', '> 本地校验丢弃了 %d 条模型输出（引用不存在的论断、共识不足 2 篇论文或冲突双方同源）。'
              % syn['dropped']]
    return '\n'.join(L).rstrip() + '\n'


def main(argv=None):
    ap = argparse.ArgumentParser(description='主题级知识综述：共识 / 冲突 / 开放问题')
    ap.add_argument('--theme')
    ap.add_argument('--no-llm', action='store_true', help='只用规则法')
    ap.add_argument('--out', default=os.path.join(BASE, 'reports', 'synthesis'))
    a = ap.parse_args(argv)
    if a.no_llm:
        os.environ['KB_LLM'] = 'off'
    papers = kb_scan.scan_papers()
    evidence = kb_scan.scan_evidence()
    claims = kb_scan.scan_claims(papers)
    themes = [a.theme] if a.theme else kb_scan.theme_ids()
    os.makedirs(a.out, exist_ok=True)
    idx = ['# 知识综述索引', '', '| 主题 | 方法 | 论断 | 论文 | 共识 | 冲突 | 开放问题 |',
           '|---|---|---:|---:|---:|---:|---:|']
    for t in themes:
        title = kb_scan.theme_title(t)
        pool = build_pool(t, papers, evidence, claims)
        syn = (llm_synthesis(title, pool) if pool else None) or rule_synthesis(pool)
        with open(os.path.join(a.out, t + '.md'), 'w', encoding='utf-8', newline='\n') as fh:
            fh.write(render(t, title, pool, syn))
        idx.append('| [%s](%s.md) | %s | %d | %d | %d | %d | %d |' % (
            title, t, syn['method'], len(pool), len({c['slug'] for c in pool}),
            len(syn['consensus']), len(syn['conflicts']), len(syn['open_questions'])))
        print('  %s: %s 论断 %d → 共识 %d / 冲突 %d / 开放问题 %d' % (
            t, syn['method'], len(pool), len(syn['consensus']), len(syn['conflicts']),
            len(syn['open_questions'])))
    with open(os.path.join(a.out, 'index.md'), 'w', encoding='utf-8', newline='\n') as fh:
        fh.write('\n'.join(idx) + '\n')
    print('🧠 知识综述 → %s' % a.out)
    return 0


if __name__ == '__main__':
    sys.exit(main())

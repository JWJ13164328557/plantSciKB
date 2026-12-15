#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scope_gate.py — 入库内容判定的统一入口（期刊 / 植物 / 主题 / 研究对象）。

为什么要有它
------------
判定"这篇文献该不该进库"的规则分散在 5 个模块里，都是历次事故后补的关键词规则：
  journal      lit_config.journal_verdict    期刊放行名单
  plant        species_registry              标题摘要是否提到植物/物种
  theme_filter theme_filter                  期刊黑名单 + 非植物领域词
  topic        topic_gate                    是否属于八大主题
  purity       purity_gate                   研究对象是不是植物（而非人/动物）
这些模块本身保留（规则就是知识，不能拍脑袋删）；本模块做三件事：
  1. 固定顺序、统一返回格式 —— 所有导入通道只调 decide()；
  2. evaluate() 不短路地跑完每一层，给出每层各自的结论 —— 供评测；
  3. 让"规则改得对不对"可以用人工标注样本量化（tools/eval_gates.py），
     而不是继续"出一次事故补一条规则"。
"""
from dataclasses import dataclass, field

GATES = ('journal', 'plant', 'theme_filter', 'topic', 'purity')
BUCKET = {'journal': 'journal_reject', 'plant': 'not_plant',
          'theme_filter': 'theme_filter_reject', 'topic': 'topic_reject',
          'purity': 'purity_reject'}


def _try(mod, attr):
    try:
        return getattr(__import__(mod), attr)
    except Exception:
        return None


_theme_filter = _try('theme_filter', 'is_relevant_plant_paper')
_core_topic = _try('topic_gate', 'is_core_topic')
_purity = _try('purity_gate', 'classify')
_has_plant = _try('species_registry', 'has_plant_species')


@dataclass
class GateResult:
    gate: str
    ok: bool
    reason: str = ''
    suspect: bool = False
    extra: dict = field(default_factory=dict)


@dataclass
class Decision:
    ok: bool
    bucket: str = ''
    reason: str = ''
    suspect: bool = False
    journal_tier: str = ''
    results: list = field(default_factory=list)


def _journal(p):
    try:
        import lit_config
        ok, tier = lit_config.journal_verdict(p.get('journal') or '')
    except Exception:
        ok, tier = True, 'unchecked'
    return GateResult('journal', ok, '' if ok else (p.get('journal') or '(无期刊名)'), extra={'tier': tier})


def _plant(p):
    if _has_plant is None:
        return GateResult('plant', True, 'unavailable')
    ok = _has_plant((p.get('title') or '') + ' ' + (p.get('abstract') or ''))
    return GateResult('plant', ok, '' if ok else '无植物/物种词')


def _tf(p):
    if _theme_filter is None:
        return GateResult('theme_filter', True, 'unavailable')
    ok, why = _theme_filter(p.get('title') or '', p.get('abstract') or '', p.get('journal') or '')
    return GateResult('theme_filter', ok, '' if ok else why)


def _topic(p):
    if _core_topic is None:
        return GateResult('topic', True, 'unavailable')
    ok, why = _core_topic(p.get('title') or '', p.get('abstract') or '', p.get('journal') or '')
    return GateResult('topic', ok, '' if ok else why)


def _pur(p):
    if _purity is None:
        return GateResult('purity', True, 'unavailable')
    verdict, reasons = _purity(p.get('title') or '', p.get('abstract') or '',
                               p.get('journal') or '', p.get('doi'))
    if verdict == 'nonplant':
        return GateResult('purity', False, ','.join(reasons[:3]))
    if verdict == 'suspect' and 'insufficient-text' in reasons:
        return GateResult('purity', False, 'insufficient-text')   # 判定不了不能当 plant 放行
    return GateResult('purity', True, ','.join(reasons[:3]) if verdict == 'suspect' else '',
                      suspect=(verdict == 'suspect'))


_RUNNERS = {'journal': _journal, 'plant': _plant, 'theme_filter': _tf,
            'topic': _topic, 'purity': _pur}


def evaluate(p, check_journal=True):
    """不短路：返回每一层的 GateResult 列表（评测用）。"""
    return [_RUNNERS[g](p) for g in GATES if check_journal or g != 'journal']


def decide(p, check_journal=True, results=None):
    """按固定顺序短路判定，返回 Decision（导入用）。"""
    tier = ''
    done = []
    for g in GATES:
        if g == 'journal' and not check_journal:
            continue
        r = results[[x.gate for x in results].index(g)] if results else _RUNNERS[g](p)
        done.append(r)
        if g == 'journal':
            tier = r.extra.get('tier', '')
        if not r.ok:
            return Decision(False, BUCKET[g], r.reason, journal_tier=tier, results=done)
    suspect = any(r.suspect for r in done)
    reason = next((r.reason for r in done if r.suspect), '')
    return Decision(True, '', reason, suspect=suspect, journal_tier=tier, results=done)

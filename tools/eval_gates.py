# -*- coding: utf-8 -*-
"""入库闸门评测：用人工标注样本量化 scope_gate 的准确率，替代"出事故补规则"。

输入 CSV 列：title, abstract, journal, label（accept/reject），可选 doi, note。
输出：
  * 整体混淆矩阵、precision / recall / F1（正类 = accept）；
  * 逐层统计：每一层"误杀"（标注 accept 却被该层拒）与"拦截"（标注 reject 且被该层拒）次数；
  * 误判清单（Markdown），列出决定性的那一层和理由，供改规则时对照。

用法：
  python tools/eval_gates.py labels.csv
  python tools/eval_gates.py labels.csv --no-journal --md reports/gate_eval.md --json /tmp/r.json
  python tools/eval_gates.py labels.csv --min-f1 0.9      # 低于阈值退出码 1，可放进 CI

改了 theme_filter / topic_gate / purity_gate / species_registry / 期刊名单后跑一次，
前后对比 F1 和误杀数，就知道这次改动是净收益还是拆东墙补西墙。
"""
import os as _os, sys as _sys  # 路径自举
_SCRIPTS_DIR = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "scripts")
if _SCRIPTS_DIR not in _sys.path:
    _sys.path.insert(0, _SCRIPTS_DIR)
import argparse
import csv
import json
from collections import Counter

import scope_gate

POS = {'accept', 'yes', '1', 'true', 'in', 'relevant'}
NEG = {'reject', 'no', '0', 'false', 'out', 'irrelevant'}


def load_labels(path):
    rows = []
    with open(path, encoding='utf-8-sig', newline='') as fh:
        for i, r in enumerate(csv.DictReader(fh), 2):
            lab = (r.get('label') or '').strip().lower()
            if lab in POS:
                r['_y'] = True
            elif lab in NEG:
                r['_y'] = False
            else:
                print('跳过第 %d 行：label=%r 不是 accept/reject' % (i, lab), file=_sys.stderr)
                continue
            rows.append(r)
    return rows


def run(rows, check_journal=True):
    tp = fp = tn = fn = 0
    per_gate = {g: Counter() for g in scope_gate.GATES}
    errors = []
    for r in rows:
        p = {k: r.get(k) or '' for k in ('title', 'abstract', 'journal', 'doi')}
        res = scope_gate.evaluate(p, check_journal=check_journal)
        d = scope_gate.decide(p, check_journal=check_journal, results=res)
        for g in res:
            if not g.ok:
                per_gate[g.gate]['false_reject' if r['_y'] else 'caught'] += 1
            elif g.reason == 'unavailable':
                per_gate[g.gate]['unavailable'] += 1
        y = r['_y']
        if d.ok and y:
            tp += 1
        elif d.ok and not y:
            fp += 1
            errors.append(('FP', r, d))
        elif not d.ok and not y:
            tn += 1
        else:
            fn += 1
            errors.append(('FN', r, d))
    prec = tp / (tp + fp) if tp + fp else 0.0
    rec = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
    acc = (tp + tn) / len(rows) if rows else 0.0
    return {
        'n': len(rows), 'tp': tp, 'fp': fp, 'tn': tn, 'fn': fn,
        'precision': round(prec, 4), 'recall': round(rec, 4), 'f1': round(f1, 4),
        'accuracy': round(acc, 4),
        'per_gate': {g: dict(c) for g, c in per_gate.items()},
    }, errors


def to_markdown(m, errors, src):
    L = ['# 入库闸门评测', '', '样本：`%s`，共 %d 条（正类 = accept）' % (src, m['n']), '',
         '| 指标 | 值 |', '|---|---|']
    for k in ('precision', 'recall', 'f1', 'accuracy'):
        L.append('| %s | %.3f |' % (k, m[k]))
    L += ['', '混淆矩阵：TP=%d FP=%d TN=%d FN=%d' % (m['tp'], m['fp'], m['tn'], m['fn']), '',
          '## 逐层', '', '| 闸门 | 误杀（应收被拒） | 拦截（应拒被拒） | 不可用 |', '|---|---|---|---|']
    for g, c in m['per_gate'].items():
        L.append('| %s | %d | %d | %d |' % (g, c.get('false_reject', 0), c.get('caught', 0),
                                           c.get('unavailable', 0)))
    L += ['', '注：逐层统计不短路，一篇被多层同时拒绝会在每层各计一次。', '',
          '## 误判清单', '']
    if not errors:
        L.append('（无）')
    for kind, r, d in errors:
        why = '被 %s 拒：%s' % (d.bucket, d.reason) if not d.ok else '全部放行（应拒）'
        L.append('- **%s** %s — *%s*  \n  %s%s' % (
            kind, (r.get('title') or '')[:120], r.get('journal') or '?', why,
            ('；标注备注：' + r['note']) if r.get('note') else ''))
    return '\n'.join(L) + '\n'


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('labels')
    ap.add_argument('--no-journal', action='store_true', help='不评测期刊层（多源导入口径）')
    ap.add_argument('--md', help='误判清单 Markdown 输出路径')
    ap.add_argument('--json', help='指标 JSON 输出路径')
    ap.add_argument('--min-f1', type=float, default=None)
    a = ap.parse_args(argv)
    rows = load_labels(a.labels)
    if not rows:
        print('没有可用标注', file=_sys.stderr)
        return 2
    m, errors = run(rows, check_journal=not a.no_journal)
    print('n=%(n)d  P=%(precision).3f  R=%(recall).3f  F1=%(f1).3f  (TP=%(tp)d FP=%(fp)d TN=%(tn)d FN=%(fn)d)' % m)
    for g, c in m['per_gate'].items():
        print('  %-13s 误杀=%d 拦截=%d' % (g, c.get('false_reject', 0), c.get('caught', 0)))
    if a.md:
        _os.makedirs(_os.path.dirname(_os.path.abspath(a.md)), exist_ok=True)
        with open(a.md, 'w', encoding='utf-8') as fh:
            fh.write(to_markdown(m, errors, a.labels))
    if a.json:
        with open(a.json, 'w', encoding='utf-8') as fh:
            json.dump(m, fh, ensure_ascii=False, indent=2)
    if a.min_f1 is not None and m['f1'] < a.min_f1:
        return 1
    return 0


if __name__ == '__main__':
    _sys.exit(main())

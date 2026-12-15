# -*- coding: utf-8 -*-
"""从真实知识库抽样，生成待人工标注的 CSV（供 tools/eval_gates.py 使用）。

正例候选：concepts/ 下已入库文献页（随机抽）；
负例候选：被隔离/拒收的页面（_quarantine*/、_review/ 等目录，及 .pipeline_state/rejects*.jsonl）。
两类各抽 N 篇，打乱顺序，label 列留空 —— 标注者只看标题/摘要/期刊填 accept/reject，
不要看 source_bucket 列（那是闸门当时的结论，看了会把标注带偏）。

用法：
  python tools/sample_for_labeling.py --n 100 --out labels_todo.csv
"""
import os as _os, sys as _sys  # 路径自举
_SCRIPTS_DIR = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "scripts")
if _SCRIPTS_DIR not in _sys.path:
    _sys.path.insert(0, _SCRIPTS_DIR)
from kb_paths import BASE as _KB_BASE  # noqa: E402
import argparse
import csv
import glob
import json
import random
import re

FIELDS = ['title', 'abstract', 'journal', 'doi', 'label', 'note', 'source_bucket', 'path']


def _fm(text):
    m = re.match(r'^---\n(.*?)\n---\n', text, re.S)
    out = {}
    if m:
        for line in m.group(1).splitlines():
            k, _, v = line.partition(':')
            if v:
                out[k.strip()] = v.strip().strip('"\'')
    return out, text[m.end():] if m else text


def _abstract(body):
    m = re.search(r'##\s*(?:摘要|Abstract)\s*\n(.*?)(?:\n##\s|\Z)', body, re.S | re.I)
    return re.sub(r'\s+', ' ', m.group(1)).strip()[:3000] if m else ''


def _page_row(path, bucket):
    try:
        text = open(path, encoding='utf-8').read()
    except OSError:
        return None
    fm, body = _fm(text)
    if not fm.get('title'):
        return None
    return {'title': fm.get('title', ''), 'abstract': _abstract(body), 'journal': fm.get('journal', ''),
            'doi': fm.get('doi', ''), 'label': '', 'note': '', 'source_bucket': bucket,
            'path': _os.path.relpath(path, _KB_BASE)}


def collect(base):
    pos, neg = [], []
    for p in glob.glob(_os.path.join(base, 'concepts', '**', '*.md'), recursive=True):
        if '/_' in p.replace(base, ''):
            continue
        r = _page_row(p, 'accepted')
        if r and r['doi']:
            pos.append(r)
    for pat in ('_quarantine*', '_review', 'concepts/_quarantine*', 'concepts/_review'):
        for d in glob.glob(_os.path.join(base, pat)):
            for p in glob.glob(_os.path.join(d, '**', '*.md'), recursive=True):
                r = _page_row(p, 'quarantined:' + _os.path.basename(d))
                if r:
                    neg.append(r)
    for f in glob.glob(_os.path.join(base, '.pipeline_state', 'rejects*.jsonl')):
        for line in open(f, encoding='utf-8'):
            try:
                j = json.loads(line)
            except ValueError:
                continue
            neg.append({'title': j.get('title', ''), 'abstract': j.get('abstract', ''),
                        'journal': j.get('journal', ''), 'doi': j.get('doi', ''), 'label': '',
                        'note': '', 'source_bucket': 'rejected:' + j.get('bucket', ''), 'path': ''})
    return pos, neg


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--n', type=int, default=100, help='正/负候选各抽多少')
    ap.add_argument('--seed', type=int, default=42)
    ap.add_argument('--out', default='labels_todo.csv')
    a = ap.parse_args(argv)
    pos, neg = collect(_KB_BASE)
    rnd = random.Random(a.seed)
    rows = rnd.sample(pos, min(a.n, len(pos))) + rnd.sample(neg, min(a.n, len(neg)))
    rnd.shuffle(rows)
    with open(a.out, 'w', encoding='utf-8', newline='') as fh:
        w = csv.DictWriter(fh, FIELDS)
        w.writeheader()
        w.writerows(rows)
    print('已入库候选 %d / 拒收候选 %d → 抽样 %d 条写入 %s' % (len(pos), len(neg), len(rows), a.out))
    return 0


if __name__ == '__main__':
    _sys.exit(main())

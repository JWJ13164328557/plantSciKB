# -*- coding: utf-8 -*-
"""运行结果对比：两个日期（或两个知识库）的统计快照与检索漏斗。

数据来源（都是流水线自动落盘的）：
  reports/stats/history/summary-<date>.json   literature_stats 每日留档
  .pipeline_state/funnel/<date>.json          daily_update 漏斗

用法：
  python tools/compare_runs.py --dates 2026-12-01 2026-12-13           # 同一库两个日期
  python tools/compare_runs.py --bases /kb/old /kb/new                 # 两个库（如优化前后各跑一份）
  python tools/compare_runs.py --funnel-days 14                       # 最近 14 天漏斗趋势
"""
import os as _os, sys as _sys  # 路径自举
_SCRIPTS_DIR = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "scripts")
if _SCRIPTS_DIR not in _sys.path:
    _sys.path.insert(0, _SCRIPTS_DIR)
from kb_paths import BASE as _KB_BASE  # noqa: E402
import argparse
import glob
import json


def _load(path):
    try:
        with open(path, encoding='utf-8') as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def summary_at(base, date=None):
    if date:
        return _load(_os.path.join(base, 'reports', 'stats', 'history', 'summary-%s.json' % date))
    return _load(_os.path.join(base, 'reports', 'stats', 'summary.json'))


def diff_summaries(a, b, la, lb):
    L = ['## 总量', '', '| 指标 | %s | %s | 变化 |' % (la, lb), '|---|---:|---:|---:|']
    for k in sorted(set(a['totals']) | set(b['totals'])):
        x, y = a['totals'].get(k, 0), b['totals'].get(k, 0)
        L.append('| %s | %s | %s | %+d |' % (k, x, y, (y or 0) - (x or 0)))
    L += ['', '## 主题', '', '| 主题 | 论文 %s | 论文 %s | 变化 | 证据变化 |' % (la, lb), '|---|---:|---:|---:|---:|']
    ta = {t['theme']: t for t in a.get('themes', [])}
    for t in b.get('themes', []):
        o = ta.get(t['theme'], {})
        L.append('| %s | %d | %d | %+d | %+d |' % (t['title'], o.get('papers', 0), t['papers'],
                                                 t['papers'] - o.get('papers', 0),
                                                 t.get('evidence', 0) - o.get('evidence', 0)))
    ja = {j['journal'] if isinstance(j, dict) else j[0]: (j['papers'] if isinstance(j, dict) else j[1])
          for j in a.get('journal_top', [])}
    jb = {j['journal'] if isinstance(j, dict) else j[0]: (j['papers'] if isinstance(j, dict) else j[1])
          for j in b.get('journal_top', [])}
    moved = sorted(set(ja) | set(jb), key=lambda j: -abs(jb.get(j, 0) - ja.get(j, 0)))[:10]
    L += ['', '## 期刊变化最大的 10 个', '', '| 期刊 | %s | %s |' % (la, lb), '|---|---:|---:|']
    L += ['| %s | %d | %d |' % (j, ja.get(j, 0), jb.get(j, 0)) for j in moved]
    return L


def funnel_trend(base, days):
    files = sorted(glob.glob(_os.path.join(base, '.pipeline_state', 'funnel', '*.json')))[-days:]
    if not files:
        return ['（没有漏斗记录：daily_update 运行后才会生成 .pipeline_state/funnel/）']
    keys = ['retrieved', 'dup_existing', 'journal_reject', 'not_plant', 'theme_filter_reject',
            'topic_reject', 'purity_reject', 'fetch_failed', 'cap_unprocessed', 'passed']
    L = ['| 日期 | ' + ' | '.join(keys) + ' |', '|---' * (len(keys) + 1) + '|']
    for f in files:
        d = _load(f) or {}
        L.append('| %s | %s |' % (_os.path.basename(f)[:-5], ' | '.join(str(d.get(k, '')) for k in keys)))
    return L


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--dates', nargs=2, metavar=('OLD', 'NEW'))
    ap.add_argument('--bases', nargs=2, metavar=('OLD_KB', 'NEW_KB'))
    ap.add_argument('--funnel-days', type=int, default=14)
    ap.add_argument('--out', help='Markdown 输出路径')
    a = ap.parse_args(argv)
    L = ['# 运行对比', '']
    if a.bases:
        sa, sb = summary_at(a.bases[0]), summary_at(a.bases[1])
        la, lb = 'A', 'B'
        L += ['A = `%s`，B = `%s`' % tuple(a.bases), '']
    elif a.dates:
        sa, sb = summary_at(_KB_BASE, a.dates[0]), summary_at(_KB_BASE, a.dates[1])
        la, lb = a.dates
    else:
        sa = sb = None
    if a.bases or a.dates:
        if not sa or not sb:
            print('缺少统计快照（先运行 literature_stats.py；按日期对比需要 reports/stats/history/）',
                  file=_sys.stderr)
            return 2
        L += diff_summaries(sa, sb, la, lb)
    L += ['', '## 检索漏斗（%s）' % (a.bases[1] if a.bases else _KB_BASE), '']
    L += funnel_trend(a.bases[1] if a.bases else _KB_BASE, a.funnel_days)
    text = '\n'.join(L) + '\n'
    if a.out:
        with open(a.out, 'w', encoding='utf-8') as fh:
            fh.write(text)
    print(text)
    return 0


if __name__ == '__main__':
    _sys.exit(main())

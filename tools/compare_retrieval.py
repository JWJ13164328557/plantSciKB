# -*- coding: utf-8 -*-
"""检索口径对比（只读，不入库）：同一组主题检索式在不同日期口径下各返回多少、重叠多少。

用来在真实网络上验证"edat 替代 pdat"这类改动：
  * only_edat  —— 新口径多找到的（通常是提前在线、出版日期在未来/只有年月的文章）
  * only_pdat  —— 旧口径找到而新口径漏掉的（应接近 0；不为 0 时逐条看 PMID）
也可对比两种检索式（--channel pubmed vs journal）。

用法：
  python tools/compare_retrieval.py --days 7
  python tools/compare_retrieval.py --days 30 --topics single-cell,hormone --show 5 --json /tmp/cmp.json
"""
import os as _os, sys as _sys  # 路径自举
_SCRIPTS_DIR = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "scripts")
if _SCRIPTS_DIR not in _sys.path:
    _sys.path.insert(0, _SCRIPTS_DIR)
import argparse
import json

import pubmed_client


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--days', type=int, default=7)
    ap.add_argument('--a', default='edat', help='口径 A（edat/pdat/mdat）')
    ap.add_argument('--b', default='pdat', help='口径 B')
    ap.add_argument('--topics', help='逗号分隔的 topic id，默认全部 pubmed 通道主题')
    ap.add_argument('--retmax', type=int, default=500)
    ap.add_argument('--show', type=int, default=3, help='每个主题展示多少个差异 PMID')
    ap.add_argument('--json')
    a = ap.parse_args(argv)
    import daily_update
    queries = daily_update.build_queries('pubmed')
    if a.topics:
        want = set(a.topics.split(','))
        queries = [q for q in queries if q[0] in want]
    rows, tot = [], {'a': set(), 'b': set()}
    print('%-22s %6s %6s %6s %6s %6s' % ('topic', a.a, a.b, 'both', 'onlyA', 'onlyB'))
    for tid, q in queries:
        try:
            A = set(pubmed_client.esearch(q, days=a.days, retmax=a.retmax, date_field=a.a))
            B = set(pubmed_client.esearch(q, days=a.days, retmax=a.retmax, date_field=a.b))
        except pubmed_client.PubMedError as exc:
            print('%-22s 失败: %s' % (tid, str(exc)[:80]))
            continue
        tot['a'] |= A
        tot['b'] |= B
        r = {'topic': tid, 'a': len(A), 'b': len(B), 'both': len(A & B),
             'only_a': sorted(A - B), 'only_b': sorted(B - A),
             'capped': len(A) >= a.retmax or len(B) >= a.retmax}
        rows.append(r)
        print('%-22s %6d %6d %6d %6d %6d%s' % (tid, r['a'], r['b'], r['both'], len(r['only_a']),
                                               len(r['only_b']), '  (触顶，加大 --retmax)' if r['capped'] else ''))
        if a.show and (r['only_a'] or r['only_b']):
            print('    onlyA: %s | onlyB: %s' % (','.join(r['only_a'][:a.show]), ','.join(r['only_b'][:a.show])))
    A, B = tot['a'], tot['b']
    print('\n去重合计：%s=%d %s=%d 共同=%d 仅%s=%d 仅%s=%d' % (a.a, len(A), a.b, len(B), len(A & B),
                                                     a.a, len(A - B), a.b, len(B - A)))
    if a.json:
        with open(a.json, 'w', encoding='utf-8') as fh:
            json.dump({'days': a.days, 'a': a.a, 'b': a.b, 'topics': rows}, fh, indent=1)
    return 0


if __name__ == '__main__':
    _sys.exit(main())

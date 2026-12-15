# -*- coding: utf-8 -*-
"""用 NLM Catalog 校验 config/search.yaml 的核心期刊名，解析 ISSN 与 MEDLINE 缩写。

为什么
------
期刊定向通道用 "期刊名"[Journal] 检索；名称与 NLM 目录不一致时 PubMed **静默返回 0 条**，
不会报错（例如写成 "Plant Cell" 与 "The Plant cell"、期刊改名、带副标题）。
本工具逐个期刊查 NLM Catalog（E-utilities db=nlmcatalog，限定 ncbijournals），给出：
  ok         唯一匹配：记录 NLM ID、MedlineTA、印刷/电子 ISSN
  ambiguous  多个候选：列出候选，需人工在 config 里写明 {name, issn}
  not_found  NLM 无此刊（可能不被 PubMed 收录，或名称写错）

--write 时把结果写入 config/journal_issn.json；journal_focus_search 之后对 status=ok 的期刊
改用 "ISSN"[is] 检索（精确、不受改名/缩写影响）。

用法：
  python tools/validate_journals.py                 # 只报告（core 名单）
  python tools/validate_journals.py --allow         # 连 allow 名单一起查
  python tools/validate_journals.py --write         # 写入 ISSN 缓存
需要能访问 eutils.ncbi.nlm.nih.gov；建议设置 NCBI_API_KEY、KB_CONTACT_EMAIL。
"""
import os as _os, sys as _sys  # 路径自举
_SCRIPTS_DIR = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "scripts")
if _SCRIPTS_DIR not in _sys.path:
    _sys.path.insert(0, _SCRIPTS_DIR)
import argparse
import json
import re
from datetime import datetime

import lit_config
import pubmed_client


def _norm(s):
    return lit_config._norm_journal(s)


def _issns(rec):
    out = {}
    for it in rec.get('issnlist') or []:
        issn = (it.get('issn') or '').strip()
        kind = (it.get('issntype') or '').strip().lower() or 'issn'
        if re.match(r'^\d{4}-\d{3}[\dXx]$', issn):
            out.setdefault(kind, issn.upper())
    return out


def _titles(rec):
    t = [x.get('title', '') for x in rec.get('titlemainlist') or []]
    t += [x.get('title', '') for x in rec.get('titleotherlist') or []]
    return [re.sub(r'\s*\.$', '', x).strip() for x in t if x]


def lookup(name):
    """返回 {'status', 'issn', 'issns', 'medline_ta', 'nlm_id', 'title', 'candidates'}。"""
    term = '"%s"[Title] AND ncbijournals[filter]' % name.replace('"', '')
    js = json.loads(pubmed_client.call('esearch.fcgi', {'db': 'nlmcatalog', 'term': term,
                                                        'retmode': 'json', 'retmax': 20}))
    ids = js.get('esearchresult', {}).get('idlist') or []
    if not ids:
        return {'status': 'not_found', 'candidates': []}
    sm = json.loads(pubmed_client.call('esummary.fcgi', {'db': 'nlmcatalog', 'id': ','.join(ids),
                                                         'retmode': 'json'}))
    res = sm.get('result', {})
    cands = []
    for uid in res.get('uids') or ids:
        rec = res.get(uid) or {}
        titles = _titles(rec)
        cands.append({'nlm_id': rec.get('nlmuniqueid') or uid, 'title': titles[0] if titles else '',
                      'titles': titles, 'medline_ta': rec.get('medlineta') or '',
                      'issns': _issns(rec)})
    want = _norm(name)
    exact = [c for c in cands if any(_norm(t) == want for t in c['titles']) or _norm(c['medline_ta']) == want]
    pick = exact if exact else (cands if len(cands) == 1 else [])
    if len(pick) == 1:
        c = pick[0]
        issn = c['issns'].get('print') or c['issns'].get('electronic') or next(iter(c['issns'].values()), '')
        return dict(c, status='ok' if issn else 'no_issn', issn=issn, candidates=[])
    return {'status': 'ambiguous', 'candidates': [
        {k: c[k] for k in ('nlm_id', 'title', 'medline_ta', 'issns')} for c in (exact or cands)[:6]]}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--allow', action='store_true', help='同时校验 allow 名单')
    ap.add_argument('--write', action='store_true', help='写入 config/journal_issn.json')
    ap.add_argument('--limit', type=int, default=0)
    a = ap.parse_args(argv)
    names = lit_config.core_journals() + (lit_config.allow_journals() if a.allow else [])
    names = list(dict.fromkeys(names))[:a.limit or None]
    out, counts = {}, {}
    for i, n in enumerate(names, 1):
        try:
            r = lookup(n)
        except pubmed_client.PubMedError as exc:
            r = {'status': 'error', 'error': str(exc)[:200]}
        out[n] = r
        counts[r['status']] = counts.get(r['status'], 0) + 1
        flag = {'ok': '✓', 'ambiguous': '?', 'not_found': '✗', 'no_issn': '·', 'error': '!'}[r['status']]
        extra = ('%s  TA=%s' % (r.get('issn', ''), r.get('medline_ta', ''))) if r['status'] == 'ok' else \
            '; '.join('%s (%s)' % (c['title'][:50], ','.join(c['issns'].values()))
                      for c in r.get('candidates', [])[:3])
        print('%3d %s %-45s %s' % (i, flag, n[:45], extra))
    print('\n汇总：' + '，'.join('%s=%d' % kv for kv in sorted(counts.items())))
    if a.write:
        path = _os.path.join(_os.path.dirname(lit_config.config_path()), lit_config.ISSN_CACHE_NAME)
        with open(path, 'w', encoding='utf-8') as fh:
            json.dump({'generated': datetime.now().strftime('%Y-%m-%d'), 'source': 'NLM Catalog',
                       'journals': out}, fh, ensure_ascii=False, indent=1)
        print('已写入 %s（status=ok 的期刊此后用 ISSN 检索）' % path)
    return 1 if counts.get('error') else 0


if __name__ == '__main__':
    _sys.exit(main())

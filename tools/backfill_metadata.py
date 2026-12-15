# -*- coding: utf-8 -*-
"""回填论文页的期刊名与出版年份（缺失 / 不合理时），来源 PubMed（有 PMID）或 Crossref（只有 DOI）。

背景（2026-12-13 在真实库上跑统计）：论文 7785 篇中期刊未知 3041 篇（39%），
激素主题"最新年份 = 2031"。这两项都只影响统计与梳理的分组，但比例太高会让报表失真。

判定需要回填的页面：
  * journal 缺失（frontmatter 与正文 **期刊** 行都没有）；
  * year 缺失，或不合理：早于 1900、晚于"今年 + 1"（在线优先文章最多跨一年）。
只改 frontmatter 的 journal / year（统计与梳理只读这两个键），并加 metadata_backfill 记录来源与日期；
正文不动。来源值也不合理（如 Crossref 也给出 2031）时不写，列入报告人工核对。

用法：
  python tools/backfill_metadata.py                     # 预演：只出报告（默认）
  python tools/backfill_metadata.py --limit 200         # 先小批量看效果
  python tools/backfill_metadata.py --apply             # 写入（先把将改动的页面打包备份到 _review/backup/）
  python tools/backfill_metadata.py --only year         # 只处理年份；--only journal 只处理期刊
报告：_review/metadata_backfill_<日期>.tsv（slug, 字段, 旧值, 新值, 来源, 状态）
需要访问 eutils.ncbi.nlm.nih.gov 与 api.crossref.org；建议设置 KB_CONTACT_EMAIL、NCBI_API_KEY。
"""
import os as _os, sys as _sys  # 路径自举
_SCRIPTS_DIR = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "scripts")
if _SCRIPTS_DIR not in _sys.path:
    _sys.path.insert(0, _SCRIPTS_DIR)
from kb_paths import BASE as _KB_BASE  # noqa: E402
import argparse
import json
import re
import tarfile
import time
from datetime import datetime

import frontmatter as fmx
import kb_scan
import lit_config
import pubmed_client
from text_utils import yaml_str

THIS_YEAR = datetime.now().year
CROSSREF_GAP = float(_os.environ.get('KB_CROSSREF_GAP', '0.1'))


def year_ok(y):
    return bool(re.fullmatch(r'\d{4}', str(y or ''))) and 1900 <= int(y) <= THIS_YEAR + 1


def needs(p, only=None):
    """返回该页需要回填的字段列表。p 来自 kb_scan.parse_paper（含 raw 年份 year_raw）。"""
    out = []
    if only in (None, 'journal') and not p['journal']:
        out.append('journal')
    if only in (None, 'year') and not year_ok(p.get('year_raw') or p['year']):
        out.append('year')
    return out


# ─────────────────────────── 来源 ───────────────────────────
def from_pubmed(pmids):
    """PMID → {'journal', 'year'}（批量 efetch）。"""
    out = {}
    for rec in pubmed_client.efetch(list(pmids)):
        out[str(rec.get('pmid'))] = {'journal': rec.get('journal') or '', 'year': str(rec.get('year') or '')}
    return out


def _crossref_get(doi):
    """单个 DOI 的 Crossref 记录（测试中可替换）。"""
    import requests
    from urllib.parse import quote
    mail = lit_config.contact_email()
    url = 'https://api.crossref.org/works/' + quote(doi, safe='/')
    r = requests.get(url, params={'mailto': mail} if mail else None, timeout=20,
                     headers={'User-Agent': lit_config.user_agent()})
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json().get('message') or {}


def from_crossref(doi):
    item = _crossref_get(doi)
    if not item:
        return None
    journal = (item.get('container-title') or [''])[0]
    year = ''
    for key in ('published-print', 'published-online', 'issued', 'created'):
        parts = (item.get(key) or {}).get('date-parts') or [[None]]
        if parts and parts[0] and parts[0][0]:
            year = str(parts[0][0])
            break
    return {'journal': journal, 'year': year}


# ─────────────────────────── 写入 ───────────────────────────
def apply_fields(path, changes, source, today):
    text = open(path, encoding='utf-8').read()
    fm, body = fmx.split(text)
    if not fm:
        return False
    for field, value in changes.items():
        fm = fmx.set_field(fm, field, yaml_str(value) if field == 'journal' else '"%s"' % value)
    fm = fmx.set_field(fm, 'metadata_backfill', '"%s %s: %s"' % (today, source, ','.join(sorted(changes))))
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8', newline='\n') as fh:
        fh.write('---' + fm + body)
    _os.replace(tmp, path)
    return True


def backup(paths, today):
    d = _os.path.join(_KB_BASE, '_review', 'backup')
    _os.makedirs(d, exist_ok=True)
    out = _os.path.join(d, 'metadata_backfill_%s_%s.tar.gz' % (today, time.strftime('%H%M%S')))
    with tarfile.open(out, 'w:gz') as tf:
        for p in paths:
            tf.add(p, arcname=_os.path.relpath(p, _KB_BASE))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--apply', action='store_true', help='写入（默认只预演）')
    ap.add_argument('--only', choices=('journal', 'year'))
    ap.add_argument('--limit', type=int, default=0, help='最多处理多少页（0=全部）')
    ap.add_argument('--no-crossref', action='store_true', help='只用 PubMed（无 PMID 的页跳过）')
    ap.add_argument('--report')
    a = ap.parse_args(argv)
    today = datetime.now().strftime('%Y-%m-%d')

    todo = []
    for p in kb_scan.scan_papers(include_excluded=True):
        f = needs(p, a.only)
        if f:
            todo.append((p, f))
    if a.limit:
        todo = todo[:a.limit]
    print('需回填：%d 页（期刊 %d / 年份 %d）' % (
        len(todo), sum('journal' in f for _, f in todo), sum('year' in f for _, f in todo)))

    pm = {}
    with_pmid = [p['pmid'] for p, _ in todo if p['pmid']]
    for i in range(0, len(with_pmid), 200):
        try:
            pm.update(from_pubmed(with_pmid[i:i + 200]))
        except pubmed_client.PubMedError as exc:
            print('  ⚠ PubMed 批次失败: %s' % str(exc)[:100])

    rows, writes = [], []
    stats = {'filled': 0, 'implausible_source': 0, 'not_found': 0, 'error': 0}
    for k, (p, fields) in enumerate(todo, 1):
        if k % 200 == 0:
            print('  进度 %d/%d' % (k, len(todo)), flush=True)
        src, rec = '', None
        if p['pmid'] and p['pmid'] in pm:
            src, rec = 'pubmed', pm[p['pmid']]
        if (rec is None or any(not rec.get(f) for f in fields)) and p['doi'] and not a.no_crossref:
            time.sleep(CROSSREF_GAP)              # 礼貌限速（Crossref 公共池）
            try:
                cr = from_crossref(p['doi'])
            except Exception as exc:          # 网络/限流：记一笔，继续
                cr = None
                stats['error'] += 1
                rows.append((p['slug'], ','.join(fields), '', '', 'crossref', 'error: %s' % str(exc)[:60]))
            if cr:
                rec = {k: (rec or {}).get(k) or cr.get(k) for k in ('journal', 'year')}
                src = src + '+crossref' if src else 'crossref'
        changes = {}
        for f in fields:
            old = p.get('year_raw') or p['year'] if f == 'year' else p['journal']
            new = (rec or {}).get(f, '')
            if not new:
                stats['not_found'] += 1
                rows.append((p['slug'], f, old, '', src or '-', 'not_found'))
            elif f == 'year' and not year_ok(new):
                stats['implausible_source'] += 1
                rows.append((p['slug'], f, old, new, src, 'source_implausible'))
            else:
                changes[f] = new
                rows.append((p['slug'], f, old, new, src, 'apply' if a.apply else 'dry-run'))
        if changes:
            stats['filled'] += len(changes)
            writes.append((p['path'], changes, src))

    if a.apply and writes:
        print('备份 → %s' % backup([w[0] for w in writes], today))
        for path, changes, src in writes:
            apply_fields(path, changes, src, today)
    rep = a.report or _os.path.join(_KB_BASE, '_review', 'metadata_backfill_%s.tsv' % today)
    _os.makedirs(_os.path.dirname(rep), exist_ok=True)
    with open(rep, 'w', encoding='utf-8') as fh:
        fh.write('slug\tfield\told\tnew\tsource\tstatus\n')
        for r in rows:
            fh.write('\t'.join(str(x).replace('\t', ' ') for x in r) + '\n')
    print('%s：可回填 %d 个字段（涉及 %d 页）；来源也不合理 %d；查不到 %d；请求失败 %d → %s' % (
        '已写入' if a.apply else '预演', stats['filled'], len(writes), stats['implausible_source'],
        stats['not_found'], stats['error'], rep))
    if not a.apply and writes:
        print('确认报告无误后加 --apply 写入（会先备份）。')
    print(json.dumps(stats))
    return 0


if __name__ == '__main__':
    _sys.exit(main())

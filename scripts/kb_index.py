#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""kb_index.py — 知识库解析结果的 SQLite 缓存（增量，按文件 mtime/size 失效）。

为什么
------
统计/梳理/综述每次都要把 concepts/ 与 evidence/ 下上万个 Markdown 重新解析一遍；
在 WSL 的 9p 挂载（/mnt/g/...）上这一步就要数分钟。这里把 kb_scan 的解析结果按
(路径, mtime_ns, size) 缓存进 $KB_BASE/.pipeline_state/kb.sqlite：未变的文件直接读缓存，
变了才重新解析；已删除的文件自动出库。Markdown 仍是唯一事实来源，缓存坏了删掉即可重建。

附带的好处是可以直接用 SQL 查询知识库（json_extract）：
  python3 scripts/kb_index.py --sync
  python3 scripts/kb_index.py --sql "SELECT journal, COUNT(*) n FROM papers GROUP BY journal ORDER BY n DESC LIMIT 10"
  python3 scripts/kb_index.py --sql "SELECT evidence_type, claim_status, COUNT(*) FROM evidence GROUP BY 1,2"

关闭：环境变量 KB_INDEX=off（kb_scan 退回逐文件解析）。
"""
import argparse
import json
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from kb_paths import STATE_DIR

DB_PATH = os.path.join(STATE_DIR, 'kb.sqlite')
SCHEMA_VERSION = '4'

_VIEWS = {
    'papers': ("SELECT path, json_extract(data,'$.slug') slug, json_extract(data,'$.title') title, "
               "json_extract(data,'$.journal') journal, json_extract(data,'$.year') year, "
               "json_extract(data,'$.doi') doi, json_extract(data,'$.pmid') pmid, "
               "json_extract(data,'$.created') created, json_extract(data,'$.themes') themes, "
               "json_extract(data,'$.scope_status') scope_status, json_extract(data,'$.curated') curated "
               "FROM parsed WHERE kind='paper' AND data != 'null'"),
    'evidence': ("SELECT path, json_extract(data,'$.slug') slug, json_extract(data,'$.source') source, "
                 "json_extract(data,'$.evidence_type') evidence_type, "
                 "json_extract(data,'$.claim_status') claim_status, "
                 "json_extract(data,'$.extraction') extraction, json_extract(data,'$.themes') themes, "
                 "json_extract(data,'$.genes') genes, json_extract(data,'$.claim') claim "
                 "FROM parsed WHERE kind='evidence' AND data != 'null'"),
}


def enabled():
    return os.environ.get('KB_INDEX', '').lower() not in ('0', 'off', 'false', 'no')


def connect(path=DB_PATH):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path, timeout=30)
    con.execute('CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)')
    row = con.execute("SELECT v FROM meta WHERE k='schema'").fetchone()
    if not row or row[0] != SCHEMA_VERSION:
        con.execute('DROP TABLE IF EXISTS parsed')
        con.execute("INSERT OR REPLACE INTO meta VALUES ('schema', ?)", (SCHEMA_VERSION,))
    con.execute('CREATE TABLE IF NOT EXISTS parsed (kind TEXT, path TEXT, mtime_ns INTEGER, '
                'size INTEGER, data TEXT, PRIMARY KEY (kind, path))')
    for name, sql in _VIEWS.items():
        con.execute('CREATE VIEW IF NOT EXISTS %s AS %s' % (name, sql))
    con.commit()
    return con


def cached_parse(kind, paths, parser, path=DB_PATH):
    """对 paths 逐个返回 parser(path) 的结果；未变化的文件读缓存。返回 (records, n_parsed)。"""
    con = connect(path)
    try:
        have = {p: (m, s, d) for p, m, s, d in
                con.execute('SELECT path, mtime_ns, size, data FROM parsed WHERE kind=?', (kind,))}
        out, upd, n_parsed = [], [], 0
        for p in paths:
            try:
                st = os.stat(p)
            except OSError:
                continue
            c = have.get(p)
            if c and c[0] == st.st_mtime_ns and c[1] == st.st_size:
                rec = json.loads(c[2])
            else:
                rec = parser(p)
                n_parsed += 1
                upd.append((kind, p, st.st_mtime_ns, st.st_size, json.dumps(rec, ensure_ascii=False)))
            if rec is not None:
                out.append(rec)
        gone = set(have) - set(paths)
        con.executemany('INSERT OR REPLACE INTO parsed VALUES (?,?,?,?,?)', upd)
        con.executemany('DELETE FROM parsed WHERE kind=? AND path=?', [(kind, g) for g in gone])
        con.commit()
        return out, n_parsed
    finally:
        con.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description='知识库 SQLite 缓存')
    ap.add_argument('--sync', action='store_true', help='增量同步论文与证据')
    ap.add_argument('--rebuild', action='store_true', help='删除缓存后全量重建')
    ap.add_argument('--sql', help='执行只读 SQL（视图：papers, evidence；原表：parsed）')
    a = ap.parse_args(argv)
    if a.rebuild and os.path.exists(DB_PATH):
        os.remove(DB_PATH)
    if a.sync or a.rebuild:
        import kb_scan
        os.environ['KB_INDEX'] = 'on'
        ps = kb_scan.scan_papers(include_excluded=True)
        es = kb_scan.scan_evidence()
        print('论文 %d、证据 %d（本次重新解析 论文 %d / 证据 %d）→ %s'
              % (len(ps), len(es), kb_scan.LAST_PARSED.get('paper', 0),
                 kb_scan.LAST_PARSED.get('evidence', 0), DB_PATH))
    if a.sql:
        con = sqlite3.connect('file:%s?mode=ro' % DB_PATH, uri=True)
        cur = con.execute(a.sql)
        cols = [d[0] for d in cur.description or []]
        print('\t'.join(cols))
        for row in cur:
            print('\t'.join('' if v is None else str(v) for v in row))
    return 0


if __name__ == '__main__':
    sys.exit(main())

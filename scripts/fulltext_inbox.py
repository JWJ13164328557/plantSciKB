#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fulltext_inbox.py — 手动/机构下载的 PDF 投放目录 → 按 DOI 自动匹配入库
=========================================================================
适用场景：开放获取通道拿不到、但你能通过学校图书馆/机构订阅/作者赠阅
合法下载的论文。把 PDF 丢进投放目录，下次运行自动识别是哪篇、改名入库、
并触发深度提炼。文件名随意（出版商默认名、Zotero 存储名都可以）。

投放目录：
  * <KB>/raw/papers/inbox/                 —— 库内目录：入库后**移动**到 inbox/_ingested/
  * KB_FULLTEXT_INBOX=dir1;dir2（或 : 分隔）—— 外部目录（如 Zotero storage）：只**复制**，
    不改动原文件；已处理的文件按内容哈希记账，不重复处理。

匹配顺序（命中即停）：
  1) 文件名里的 DOI（10.xxxx/yyy，'/' 可写成 '_' 或 '%2F'）
  2) PDF 前 3 页文字中出现的、且在知识库里存在的 DOI
  3) PDF 首页文字包含知识库某篇论文的完整标题（规范化后比较，标题 ≥ 25 字符）
匹配不上的文件留在原处，列入 _review/inbox_unmatched.tsv，可改名为 <DOI>.pdf 后重试。

用法：
    python fulltext_inbox.py                 # 处理
    python fulltext_inbox.py --dry-run       # 只报告匹配结果
    python fulltext_inbox.py --emit-new new_dois.txt
"""
import argparse
import hashlib
import io
import os
import re
import shutil
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from kb_paths import BASE, RAW_DIR  # noqa: E402
import fulltext_locate as fl  # noqa: E402

INBOX_DIR = os.path.join(RAW_DIR, 'papers', 'inbox')
STATE_PATH = os.path.join(fl.MAPS_DIR, 'inbox_seen.tsv')
UNMATCHED_PATH = os.path.join(BASE, '_review', 'inbox_unmatched.tsv')
MIN_BYTES = 10000
_DOI_RE = re.compile(r'10\.\d{4,9}/[^\s"<>]+', re.I)


def inbox_dirs():
    out = [(INBOX_DIR, True)]
    env = os.environ.get('KB_FULLTEXT_INBOX', '').strip()
    if env:
        for part in re.split(r'[;%s]' % re.escape(os.pathsep), env):
            part = part.strip()
            if part:
                out.append((os.path.abspath(os.path.expanduser(part)), False))
    return out


def iter_pdfs(root):
    if not os.path.isdir(root):
        return
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if not d.startswith(('_', '.'))]
        for fn in sorted(fns):
            if fn.lower().endswith('.pdf') and not fn.startswith('.'):
                yield os.path.join(dp, fn)


def _clean_doi(s):
    s = s.rstrip('.,;:)]}>\'"')
    s = re.sub(r'(?i)\.pdf$', '', s)
    return s


def doi_candidates(name):
    """文件名 → 候选 DOI 列表。'_' 可能是 '/' 的替身，也可能是 DOI 本身的字符，两种都试。"""
    stem = urllib.parse.unquote(os.path.splitext(os.path.basename(name))[0])
    m = re.search(r'10\.\d{4,9}[/_][^\s]+', stem)
    if not m:
        return []
    raw = _clean_doi(m.group(0))
    if '/' in raw:
        return [raw]
    return list(dict.fromkeys([raw.replace('_', '/', 1), raw.replace('_', '/')]))


def doi_from_name(name):
    c = doi_candidates(name)
    return c[0] if c else ''


def pdf_text(path, pages=3):
    try:
        import fitz
    except Exception:
        return ''
    try:
        doc = fitz.open(path)
        t = ''
        for p in doc[:pages]:
            t += p.get_text()
        doc.close()
        return t
    except Exception:
        return ''


def _norm(s):
    return re.sub(r'[^a-z0-9]+', '', (s or '').lower())


def build_index(papers):
    by_doi, by_title = {}, {}
    for p in papers:
        k = p.get('doi_key') or fl.doi_key(p.get('doi'))
        if k:
            by_doi[k] = p
        t = _norm(p.get('title'))
        if len(t) >= 25 and k:
            by_title.setdefault(t, p)
    return by_doi, by_title


def match(path, by_doi, by_title):
    """返回 (paper, how) 或 (None, reason)。"""
    cands = doi_candidates(path)
    for d in cands:
        if fl.doi_key(d) in by_doi:
            return by_doi[fl.doi_key(d)], 'filename'
    d = cands[0] if cands else ''
    text = pdf_text(path)
    if text:
        flat = re.sub(r'\s+', ' ', text)
        for m in _DOI_RE.finditer(flat):
            k = fl.doi_key(_clean_doi(m.group(0)))
            if k in by_doi:
                return by_doi[k], 'pdf_doi'
        nt = _norm(text[:6000])
        best = None
        for t, p in by_title.items():
            if t in nt and (best is None or len(t) > len(best[0])):
                best = (t, p)
        if best:
            return best[1], 'title'
    if d:
        return None, 'doi_not_in_kb(%s)' % d
    return None, 'no_text' if not text else 'no_match'


def file_hash(path):
    h = hashlib.sha1()
    with open(path, 'rb') as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def load_seen():
    seen = set()
    try:
        with io.open(STATE_PATH, encoding='utf-8') as fh:
            for line in fh:
                seen.add(line.split('\t')[0])
    except OSError:
        pass
    return seen


def mark_seen(h, path, doi):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with io.open(STATE_PATH, 'a', encoding='utf-8') as fh:
        fh.write('%s\t%s\t%s\t%s\n' % (h, doi, path, fl._today()))


def ingest(papers=None, dry_run=False, log=print):
    import kb_scan
    papers = papers if papers is not None else kb_scan.scan_papers()
    by_doi, by_title = build_index(papers)
    have = fl.have_fulltext_keys()
    seen = load_seen()
    res = {'ingested': [], 'unmatched': [], 'already': 0, 'by_how': {}}
    for root, internal in inbox_dirs():
        for path in iter_pdfs(root):
            try:
                with open(path, 'rb') as fh:
                    head = fh.read(4)
                size = os.path.getsize(path)
            except OSError:
                continue
            if head != b'%PDF' or size < MIN_BYTES:
                res['unmatched'].append((path, 'not_pdf_or_too_small'))
                continue
            h = '' if internal else file_hash(path)
            if h and h in seen:
                res['already'] += 1
                continue
            paper, how = match(path, by_doi, by_title)
            if paper is None:
                res['unmatched'].append((path, how))
                continue
            k = paper['doi_key']
            doi = paper['doi'].strip().rstrip('./')
            if k in have:
                res['already'] += 1
                if not dry_run:
                    if internal:
                        _archive(path)
                    else:
                        mark_seen(h, path, doi)
                continue
            if dry_run:
                log('  [dry] %s → %s（%s）' % (os.path.basename(path)[:60], doi, how))
                res['ingested'].append((doi, how, path))
                continue
            dst = os.path.join(fl.PDF_DIR, fl.doi_slug(doi) + '.pdf')
            os.makedirs(fl.PDF_DIR, exist_ok=True)
            shutil.copyfile(path, dst + '.tmp')
            os.replace(dst + '.tmp', dst)
            fl.log_source(doi, 'inbox', os.path.basename(dst), 'file:' + os.path.basename(path))
            led = fl.load_ledger()
            fl.record(led, doi, 'inbox', 'ok')
            fl.save_ledger(led)
            if internal:
                _archive(path)
            else:
                mark_seen(h, path, doi)
            have.add(k)
            res['ingested'].append((doi, how, path))
            res['by_how'][how] = res['by_how'].get(how, 0) + 1
    if not dry_run:
        _write_unmatched(res['unmatched'])
    return res


def _archive(path):
    dst_dir = os.path.join(INBOX_DIR, '_ingested')
    os.makedirs(dst_dir, exist_ok=True)
    dst = os.path.join(dst_dir, os.path.basename(path))
    n = 1
    while os.path.exists(dst):
        base, ext = os.path.splitext(os.path.basename(path))
        dst = os.path.join(dst_dir, '%s.%d%s' % (base, n, ext))
        n += 1
    shutil.move(path, dst)


def _write_unmatched(rows):
    os.makedirs(os.path.dirname(UNMATCHED_PATH), exist_ok=True)
    with io.open(UNMATCHED_PATH, 'w', encoding='utf-8', newline='\n') as fh:
        fh.write('file\treason\n')
        for p, why in rows:
            fh.write('%s\t%s\n' % (p, why))


def main(argv=None):
    ap = argparse.ArgumentParser(description='投放目录 PDF → 按 DOI 匹配入库')
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--emit-new', default='')
    a = ap.parse_args(argv)
    os.makedirs(INBOX_DIR, exist_ok=True)
    res = ingest(dry_run=a.dry_run)
    if a.emit_new:
        with io.open(a.emit_new, 'w', encoding='utf-8') as fh:
            fh.write('\n'.join(d for d, _, _ in res['ingested']))
    print('=== 投放目录入库 ===')
    print('  目录: %s' % '; '.join(d for d, _ in inbox_dirs()))
    print('  入库 %d 篇（%s）；已有全文 %d；未匹配 %d'
          % (len(res['ingested']), ', '.join('%s %d' % kv for kv in sorted(res['by_how'].items())) or '-',
             res['already'], len(res['unmatched'])))
    if res['unmatched']:
        print('  未匹配清单: %s（可把文件改名为 <DOI>.pdf 后重试）' % UNMATCHED_PATH)
    return 0


if __name__ == '__main__':
    sys.exit(main())

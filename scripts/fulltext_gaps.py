#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fulltext_gaps.py — 全文覆盖与缺口报告（只读）
==============================================
回答三个问题：
  1) 全文覆盖多少？各通道各贡献了多少（可跨运行对比增益）？
  2) 缺全文的论文为什么没拿到（无 OA 版本 / 缺配置 / 网络错误 / 还没试过）？
  3) 下一步怎么补：哪些出版商值得申请 TDM 令牌、哪些论文值得手动下载（按优先级）。

输出：
  reports/fulltext_gaps.md            人读报告
  reports/stats/fulltext_todo.csv     缺全文清单（优先级排序，含 doi.org / 机构代理链接）
  reports/stats/fulltext_coverage.json 机器可读汇总（追加到 reports/stats/history/）

用法：python3 scripts/fulltext_gaps.py [--top 200] [--out reports]
"""
import argparse
import collections
import csv
import io
import json
import os
import re
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from kb_paths import BASE  # noqa: E402
import fulltext_locate as fl  # noqa: E402
import kb_scan  # noqa: E402

PUBLISHERS = {
    '10.1016': 'Elsevier', '10.1111': 'Wiley', '10.1002': 'Wiley', '10.1007': 'Springer Nature',
    '10.1038': 'Springer Nature', '10.1186': 'BMC (OA)', '10.1093': 'Oxford UP', '10.1104': 'ASPB (Plant Physiol)',
    '10.1105': 'ASPB (Plant Cell)', '10.3389': 'Frontiers (OA)', '10.3390': 'MDPI (OA)', '10.1371': 'PLOS (OA)',
    '10.1126': 'AAAS (Science)', '10.1073': 'PNAS', '10.1021': 'ACS', '10.1039': 'RSC', '10.1080': 'Taylor & Francis',
    '10.1094': 'APS (Phytopathology)', '10.1101': 'bioRxiv/CSHL', '10.1146': 'Annual Reviews', '10.1360': 'Science China',
    '10.1631': 'Zhejiang UP', '10.1016/j.molp': 'Cell Press (Mol Plant)', '10.1016/j.xplc': 'Cell Press (Plant Comm, OA)',
    '10.1046': 'Wiley', '10.1146/annurev': 'Annual Reviews', '10.1139': 'Canadian Science', '10.1155': 'Hindawi (OA)',
    '10.7554': 'eLife (OA)', '10.15252': 'EMBO', '10.1083': 'Rockefeller UP', '10.1534': 'Genetics Society',
}
TDM_HINT = {
    'Elsevier': 'Elsevier TDM：在 dev.elsevier.com 申请 API Key（机构 IP 内可取全文 XML）→ KB_ELSEVIER_API_KEY',
    'Wiley': 'Wiley TDM：在 Wiley Online Library 的 Text and Data Mining 页面申请令牌 → KB_WILEY_TDM_TOKEN',
    'Springer Nature': 'Springer Nature：订阅机构 IP 内可走机构通道；OA 文章已由 Unpaywall/OpenAlex 覆盖',
}

CHANNEL_ZH = {'epmc': 'Europe PMC XML', 'unpaywall': 'Unpaywall', 'openalex': 'OpenAlex',
              'biorxiv': 'bioRxiv/medRxiv 预印本', 'crossref': 'Crossref TDM', 'institution': '机构订阅',
              'publisher': '出版商文章页', 'inbox': '投放目录（手动/机构下载）', 'legacy': '历史存量（来源未登记）'}

# 出版商文章页通道的失败原因（reason 形如 "paywall_html@onlinelibrary.wiley.com"）
PUBLISHER_REASON_ZH = {
    'paywall': ('出版商页：付费墙（当前网络无订阅权限）', '在校园网/VPN 下重跑，或设置 KB_EZPROXY_PREFIX；也可手动下载放入投放目录'),
    'paywall_html': ('出版商页：付费墙（当前网络无订阅权限）', '在校园网/VPN 下重跑，或设置 KB_EZPROXY_PREFIX；也可手动下载放入投放目录'),
    'captcha': ('出版商页：机器人验证（已退避）', '浏览器手动下载放入投放目录；14 天后自动再试'),
    'robots_disallow': ('出版商页：robots.txt 不允许自动访问', '浏览器手动下载放入投放目录'),
    'http_403': ('出版商页：403 拒绝访问', '校园网/VPN 下重跑或手动下载'),
    'landing_no_pdf_link': ('出版商页：页面上没找到 PDF 链接', '手动下载放入投放目录（可反馈域名以补充规则）'),
    'not_pdf': ('出版商页：PDF 链接返回的不是 PDF', '手动下载放入投放目录'),
    'pdf_mismatch': ('出版商页：下载到的 PDF 与该文不符', '手动下载放入投放目录'),
    'domain_cap': ('出版商页：该域名今日已达上限', '下次运行自动继续'),
    'domain_blocked': ('出版商页：该域名本次已暂停（验证码/连续 403）', '下次运行自动继续'),
}


def publisher_reason(reason):
    """'paywall_html@host' → ('paywall_html', 'host')。"""
    base, _, host = (reason or '').partition('@')
    return base, host


def publisher_domains(led):
    """汇总台账里出版商通道每个域名的结果：{host: Counter(reason_base)}。"""
    out = collections.defaultdict(collections.Counter)
    for rec in (led.get('dois') or {}).values():
        r = ((rec.get('channels') or {}).get('publisher') or {})
        reason = r.get('reason') or ''
        if not reason:
            continue
        base, host = publisher_reason(reason)
        if not host:
            src = r.get('source') or ''
            host = src.split(':', 1)[1] if src.startswith('publisher:') else ''
        if base in ('ok', 'got') or r.get('ok'):
            base = 'ok'
        out[host or '?'][base] += 1
    return out


def publisher(doi):
    d = (doi or '').lower()
    best = ''
    for pref in PUBLISHERS:
        if d.startswith(pref + ('' if '/' in pref else '/')) and len(pref) > len(best):
            best = pref
    return PUBLISHERS.get(best, (d.split('/')[0] or '?'))


def _legacy_channel(k, txt_names):
    """未登记来源的老文件：JATS txt 默认来自 Europe PMC，PDF 记为历史存量。"""
    slug = k.replace('/', '_')
    if slug + '.txt' in txt_names:
        return 'epmc'
    return 'legacy'


def classify_missing(rec, mail_ok):
    """台账记录 → 主要缺失原因（中文）与可补救路径。"""
    if not rec:
        return '尚未尝试', '下次 backlog 运行会尝试'
    ch = rec.get('channels') or {}
    reasons = {k: (v.get('reason') or '') for k, v in ch.items()}
    pbase, _ = publisher_reason(reasons.pop('publisher', ''))
    if pbase.startswith('http_') and pbase not in PUBLISHER_REASON_ZH:
        pbase = 'http_5' if pbase.startswith('http_5') else pbase
    if pbase in PUBLISHER_REASON_ZH and pbase not in ('domain_cap', 'domain_blocked'):
        return PUBLISHER_REASON_ZH[pbase]
    if any(r.startswith(('net', 'http_429', 'http_5', 'error')) for r in reasons.values()):
        return '网络/限流错误', '2 天后自动重试'
    if not mail_ok and reasons.get('unpaywall', '').startswith('skip'):
        if not any(r in ('no_oa',) for r in reasons.values()):
            return '未查 Unpaywall（缺联系邮箱）', '设置 KB_CONTACT_EMAIL 后自动补查'
    if any(r in ('pdf_mismatch', 'too_small') or r.startswith('not_pdf') for r in reasons.values()):
        return '有 OA 链接但拿到的不是该文 PDF', '手动下载放入投放目录'
    if any(r == 'no_oa' for r in reasons.values()) or all(
            r in ('no_pmc', 'not_found', 'no_oa', 'not_in_biorxiv', 'no_tdm_link', 'no_pdf_url', 'thin')
            or r.startswith('skip') for r in reasons.values()):
        return '无开放获取版本（需订阅）', '机构通道 / 投放目录 / 申请 TDM 令牌'
    return '其他', '见台账 raw/papers/maps/fulltext_ledger.json'


def analyze(papers, led, sources, have, mail_ok, top=200):
    txt_names = set()
    try:
        txt_names = set(os.listdir(fl.TXT_DIR))
    except OSError:
        pass
    with_doi = [p for p in papers if p.get('doi_key')]
    covered = [p for p in with_doi if p['doi_key'] in have]
    by_channel = collections.Counter()
    for p in covered:
        s = sources.get(p['doi_key'])
        by_channel[s['channel'] if s else _legacy_channel(p['doi_key'], txt_names)] += 1
    levels = collections.Counter((p.get('curation_level') or 'none') for p in papers)
    todo = fl.backlog_items(papers, have)
    reasons = collections.Counter()
    pubs = collections.Counter()
    theme_missing = collections.Counter()
    theme_total = collections.Counter()
    for p in with_doi:
        for t in p.get('themes') or ['(未归属)']:
            theme_total[t] += 1
            if p['doi_key'] not in have:
                theme_missing[t] += 1
    rows = []
    prefix = os.environ.get('KB_EZPROXY_PREFIX', '').strip()
    for it in todo:
        rec = led['dois'].get(fl.doi_key(it['doi']))
        why, fix = classify_missing(rec, mail_ok)
        reasons[why] += 1
        pub = publisher(it['doi'])
        pubs[pub] += 1
        link = 'https://doi.org/' + it['doi']
        rows.append({'doi': it['doi'], 'title': it['title'], 'journal': it['journal'], 'year': it['year'],
                     'core': int(bool(it['core'])), 'themes': ';'.join(it['themes']), 'publisher': pub,
                     'reason': why, 'fix': fix,
                     'next_retry': fl.next_retry(led, it['doi'], fl.enabled_channels()) if rec else '',
                     'link': link,
                     'proxy_link': (prefix + urllib.parse.quote(link, safe='')) if prefix else ''})
    return {
        'papers': len(papers), 'with_doi': len(with_doi), 'covered': len(covered),
        'by_channel': dict(by_channel), 'levels': dict(levels), 'missing': len(todo),
        'reasons': dict(reasons), 'publishers': pubs.most_common(15),
        'theme_cov': [(t, theme_total[t], theme_total[t] - theme_missing[t]) for t in sorted(theme_total)],
        'rows': rows, 'top': top, 'mail_ok': mail_ok,
        'last_run': led.get('meta', {}).get('last_run', ''),
        'pub_domains': publisher_domains(led),
    }


def _pct(a, b):
    return '%.1f%%' % (100.0 * a / b) if b else '-'


def render(R):
    L = ['# 全文覆盖与缺口报告', '',
         '> 自动生成。全文 = `raw/papers/all_pdfs/*.pdf` 或 `raw/papers/fulltext/*.txt`。'
         '台账最近一次定位运行：%s。' % (R['last_run'] or '（从未运行）'), '',
         '## 一、覆盖率', '',
         '| 指标 | 篇数 | 占比 |', '|---|---:|---:|',
         '| 有 DOI 的论文 | %d | - |' % R['with_doi'],
         '| 有全文 | %d | %s |' % (R['covered'], _pct(R['covered'], R['with_doi'])),
         '| 缺全文（待补，已排除非研究类） | %d | %s |' % (R['missing'], _pct(R['missing'], R['with_doi'])),
         '', '提炼层级（论文页）：全文级 %d · 摘要级 %d · 未提炼 %d。摘要级页面在全文到位后会被深度提炼覆盖。'
         % (R['levels'].get('fulltext', 0), R['levels'].get('abstract', 0), R['levels'].get('none', 0)), '',
         '## 二、全文来源（按通道）', '', '| 通道 | 篇数 |', '|---|---:|']
    for ch, n in sorted(R['by_channel'].items(), key=lambda kv: -kv[1]):
        L.append('| %s | %d |' % (CHANNEL_ZH.get(ch, ch), n))
    L += ['', '## 三、缺全文的原因', '', '| 原因 | 篇数 | 补救路径 |', '|---|---:|---|']
    fixes = {}
    for r in R['rows']:
        fixes.setdefault(r['reason'], r['fix'])
    for why, n in sorted(R['reasons'].items(), key=lambda kv: -kv[1]):
        L.append('| %s | %d | %s |' % (why, n, fixes.get(why, '')))
    if not R['mail_ok']:
        L += ['', '> ⚠ 未设置 `KB_CONTACT_EMAIL`：Unpaywall 通道整体跳过。这是最便宜的一步，设置后下次运行自动补查。']
    L += ['', '## 四、缺口集中的出版商', '', '| 出版商 | 缺全文篇数 | 建议 |', '|---|---:|---|']
    for pub, n in R['publishers']:
        L.append('| %s | %d | %s |' % (pub, n, TDM_HINT.get(pub, '')))
    doms = R.get('pub_domains') or {}
    if doms:
        cols = [('ok', '成功'), ('paywall_html', '付费墙'), ('http_403', '403'), ('captcha', '验证码'),
                ('robots_disallow', 'robots 禁止'), ('landing_no_pdf_link', '无 PDF 链接'), ('其他', '其他')]
        L += ['', '### 出版商文章页通道（按域名）', '',
              '付费墙多 → 当前网络没有该出版商订阅（换校园网/VPN 或设 `KB_EZPROXY_PREFIX`）；'
              '验证码/robots → 本流程不会绕过，请浏览器手动下载放入投放目录。', '',
              '| 域名 | ' + ' | '.join(z for _, z in cols) + ' |', '|---|' + '---:|' * len(cols)]
        for host, c in sorted(doms.items(), key=lambda kv: -sum(kv[1].values()))[:25]:
            c = collections.Counter(c)
            c['paywall_html'] += c.pop('paywall', 0)
            known = {k for k, _ in cols}
            other = sum(v for k, v in c.items() if k not in known)
            L.append('| %s | ' % host + ' | '.join(str(other if k == '其他' else c.get(k, 0)) for k, _ in cols) + ' |')
    L += ['', '## 五、各主题全文率', '', '| 主题 | 论文 | 有全文 | 全文率 |', '|---|---:|---:|---:|']
    for t, tot, cov in R['theme_cov']:
        L.append('| %s | %d | %d | %s |' % (t, tot, cov, _pct(cov, tot)))
    L += ['', '## 六、优先手动获取清单（前 %d 篇）' % min(R['top'], len(R['rows'])), '',
          '排序：核心期刊 > 年份新 > 有主题归属。完整清单见 `reports/stats/fulltext_todo.csv`。',
          '通过图书馆/机构订阅下载后，把 PDF 放进 `raw/papers/inbox/`（文件名随意），'
          '下次运行按 DOI/标题自动匹配入库并深度提炼。', '',
          '| # | 年份 | 期刊 | 标题 | 原因 | 链接 |', '|---:|---|---|---|---|---|']
    for i, r in enumerate(R['rows'][:R['top']], 1):
        link = '[doi](%s)' % r['link'] + (' · [机构](%s)' % r['proxy_link'] if r['proxy_link'] else '')
        title = re.sub(r'[|\n]', ' ', r['title'])[:90]
        L.append('| %d | %s | %s%s | %s | %s | %s |' % (i, r['year'] or '-', r['journal'][:28] or '-',
                                                       ' ★' if r['core'] else '', title, r['reason'], link))
    L += ['', '## 七、配置清单（全部可选，配置一项就多一条通道）', '',
          '| 变量 | 作用 |', '|---|---|',
          '| `KB_CONTACT_EMAIL` | Unpaywall 必需；OpenAlex/Crossref 进入礼貌池 |',
          '| `KB_ELSEVIER_API_KEY` / `KB_WILEY_TDM_TOKEN` / `KB_TDM_HEADERS_FILE` | Crossref TDM 链接的出版商令牌 |',
          '| `KB_EZPROXY_PREFIX` / `KB_FULLTEXT_PROXY` / `KB_FULLTEXT_COOKIES` | 机构订阅通道（默认 ≥5 秒/次、每日 ≤60 篇） |',
          '| `KB_FULLTEXT_INBOX` | 额外投放目录（如 Zotero storage），只复制不改动 |',
          '| `KB_PUBLISHER_GAP` / `KB_PUBLISHER_DOMAIN_MAX` | 出版商文章页通道：同域名最小间隔（默认 5 秒）、每域名每次运行上限（默认 40） |', '']
    return '\n'.join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(description='全文覆盖与缺口报告')
    ap.add_argument('--top', type=int, default=200)
    ap.add_argument('--out', default=os.path.join(BASE, 'reports'))
    a = ap.parse_args(argv)
    papers = kb_scan.scan_papers()
    R = analyze(papers, fl.load_ledger(), fl.load_sources(), fl.have_fulltext_keys(),
                bool(fl.contact_email()), a.top)
    os.makedirs(os.path.join(a.out, 'stats', 'history'), exist_ok=True)
    with io.open(os.path.join(a.out, 'fulltext_gaps.md'), 'w', encoding='utf-8', newline='\n') as fh:
        fh.write(render(R))
    cols = ['doi', 'title', 'journal', 'year', 'core', 'themes', 'publisher', 'reason', 'fix',
            'next_retry', 'link', 'proxy_link']
    with io.open(os.path.join(a.out, 'stats', 'fulltext_todo.csv'), 'w', encoding='utf-8-sig', newline='') as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        for r in R['rows']:
            w.writerow(r)
    summary = {k: R[k] for k in ('papers', 'with_doi', 'covered', 'missing', 'by_channel', 'levels', 'reasons')}
    summary['date'] = fl._today()
    for path in (os.path.join(a.out, 'stats', 'fulltext_coverage.json'),
                 os.path.join(a.out, 'stats', 'history', 'fulltext_coverage-%s.json' % summary['date'])):
        with io.open(path, 'w', encoding='utf-8') as fh:
            json.dump(summary, fh, ensure_ascii=False, indent=1)
    print('📄 全文 %d/%d（%s）；缺 %d 篇 → %s' % (R['covered'], R['with_doi'], _pct(R['covered'], R['with_doi']),
                                            R['missing'], os.path.join(a.out, 'fulltext_gaps.md')))
    return 0


if __name__ == '__main__':
    sys.exit(main())

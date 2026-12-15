# -*- coding: utf-8 -*-
"""出版商文章页通道的本机诊断：逐步打印 DOI 解析 → robots → 文章页 → PDF 候选 → 结果。

在你自己的电脑上运行（校园网/VPN 下，或已设置 KB_FULLTEXT_COOKIES / KB_FULLTEXT_PROXY / KB_EZPROXY_PREFIX），
看看每家出版商在你的网络条件下能不能直接下 PDF、卡在哪一步。默认不写任何文件、不碰知识库台账。

用法：
  python tools/probe_publisher.py 10.1111/nph.18000 10.1093/plcell/koac123 10.1038/s41477-023-01234-5
  python tools/probe_publisher.py --from-file dois.txt --save /tmp/probe_pdfs
  python tools/probe_publisher.py --gap 8 10.1016/j.molp.2023.01.001

每篇的结论（reason）含义：
  ok                     拿到并校验通过（PDF 里能找到该 DOI 或标题）
  paywall / paywall_html 出版商返回的是登录/购买页 → 当前网络没有订阅权限
  captcha                出版商弹出机器人验证 → 本工具只退避、不绕过；请浏览器手动下载
  robots_disallow        该站 robots.txt 不允许自动访问此路径 → 不会访问；请手动下载
  http_403               拒绝访问（多为无权限或该站禁止脚本）
  landing_no_pdf_link    文章页上没有 PDF 链接（可把域名反馈给维护者补规则）
  pdf_mismatch           下载到的 PDF 与该文对不上（不会入库）
"""
import os as _os, sys as _sys  # 路径自举
_SCRIPTS_DIR = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "scripts")
if _SCRIPTS_DIR not in _sys.path:
    _sys.path.insert(0, _SCRIPTS_DIR)
import argparse
import re

import fulltext_locate as fl


def probe(dois, http=None, gap=None, save_dir='', title_of=None, out=print):
    """返回 [(doi, reason)]；reason 为 'ok' 或失败原因。http 为空时用真实网络。"""
    st = fl.PublisherState(gap=gap)
    env = {'pub_state': st}
    if http is None:
        http = fl.Http()
        env['publisher_http'] = fl.publisher_http()
    mode = ('机构代理/cookies' if fl.institution_http() is not None else '本机网络（校园 IP / VPN 直连）')
    out('访问方式：%s；同域名间隔 %.0f 秒，每域名上限 %d 次' % (mode, st.gap, st.cap))
    results = []
    for doi in dois:
        doi = re.sub(r'^(?:https?://(?:dx\.)?doi\.org/|doi:)', '', doi.strip(), flags=re.I)
        if not doi:
            continue
        env['trace'] = []
        item = {'doi': doi, 'title': (title_of or {}).get(doi, '')}
        try:
            got, why = fl.ch_publisher(http, item, env)
        except Exception as exc:                        # 诊断工具：异常也打印出来
            got, why = None, 'error_%s: %s' % (type(exc).__name__, exc)
        out('\n== %s' % doi)
        for step in env['trace']:
            out('   · ' + step)
        if got is not None:
            out('   ✓ 拿到 PDF（%d KB，来自 %s）' % (len(got.data) // 1024, got.source))
            if save_dir:
                _os.makedirs(save_dir, exist_ok=True)
                path = _os.path.join(save_dir, re.sub(r'[^\w.-]+', '_', doi) + '.pdf')
                with open(path, 'wb') as fh:
                    fh.write(got.data)
                out('   已保存: %s' % path)
            results.append((doi, 'ok'))
        else:
            out('   ✗ %s' % why)
            results.append((doi, why))
    blocked = {h: r for h, r in st.blocked.items()}
    out('\n汇总：%d/%d 成功' % (sum(1 for _, r in results if r == 'ok'), len(results)))
    for doi, r in results:
        out('  %-45s %s' % (doi, r))
    if blocked:
        out('本次已停用的域名（验证码/连续 403，只退避不绕过）：%s' % ', '.join(sorted(blocked)))
    return results


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('dois', nargs='*')
    ap.add_argument('--from-file', help='DOI 列表（每行一个）')
    ap.add_argument('--save', default='', help='把拿到的 PDF 存到此目录（默认不保存）')
    ap.add_argument('--gap', type=float, default=None, help='同域名最小间隔秒数（默认 KB_PUBLISHER_GAP 或 5；不低于 2）')
    a = ap.parse_args(argv)
    dois = list(a.dois)
    if a.from_file:
        with open(a.from_file, encoding='utf-8') as fh:
            dois += [ln.strip() for ln in fh if ln.strip() and not ln.startswith('#')]
    if not dois:
        ap.error('请给至少一个 DOI')
    gap = max(2.0, a.gap) if a.gap is not None else None
    res = probe(dois, gap=gap, save_dir=a.save)
    return 0 if any(r == 'ok' for _, r in res) else 1


if __name__ == '__main__':
    _sys.exit(main())

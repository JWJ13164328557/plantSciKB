#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PlantSciKB 每日文献流水线 —— 单一入口。

设计原则
--------
1. 一个入口：cron、手动、复现实验都调用本脚本。
2. 阶段可枚举：--list-stages 查看全部阶段；--only/--skip/--from 精确控制。
3. 失败可见：子进程非零退出不再被吞掉，最终以退出码反映。
4. 可观测：每次运行生成 logs/pipeline/<run_id>/ 下的 pipeline.log 与 summary.json。
5. 可重入：文件锁防止并发；--resume 从当日已成功阶段之后继续。
6. 可移植：所有路径由 kb_paths 解析（KB_BASE 环境变量优先）。

退出码
------
0  成功（允许 optional 阶段被跳过或软失败）
1  至少一个 required 阶段失败
2  参数错误或预检失败
3  已有实例在运行
5  知识工作已完成，但 git 推送失败（本地已提交，远端未更新）
"""
import argparse
import fcntl
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from kb_paths import (  # noqa: E402
    BASE, CONCEPTS_DIR, EVIDENCE_DIR, ENTITIES_DIR, RELATIONSHIPS_DIR,
    SYNTHESIS_DIR, HYPOTHESES_DIR, PROGRAMS_DIR, RAW_DIR, PDF_DIR,
    STATE_DIR, LOG_DIR, ensure_runtime_dirs, METHODS_DIR,
)

PYTHON = sys.executable or 'python3'


def _default_pdf_python():
    """带 PyMuPDF 的解释器：优先当前解释器（venv/conda），否则回退 /usr/bin/python3。

    旧实现只要存在 /usr/bin/python3 就强制用它，即使当前 venv 里已装好 PyMuPDF、
    系统 Python 没装 —— 结果预检必失败。
    """
    import importlib.util
    if importlib.util.find_spec('fitz') is not None:
        return PYTHON
    return '/usr/bin/python3' if os.path.exists('/usr/bin/python3') else PYTHON


PDF_PYTHON = os.environ.get('KB_PDF_PYTHON') or _default_pdf_python()
# 阶段脚本所在目录：优先用本流水线自身所在的 scripts/，
# 这样仓库可作为「纯代码」对任意 KB_BASE 运行；
# 若脚本被部署进知识库内（BASE/scripts），两者是同一目录，行为不变。
SCRIPTS = os.environ.get('KB_SCRIPTS') or SCRIPT_DIR
CONCEPTS_TOP = os.path.join(BASE, 'concepts')


# ────────────────────────────── 日志 ──────────────────────────────
class RunLogger:
    def __init__(self, run_dir):
        self.run_dir = run_dir
        self.log_fh = open(os.path.join(run_dir, 'pipeline.log'), 'a', encoding='utf-8')
        self.ev_fh = open(os.path.join(run_dir, 'events.jsonl'), 'a', encoding='utf-8')
        self._lock = threading.Lock()      # run_cmd 的输出转写线程也会写日志

    def _emit(self, msg, level='INFO', **extra):
        stamp = datetime.now().strftime('%H:%M:%S')
        line = '[%s] %s' % (stamp, msg)
        print(line, flush=True)
        # 2026-12-14：收尾时曾在 close() 之后再写日志（推送失败分支），
        # ValueError: I/O operation on closed file 让"知识工作已完成、仅推送失败"
        # 变成进程崩溃。日志是旁路：句柄已关或写失败时只打印到 stdout，不能拖垮主流程。
        event = {'ts': datetime.now().isoformat(timespec='seconds'),
                 'level': level, 'msg': msg}
        event.update(extra)
        with self._lock:
            for fh, text in ((self.log_fh, line), (self.ev_fh, json.dumps(event, ensure_ascii=False))):
                if fh is None:
                    continue
                try:
                    fh.write(text + '\n')
                    fh.flush()
                except (ValueError, OSError):
                    pass

    def info(self, msg, **kw):
        self._emit(msg, 'INFO', **kw)

    def warn(self, msg, **kw):
        self._emit(msg, 'WARN', **kw)

    def error(self, msg, **kw):
        self._emit(msg, 'ERROR', **kw)

    def close(self):
        for fh in (self.log_fh, self.ev_fh):
            try:
                if fh is not None:
                    fh.close()
            except Exception:
                pass
        self.log_fh = self.ev_fh = None


class StageFailure(RuntimeError):
    pass


# ────────────────────────────── 阶段定义 ──────────────────────────────
@dataclass
class Stage:
    key: str
    title: str
    func: object
    timeout: int = 600
    required: bool = True
    needs: tuple = ()
    default_enabled: bool = True
    when: object = None


@dataclass
class Context:
    args: object
    log: RunLogger
    run_id: str
    today: str
    state: dict = field(default_factory=dict)
    today_pages: list = field(default_factory=list)
    pre_pages: set = field(default_factory=set)
    stats: dict = field(default_factory=dict)
    temp_files: list = field(default_factory=list)
    has_new: bool = False

    def degrade(self, msg):
        """记录"跑完了但质量不达标"的情况，进 summary 而不是被静默吞掉。"""
        self.stats.setdefault('degraded', []).append(msg)
        self.log.warn('  ⚠ DEGRADED: %s' % msg)

    def script(self, name):
        return os.path.join(SCRIPTS, name)


# ────────────────────────────── 子进程 ──────────────────────────────
ECHO_GAP = float(os.environ.get('KB_LOG_ECHO_GAP', '5') or 5)          # 实时转写日志的最小间隔（秒）
HEARTBEAT = float(os.environ.get('KB_LOG_HEARTBEAT', '120') or 120)     # 无输出时的心跳间隔（秒）


def run_cmd(ctx, key, cmd, timeout, cwd=BASE, check=True, env=None):
    """运行子进程；输出**实时**落盘并转写到 pipeline.log，失败抛出 StageFailure。

    2026-12-14 真实运行：旧实现 stdout=PIPE 整体缓冲、结束后才回放，phase4d 跑了 90 分钟，
    日志里一行进度都没有。现在：
      * <run_dir>/<key>.out 逐行写入并 flush（tail -f 可看）；
      * 子进程输出按 ECHO_GAP 秒节流转写到 pipeline.log（行首 "│"）；
      * 长时间无输出时每 HEARTBEAT 秒写一行心跳（已运行多久、最后一行是什么）；
      * 子进程强制 PYTHONUNBUFFERED=1，避免 Python 子进程自己缓冲；
      * 结束时照旧回放最后 6 行。
    """
    from collections import deque
    if isinstance(cmd, (list, tuple)):
        pretty = ' '.join(cmd)
        shell = False
    else:
        pretty = cmd
        shell = True
    ctx.log.info('  → %s' % pretty)
    out_path = os.path.join(ctx.log.run_dir, '%s.out' % key)
    started = time.time()
    run_env = dict(env if env is not None else os.environ)
    run_env.setdefault('PYTHONUNBUFFERED', '1')
    proc = subprocess.Popen(cmd, shell=shell, cwd=cwd, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, errors='replace',
                            env=run_env, bufsize=1)
    tail = deque(maxlen=6)
    state = {'echo': time.time(), 'last': '', 'lines': 0}

    def pump():
        with open(out_path, 'a', encoding='utf-8') as fh:
            for line in proc.stdout:
                fh.write(line)
                fh.flush()
                line = line.rstrip('\n')
                if not line.strip():
                    continue
                tail.append(line)
                state['last'] = line
                state['lines'] += 1
                now = time.time()
                if now - state['echo'] >= ECHO_GAP:
                    state['echo'] = now
                    ctx.log.info('    │ %s' % line[:220])

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    deadline = started + timeout
    while True:
        try:
            proc.wait(timeout=max(0.1, min(HEARTBEAT, 30.0, deadline - time.time())))
            break
        except subprocess.TimeoutExpired:
            now = time.time()
            if now >= deadline:
                proc.kill()
                proc.wait()
                reader.join(5)
                ctx.log.warn('  ✗ 超时（%ss），最后输出：%s' % (timeout, state['last'][:200] or '（无）'))
                raise StageFailure('timeout after %ss' % timeout)
            if now - state['echo'] >= HEARTBEAT:
                state['echo'] = now
                ctx.log.info('    … 运行中 %ds，已输出 %d 行；最后一行：%s'
                             % (now - started, state['lines'], state['last'][:160] or '（暂无输出）'))
    reader.join(10)
    elapsed = time.time() - started
    for line in list(tail):
        ctx.log.info('    %s' % line[:220])
    if proc.returncode != 0 and check:
        raise StageFailure('exit code %d' % proc.returncode)
    ctx.log.info('  完成 (%.1fs, exit=%d)' % (elapsed, proc.returncode))
    return proc.returncode


def snapshot_pages():
    pages = set(glob.glob(os.path.join(CONCEPTS_DIR, '*.md')))
    pages |= set(glob.glob(os.path.join(CONCEPTS_TOP, 'daily-*.md')))
    return pages


def page_doi(path):
    try:
        head = open(path, encoding='utf-8', errors='ignore').read(3000)
    except Exception:
        return ''
    # 用 raw string 一次写完，避免 '\s' 触发 DeprecationWarning（2026-11-03）
    m = re.search(r'^doi:\s*"?\s*(10\.\d{4,}/[^\s"\n`]+)', head, re.M)
    return m.group(1).strip().rstrip('./') if m else ''


# ────────────────────────────── 阶段实现 ──────────────────────────────
def is_plant_content(text):
    """标题/摘要是否提及植物或物种（整词匹配，见 species_registry.has_plant_species）。"""
    try:
        from species_registry import has_plant_species
    except Exception:
        return bool(re.search(r'\b(plants?|crops?|leaf|leaves|roots?|seeds?)\b', text or '', re.I))
    return has_plant_species(text)


def phase3_pubmed(ctx):
    timeout = ctx.args.phase3_timeout
    # 软预算 = 硬超时 - 120s：让 daily_update 自己收尾落盘并打印 PARTIAL/SUMMARY，
    # 而不是被 SIGKILL（线上 41/50 次被 300s 硬超时杀掉，输出只剩 "TIMEOUT"）。
    budget = max(60, timeout - 120)
    cmd = [PYTHON, '-u', ctx.script('daily_update.py'),
           '--days', str(ctx.args.lookback_days),
           '--max', str(ctx.args.max_papers),
           '--budget', str(budget), '--import']
    run_cmd(ctx, 'phase3_pubmed', cmd, timeout=timeout)


def phase3b_multisource(ctx):
    """多源补充（Crossref 为主；回溯天数见 config retrieval.multisource_lookback_days）。"""
    run_cmd(ctx, 'phase3b_multisource',
            [PYTHON, '-u', ctx.script('multi_source_search.py'),
             '--sources', os.environ.get('KB_MULTISOURCE', 'crossref'),
             '--output', MULTISOURCE_FILE],
            timeout=900, check=False)
    import_multisource_candidates(ctx)


MULTISOURCE_FILE = os.path.join(STATE_DIR, 'multi_source_candidates.json')


def import_multisource_candidates(ctx):
    """多源候选 → paper_intake 统一闸门与模板（与 PubMed 通道完全同口径）。"""
    if not os.path.exists(MULTISOURCE_FILE):
        ctx.log.warn('  多源检索无候选文件，跳过导入')
        return
    with open(MULTISOURCE_FILE, encoding='utf-8') as fh:
        payload = json.load(fh)
    import paper_intake
    papers = [p for p in payload.get('candidates', []) if p.get('doi')]
    st = paper_intake.import_papers(papers, 'multisource', today=ctx.today,
                                    log=ctx.log.info)
    rejected = sum(st[b] for b in paper_intake.FUNNEL_BUCKETS if b != 'dup_existing')
    ctx.stats['multisource_out_of_scope'] = st['out_of_scope']
    ctx.stats['multisource_imported'] = st['imported']
    ctx.stats['multisource_rejected'] = rejected
    ctx.stats['multisource_duplicates'] = st['dup_existing']
    ctx.log.info('  多源导入 %d 篇（拒绝 %d，重复 %d，候选 %d）'
                 % (st['imported'], rejected, st['dup_existing'], payload.get('total', 0)))


def phase3c_journal(ctx):
    disabled = os.path.exists(os.path.join(BASE, '.phase3c_disable'))
    if disabled and not ctx.args.force_phase3c:
        raise SkipStage('存在 .phase3c_disable，已禁用（--force-phase3c 可强制）')
    run_cmd(ctx, 'phase3c_journal',
            [PYTHON, '-u', ctx.script('journal_focus_search.py'),
             '--core-only', '--days', str(ctx.args.lookback_days),
             '--max', '10', '--import'],
            timeout=2400)


def _assign_import_themes(title, abstract, keywords=None):
    """入库主题归属 —— 直接调用 themes.assign_for_import（唯一契约）。

    2026-11-03：这里原本是 themes.assign_themes 的复制实现，与
    daily_update.py 各写一套，规则必然漂移。现在只做转发。
    """
    try:
        import themes as _th
    except ImportError:
        return set(), 'out-of-scope', None
    return _th.assign_for_import(title, abstract, keywords)


def doi_slug(doi):
    """与 fetch_epmc_fulltext.doi_slug 保持一致（只做 '/'->'_'）。"""
    return doi.rstrip('./').replace('/', '_')


def _pdf_doi_index(outdir=None):
    """all_pdfs 下 PDF 文件名 -> 规范化 DOI 集合。

    2026-11-07：OA 通道（oa_locate.py）下载的 PDF 以 DOI 命名，不产生
    fulltext/*.txt。若覆盖率只认 .txt，"PDF 已到手"仍会被记成 0 篇全文，
    再次触发假 DEGRADED。覆盖率必须同时认两种载体。
    """
    d = outdir or PDF_DIR
    keys = set()
    try:
        names = os.listdir(d)
    except OSError:
        return keys
    for name in names:
        if not name.lower().endswith('.pdf'):
            continue
        m = re.search(r'(10\.\d{4,}[A-Za-z0-9._\-/]+)', name)
        if m:
            keys.add(m.group(1).lower().replace('_', '/').rstrip('.'))
    return keys


def text_coverage(dois, outdir=None):
    """返回"这些 DOI 中已有全文"的数量（覆盖率口径，不是增量口径）。

    2026-11-02 事故：阶段统计用"本次新增文件数"，当文件早已抓过时 delta=0，
    于是 40 篇全文在手却打印 "全文获取: 0/156" 并触发 DEGRADED——指标不可证伪。
    覆盖率必须直接按 DOI 查文件是否存在。

    2026-11-07：载体从"仅 JATS .txt"扩展为 ".txt 或 PDF"，避免 OA 通道
    下载成功后仍报 0。
    """
    d = outdir or os.path.join(RAW_DIR, 'papers', 'fulltext')
    pdf_keys = _pdf_doi_index()
    n = 0
    for doi in dois:
        p = os.path.join(d, doi_slug(doi) + '.txt')
        try:
            if os.path.getsize(p) > 0:
                n += 1
                continue
        except OSError:
            pass
        if doi.lower().rstrip('./').replace('_', '/') in pdf_keys:
            n += 1
    return n


def _pdf_snapshot():
    try:
        return set(n for n in os.listdir(PDF_DIR) if n.lower().endswith('.pdf'))
    except OSError:
        return set()


def _text_snapshot():
    """Europe PMC JATS 转写的全文（raw/papers/fulltext/*.txt）快照。"""
    d = os.path.join(RAW_DIR, 'papers', 'fulltext')
    try:
        return set(n for n in os.listdir(d) if n.endswith('.txt') and not n.startswith('_'))
    except OSError:
        return set()


def phase4_fulltext(ctx):
    dois = _today_dois(ctx)
    if not dois:
        raise SkipStage('今日无新增 DOI')
    tmp = os.path.join(BASE, '.phase4_today_dois.txt')
    with open(tmp, 'w', encoding='utf-8') as fh:
        fh.write('\n'.join(dois))
    ctx.temp_files.append(tmp)
    ctx.stats['pdf_candidates'] = len(dois)
    before = _pdf_snapshot()
    run_cmd(ctx, 'phase4_fulltext',
            [PDF_PYTHON, '-u', ctx.script('download_epmc.py'),
             '--from-file', tmp, '--outdir', os.path.join(RAW_DIR, 'papers', 'all_pdfs')],
            timeout=2400, check=False)
    gained = len(_pdf_snapshot() - before)
    ctx.stats['pdf_acquired'] = gained

    # 第二步：统一全文定位器（2026-12 第五轮）——Europe PMC XML → Unpaywall → OpenAlex
    # → bioRxiv/medRxiv 预印本 → Crossref TDM →（可选）机构订阅，按台账跳过未到复查日的通道。
    # 取代原来的 fetch_epmc_fulltext + oa_locate 两段：后者只查当天一次、失败即永久放弃。
    base = _text_snapshot()
    still_missing = [d for d in dois if text_coverage([d]) == 0]
    ctx.stats['fulltext_oa_candidates'] = len(still_missing)
    if still_missing:
        tmp_oa = os.path.join(BASE, '.phase4_oa_dois.txt')
        with open(tmp_oa, 'w', encoding='utf-8') as fh:
            fh.write('\n'.join(still_missing))
        ctx.temp_files.append(tmp_oa)
        run_cmd(ctx, 'phase4_fulltext_locate',
                [PYTHON, '-u', ctx.script('fulltext_locate.py'), '--from-file', tmp_oa],
                timeout=2400, check=False)
    ctx.stats['fulltext_text_acquired'] = len(_text_snapshot() - base)
    ctx.stats['fulltext_oa_acquired'] = text_coverage(still_missing) if still_missing else 0
    text_gained = ctx.stats['fulltext_text_acquired']

    covered = text_coverage(dois)
    ctx.stats['fulltext_text_covered'] = covered
    ctx.stats['fulltext_acquired'] = covered
    ctx.log.info('  全文可用(XML): %d/%d；本次新增 PDF %d 篇、新增 XML %d 篇'
                 % (covered, len(dois), gained, text_gained))
    if covered == 0 and gained == 0:
        ctx.degrade('全文获取 0/%d（Europe PMC + OA 通道均未取得全文，'
                    '后续提炼退化为摘要级）' % len(dois))
    elif covered < len(dois):
        ctx.degrade('全文仅覆盖 %d/%d（其余为摘要级）' % (covered, len(dois)))


def phase4c_merge(ctx):
    daily_new = os.path.join(RAW_DIR, 'papers', 'daily_new')
    if not os.path.isdir(daily_new):
        raise SkipStage('无 daily_new 暂存目录')
    try:
        from download_epmc import is_plant_doi
    except Exception:
        is_plant_doi = lambda doi: True
    known = set()
    for name in os.listdir(PDF_DIR):
        m = re.search(r'(10\.\d{4,}[^\s/]+)', name)
        if m:
            known.add(m.group(1).replace('_', '/').rstrip('.').lower())
    moved = dropped = 0
    for name in os.listdir(daily_new):
        if not name.lower().endswith('.pdf'):
            continue
        src = os.path.join(daily_new, name)
        m = re.search(r'(10\.\d{4,}[^\s/]+)', name)
        if not m:
            continue
        doi = m.group(1).replace('_', '/').rstrip('.')
        if not is_plant_doi(doi):
            dropped += 1
            continue
        if doi.lower() in known:
            os.remove(src)
            continue
        shutil.move(src, os.path.join(PDF_DIR, name))
        known.add(doi.lower())
        moved += 1
    ctx.stats['pdf_merged'] = moved
    ctx.log.info('  daily_new 归并 %d 个，拦截非植物 %d 个' % (moved, dropped))


def _fulltext_cfg(key, default):
    try:
        import lit_config
        v = (lit_config.load().get('fulltext') or {}).get(key)
        return default if v is None else v
    except Exception:
        return default


def _read_lines(path):
    try:
        with open(path, encoding='utf-8') as fh:
            return [l.strip() for l in fh if l.strip()]
    except OSError:
        return []


def phase4d_backlog(ctx):
    """存量全文补齐（2026-12 第五轮）：投放目录入库 + 缺口按优先级重试 + 新全文立即深度提炼。

    真实库 71% 的论文没有全文，旧流程只对"当天新增"试一次。这里每天按预算
    （config fulltext.backlog_daily，默认 200）从缺口清单里挑"到期可重试"的论文，
    核心期刊与新论文优先；投放目录（raw/papers/inbox/ 与 KB_FULLTEXT_INBOX）里
    手动/机构下载的 PDF 按 DOI/标题匹配入库。拿到全文的论文当场深度提炼，
    摘要级提炼会被覆盖。
    """
    budget = int(_fulltext_cfg('backlog_daily', 200) or 0)
    new_inbox = os.path.join(BASE, '.phase4d_inbox.txt')
    new_locate = os.path.join(BASE, '.phase4d_new.txt')
    ctx.temp_files += [new_inbox, new_locate]
    for p in (new_inbox, new_locate):
        if os.path.exists(p):
            os.remove(p)
    run_cmd(ctx, 'phase4d_inbox',
            [PYTHON, '-u', ctx.script('fulltext_inbox.py'), '--emit-new', new_inbox],
            timeout=1200, check=False)
    minutes = float(_fulltext_cfg('max_minutes', 20) or 20)
    if budget > 0:
        # 定位器自带总时限/早停/熔断；外层超时只是兜底（时限 + 10 分钟收尾）
        run_cmd(ctx, 'phase4d_backlog',
                [PYTHON, '-u', ctx.script('fulltext_locate.py'), '--backlog',
                 '--budget', str(budget), '--max-minutes', str(minutes), '--emit-new', new_locate],
                timeout=int((minutes + 10) * 60), check=False)
    inbox = _read_lines(new_inbox)
    located = _read_lines(new_locate)
    ctx.stats['fulltext_inbox_ingested'] = len(inbox)
    ctx.stats['fulltext_backlog_acquired'] = len(located)
    dois = list(dict.fromkeys(inbox + located))
    ctx.log.info('  存量补齐：投放目录入库 %d 篇，通道新获 %d 篇（预算 %d）' % (len(inbox), len(located), budget))
    if not dois:
        return
    # 直接给 deep_curate_all 确定的 DOI→页面→文件映射（标题匹配入库的 PDF 里可能不印 DOI）
    import kb_scan
    import fulltext_locate as fl
    by_key = {p['doi_key']: p for p in kb_scan.scan_papers() if p.get('doi_key')}
    rows = []
    for d in dois:
        p = by_key.get(fl.doi_key(d))
        if not p:
            continue
        slug = fl.doi_slug(d)
        for f in (os.path.join(fl.PDF_DIR, slug + '.pdf'), os.path.join(fl.TXT_DIR, slug + '.txt')):
            if os.path.exists(f):
                rows.append('%s\t%s\t%s' % (d, p['path'], f))
                break
    if not rows:
        return
    pmap = os.path.join(BASE, '.phase4d_pdf_map.tsv')
    with open(pmap, 'w', encoding='utf-8') as fh:
        fh.write('\n'.join(rows) + '\n')
    ctx.temp_files.append(pmap)
    rc = run_cmd(ctx, 'phase4d_curate',
                 [PDF_PYTHON, '-u', ctx.script('deep_curate_all.py'), '--pdf-map', pmap],
                 timeout=3600, check=False)
    ctx.stats['fulltext_backlog_curated'] = len(rows) if rc == 0 else 0
    if rc != 0:
        ctx.degrade('存量全文深度提炼失败（exit=%s）' % rc)


def phase5b_abstract_curate(ctx):
    """只有摘要的论文：摘要级提炼（2026-12 第五轮）。

    没有全文时不再"什么都不产出"：从 PubMed 摘要抽结论句与物种，写入
    `**来源类型**: 摘要`，证据与综述里标"摘要级"。全文到位后被深度提炼覆盖。
    """
    limit = int(_fulltext_cfg('abstract_curate_max', 800) or 0)
    if limit <= 0:
        raise SkipStage('config fulltext.abstract_curate_max=0（已关闭）')
    rc = run_cmd(ctx, 'phase5b_abstract_curate',
                 [PYTHON, '-u', ctx.script('abstract_curate.py'), '--limit', str(limit), '--fetch-missing',
                  '--refresh-species', str(int(_fulltext_cfg('species_refresh_max', 1000) or 0))],
                 timeout=2400, check=False)
    if rc != 0:
        ctx.degrade('摘要级提炼失败（exit=%s）' % rc)


def phase5_deep_curate(ctx):
    dois = _today_dois(ctx)
    if not dois:
        raise SkipStage('今日无新增 DOI')
    tmp = os.path.join(BASE, '.temp_new_dois.txt')
    with open(tmp, 'w', encoding='utf-8') as fh:
        fh.write('\n'.join(dois))
    ctx.temp_files.append(tmp)
    run_cmd(ctx, 'phase5_deep_curate',
            [PDF_PYTHON, '-u', ctx.script('deep_curate_all.py'), '--dois', tmp],
            timeout=3600)
    curated = 0
    for path in ctx.today_pages:
        try:
            text = open(path, encoding='utf-8', errors='ignore').read()
        except Exception:
            continue
        if '**物种**:' in text and '### 核心发现' in text:
            curated += 1
    ctx.stats['curated_new'] = curated
    ctx.stats['curated_ratio'] = '%d/%d' % (curated, len(ctx.today_pages))
    ctx.log.info('  今日深度提炼 %d/%d 篇' % (curated, len(ctx.today_pages)))
    if ctx.today_pages and curated == 0:
        # 线上实测: 45 次运行中 30 次提炼 0 篇，但提交信息仍写 "curated X/Y"，
        # 读者无法区分"没有全文可提炼"与"提炼流程坏了"。必须显式降级记账。
        ctx.degrade('深度提炼 0/%d 篇（无全文或提炼失败）' % len(ctx.today_pages))
    elif ctx.today_pages and curated < len(ctx.today_pages):
        ctx.degrade('深度提炼仅覆盖 %d/%d 篇' % (curated, len(ctx.today_pages)))


def _today_page_paths(ctx):
    """当日概念页集合：优先用本次运行的导入结果，否则回落到磁盘。

    2026-11-03 第 9 轮修复：`--only phase5_5_purity` 这类定向补跑时
    ctx.today_pages 为空（它只在 phase3 导入后填充），两个闸门于是静默
    SKIP——"闸门改了但真实运行里没生效"正是这么来的。定向补跑必须扫磁盘。
    """
    if ctx.today_pages:
        return list(ctx.today_pages)
    try:
        return pages_created_on(ctx.today)
    except Exception:
        return []


def phase5_5_purity(ctx):
    """导入层纯度闸门（2026-11-02 新增，必须在 phase6 之前）。

    为什么不在 phase8_5 做：那里只打印告警、不移动页面，且排在
    synthesis/hypotheses 之后 —— 污染页早已产出证据、进入登记表与人工浏览。
    用户原话：「纯度闸门只在下载层，导入层没拦」，2026-11-02 的 156 篇里
    仍有肉鸡生产性能、4D 打印组织再生、人参外泌体治结肠炎等明显非植物论文。

    判定与 organism_scope.paper_scope_table 同源（label + method 两维），
    只移动 A 类（label=nonplant 且 method=False）；B 类零信号页仅写待审清单。
    """
    pages = _today_page_paths(ctx)
    if not pages:
        raise SkipStage('今日无新增页')
    run_cmd(ctx, 'phase5_5_purity',
            [PYTHON, '-u', ctx.script('quarantine_nonplant_pages.py'),
             '--date', ctx.today, '--apply'],
            timeout=600, check=False)
    tsv = os.path.join(BASE, '_review', 'nonplant_quarantine_%s.tsv' % ctx.today)
    n = 0
    if os.path.exists(tsv):
        with open(tsv, encoding='utf-8') as fh:
            n = max(0, sum(1 for _ in fh) - 1)
    ctx.stats['purity_quarantined'] = n
    if n:
        # TSV 记录的是"当日累计隔离"，多次运行会重复计数同一批页，
        # 因此措辞必须写"当日累计"，不能写成"本次隔离"。
        ctx.log.warn('  纯度闸门：当日累计隔离 %d 篇非植物页（已归档，可回滚）' % n)


def phase5_6_topic_quarantine(ctx):
    """主题越界回抓（2026-11-03 第 9 轮新增，紧接 phase5_5 之后）。

    phase5_5 只处理"研究对象不是植物"。它挡不住"研究的是植物，但科学问题
    不属于本库八个主题"的论文：鲜食微生物与沙门氏菌、茶多酚抑菌、苹果汁
    保鲜膜、酸性矿山废水、纳米塑料等。2026-11-03 当日 69 页里有 15 页属于
    这一类，自检 FAIL 的根因就在这里。

    判据与 pipeline_selfcheck.today_pages_scope 完全同源（直接 import
    organism_scope / topic_gate），只移动不删除，产物落入
    _review/archive/topic_<date>/，可整目录回滚。
    """
    pages = _today_page_paths(ctx)
    if not pages:
        raise SkipStage('今日无新增页')
    run_cmd(ctx, 'phase5_6_topic_quarantine',
            [PYTHON, '-u', ctx.script('quarantine_offtopic_pages.py'),
             '--date', ctx.today, '--apply'],
            timeout=900, check=False)
    tsv = os.path.join(BASE, '_review', 'topic_quarantine_%s.tsv' % ctx.today)
    n = 0
    if os.path.exists(tsv):
        with open(tsv, encoding='utf-8') as fh:
            n = max(0, sum(1 for _ in fh) - 1)
    ctx.stats['topic_quarantined'] = n
    if n:
        ctx.log.warn('  主题闸门：当日累计隔离 %d 篇非八主题页（已归档，可回滚）' % n)


def phase6_evidence(ctx):
    """证据对象与实体增量更新。

    2026-11-02 线上事故：全量重写在 9p 挂载（G:）上偶发超过 900s 被杀，
    导致当天 phase6 之后的全部阶段（关系、假设、校验、commit）都没有执行。
    证据层是派生数据、且脚本幂等，因此改为：
      1) 默认只处理最近 2 天改动过的概念页（--changed-only），实体页仍按全库索引聚合；
      2) 超时/失败重试一次；
      3) 仍失败则降级并继续，而不是让整条管线停摆。
    """
    cmd = [PYTHON, '-u', ctx.script('batch_evidence_objects.py'),
           '--changed-only', '--since-days', '2', '--report-orphans']
    last = None
    for attempt in (1, 2):
        try:
            run_cmd(ctx, 'phase6_evidence', cmd, timeout=1800, check=True)
            return
        except StageFailure as exc:
            last = exc
            ctx.log.warn('  phase6_evidence 第 %d 次尝试失败: %s' % (attempt, exc))
    ctx.degrade('证据对象更新失败（已重试 1 次）：%s；关系/假设层沿用上一版证据' % last)


def phase6a_nonplant_repair(ctx):
    """证据层非植物残留回抓（2026-11-02 第 25 轮接入）。

    为什么需要单独一步：phase5_5 闸门只拦"今日页面 → 证据"的主通路。
    repair_nonplant_import.py 早在第 24 轮就写好了，但**从未接入任何管线**
    （全仓 grep 只命中自身与一处注释），属于"写了不跑"。
    它负责两件事：
      1) drop 类（label=nonplant 且 method=False）论文残留的证据对象 → 归档；
      2) 对应概念页打 scope_status: excluded-nonplant + 顶部横幅（不移动页面，
         避免一次性打断大量链接）。
    不做的后果（线上实测）：孤儿证据虚高 281 条、人工浏览 KB 会看到肉鸡/
    结肠炎/4D 打印的断言。

    幂等且便宜：全库概念页索引 ~25s，无残留时 0 条。
    """
    rc = run_cmd(ctx, 'phase6a_nonplant_repair',
                 [PYTHON, '-u', ctx.script('repair_nonplant_import.py'), '--apply'],
                 timeout=600, check=False)
    if rc != 0:
        ctx.degrade('非植物证据回抓失败（exit=%s），孤儿证据统计可能虚高' % rc)


def phase6b_relationships(ctx):
    run_cmd(ctx, 'phase6b_relationships',
            [PYTHON, '-u', ctx.script('batch_relationships_v2.py')],
            timeout=600, check=False)


def _verified_generate(ctx, key, script, update_timeout, label, allow_degraded=True):
    """生成 → 校验 的两段式执行。

    之前这三步一律 check=False，导致"生成失败/生成了不自洽的页面"都能让流水线
    显示成功。现在把失败分成三档：
      - 退出码 1（--check 发现页面与证据不一致）→ degrade，不静默通过；
      - 退出码 2（--update 报 failures/degraded）→ degrade（可配置为致命）；
      - 退出码 >=3 / 超时 → StageFailure，由调度层报警。
    """
    pre = run_cmd(ctx, key + '_precheck',
                  [PYTHON, '-u', ctx.script(script), '--check'],
                  timeout=600, check=False)
    if pre == 1:
        ctx.degrade('%s：刷新前已存在不自洽页面（本次刷新会覆盖，但请核查历史原因）' % label)
    rc = run_cmd(ctx, key,
                 [PYTHON, '-u', ctx.script(script), '--update'],
                 timeout=update_timeout, check=False)
    if rc == 1:
        raise StageFailure('%s --update 失败（exit=1）' % label)
    if rc == 2 and not allow_degraded:
        raise StageFailure('%s --update 报告 degraded/failures（exit=2）' % label)
    if rc == 2:
        ctx.degrade('%s：部分页面降级输出（证据不足，已写诊断页）' % label)
    post = run_cmd(ctx, key + '_check',
                   [PYTHON, '-u', ctx.script(script), '--check'],
                   timeout=600, check=False)
    if post == 1:
        ctx.degrade('%s：刷新后仍有不自洽页面（校验未通过）' % label)
    return rc


def phase7_synthesis(ctx):
    _verified_generate(ctx, 'phase7_synthesis', 'batch_synthesis.py',
                       1200, '综合页刷新')
    # 正文重建（2026-11-03）：batch_synthesis 只重写统计块与范围句，
    # 正文仍是历史手写/旧 LLM 内容，会出现“数字新、正文旧”。
    # 这一步按当前证据确定性重建 8 页正文，并把旧正文归档到
    # _review/synthesis_legacy_<date>/。不进此步的话，#5 的修复次日就会被覆盖回去。
    rc = run_cmd(ctx, 'phase7b_synthesis_body',
                 [PYTHON, '-u', ctx.script('rebuild_synthesis_body.py'), '--apply'],
                 timeout=900, check=False)
    if rc != 0:
        ctx.degrade('综合页正文重建失败（rc=%d）' % rc)


def phase8_hypotheses(ctx):
    _verified_generate(ctx, 'phase8_hypotheses', 'batch_hypotheses.py',
                       900, '假说与研究方案生成')


def phase8_5_pollution(ctx):
    try:
        from theme_filter import is_relevant_plant_paper
    except Exception as exc:
        raise SkipStage('theme_filter 不可用: %s' % exc)
    try:
        from purity_gate import classify_page as _classify_page
    except Exception:
        _classify_page = None
    flagged = []
    suspect = []
    for path in ctx.today_pages:
        try:
            content = open(path, encoding='utf-8', errors='ignore').read(3000)
        except Exception:
            continue
        tm = re.search(r'^#\s+(.+)$', content, re.M)
        title = tm.group(1).strip() if tm else ''
        am = re.search(r'## 摘要\s*\n+(.*?)(?=\n##|\Z)', content, re.DOTALL)
        abstract = re.sub(r'\s+', ' ', am.group(1)) if am else ''
        jm = re.search(r'期刊\*\*:?\s*(.+)', content)
        journal = re.sub(r'\*\*DOI\*\*.*', '', jm.group(1)).split('(')[0].strip() if jm else ''
        if not title and not abstract:
            continue
        ok, why = is_relevant_plant_paper(title, abstract, journal)
        if _classify_page is not None:
            verdict, preasons = _classify_page(path)
            if verdict == 'nonplant':
                flagged.append((os.path.basename(path),
                                'nonplant:' + ','.join(preasons[:2]), title[:50]))
                continue
            if verdict == 'suspect':
                suspect.append((os.path.basename(path), ','.join(preasons[:2]), title[:50]))
                continue
        if not ok:
            flagged.append((os.path.basename(path), why, title[:50]))
    ctx.stats['pollution_flagged'] = len(flagged)
    ctx.stats['purity_suspect'] = len(suspect)
    if suspect:
        ctx.log.warn('  纯度待审：%d 篇信号冲突（已导入，需人工确认）' % len(suspect))
        for name, why, title in suspect:
            ctx.log.warn('    [%s] %s' % (why[:26], title))
    if flagged:
        ctx.log.warn('  污染自检：%d 篇被标非植物，需人工复核' % len(flagged))
        for name, why, title in flagged:
            ctx.log.warn('    [%s] %s' % (why[:26], title))
    else:
        ctx.log.info('  污染自检通过：0 篇被标非植物')


def phase8_6_registry(ctx):
    run_cmd(ctx, 'phase8_6_registry',
            [PDF_PYTHON, '-u', ctx.script('pdf_concept_registry.py'),
             '--concepts', CONCEPTS_DIR, '--pdfs', PDF_DIR,
             '--out-dir', os.path.join(RAW_DIR, 'papers', 'maps')],
            timeout=900, check=False)


def phase8_7_validate(ctx):
    """知识库体检：只读，发现问题只记录不阻断当日更新。

    两个互补的检查：
      1. validate_kb.py      —— 全库结构（断链/字段/占位符/覆盖率）
      2. batch_synthesis.py --check —— synthesis 页面的数字自洽性
         （frontmatter 与正文计数必须同源；不得残留占位符或拼接残骸）
    """
    script = ctx.script('validate_kb.py')
    if not os.path.exists(script):
        raise SkipStage('validate_kb.py 不存在')
    rc = run_cmd(ctx, 'phase8_7_validate', [PYTHON, '-u', script], timeout=900, check=False)
    if rc != 0:
        ctx.log.warn('体检未通过（见上方输出），已记录但不阻断流水线')

    synth = ctx.script('batch_synthesis.py')
    if os.path.exists(synth):
        rc2 = run_cmd(ctx, 'phase8_7_validate', [PYTHON, '-u', synth, '--check'],
                      timeout=900, check=False)
        if rc2 != 0:
            ctx.log.warn('synthesis 页面存在数字不一致/占位符残留（见上方输出），已记录但不阻断')
    return rc


def phase8_8_titles(ctx):
    """H1 标题修复（2026-11-03 第 9 轮）。

    为什么需要独立一步：phase8_7 只做只读体检，标题坏了没人修；而标题是
    Obsidian 里唯一可见的入口。这里用 frontmatter 的 title 回填 H1，
    只用已有元数据、不造句；确实补不上的登记 title_status: unresolved。
    """
    script = ctx.script('repair_page_titles.py')
    if not os.path.exists(script):
        raise SkipStage('repair_page_titles.py 不存在')
    run_cmd(ctx, 'phase8_8_titles', [PYTHON, '-u', script,
                                     '--date', ctx.today, '--apply'],
            timeout=900, check=False)


def phase9_translate(ctx):
    script = ctx.script('batch_translate_metabolism.py')
    if not os.path.exists(script):
        raise SkipStage('batch_translate_metabolism.py 不存在')
    rc = run_cmd(ctx, 'phase9_translate', [PYTHON, '-u', script, '--today'],
                 timeout=1200, check=False)
    # 2026-12-14：MyMemory 全部失败时脚本以前也 exit=0，阶段显示成功（实为 0/28）。
    if rc == 3:
        ctx.degrade('标题翻译 0 成功（MyMemory 不可用、无 LLM 后备；中文别名今日未更新）')
    elif rc != 0:
        ctx.degrade('标题翻译失败（exit=%s）' % rc)


def phase8_9_stats(ctx):
    """文献统计报表 + 知识点梳理（2026-12 新增，只读知识库，产物落 reports/）。"""
    rc1 = run_cmd(ctx, 'phase8_9_stats',
                  [PYTHON, '-u', ctx.script('literature_stats.py')],
                  timeout=900, check=False)
    rc2 = run_cmd(ctx, 'phase8_9_digest',
                  [PYTHON, '-u', ctx.script('knowledge_digest.py')],
                  timeout=900, check=False)
    rc3 = run_cmd(ctx, 'phase8_9_synthesis',
                  [PYTHON, '-u', ctx.script('knowledge_synthesis.py')],
                  timeout=1800, check=False)
    rc4 = run_cmd(ctx, 'phase8_9_theme_gaps',
                  [PYTHON, '-u', ctx.script('theme_gaps.py')],
                  timeout=900, check=False)
    rc5 = run_cmd(ctx, 'phase8_9_fulltext_gaps',
                  [PYTHON, '-u', ctx.script('fulltext_gaps.py')],
                  timeout=900, check=False)
    if rc1 or rc2 or rc3 or rc4 or rc5:
        ctx.degrade('统计/知识梳理报表生成失败（stats rc=%d, digest rc=%d, synthesis rc=%d, gaps rc=%d, '
                    'fulltext_gaps rc=%d）' % (rc1, rc2, rc3, rc4, rc5))


QSTART = '<!-- QUARANTINE:START -->'
QEND = '<!-- QUARANTINE:END -->'


def _read_tsv_rows(path, ncol):
    rows = []
    if not os.path.exists(path):
        return rows
    with open(path, encoding='utf-8') as fh:
        head = fh.readline()
        for line in fh:
            parts = line.rstrip('\n').split('\t')
            if len(parts) >= 2:
                rows.append(parts[:ncol] + [''] * (ncol - len(parts[:ncol])))
    return rows


def append_quarantine_block(ctx):
    """把当日隔离结果写进 daily_report.md（2026-11-03 第 9 轮）。

    为什么必须写进报告：日报此前只在导入时记账，隔离发生在导入之后，
    于是"已导入"的坏页被移走后报告仍显示"待审已导入"，读者无法判断
    到底有没有处置。这里按当日两份 TSV（非植物 / 主题越界）汇总。
    """
    report = os.path.join(BASE, 'daily_report.md')
    if not os.path.exists(report):
        return
    nonplant = _read_tsv_rows(os.path.join(
        BASE, '_review', 'nonplant_quarantine_%s.tsv' % ctx.today), 5)
    topic = _read_tsv_rows(os.path.join(
        BASE, '_review', 'topic_quarantine_%s.tsv' % ctx.today), 4)
    lines = [QSTART, '', '## 当日隔离与回抓（自动生成）', '']
    lines.append('| 类别 | 篇数 | 归档位置 |')
    lines.append('|---|---:|---|')
    lines.append('| 非植物研究对象（phase5_5） | %d | `_review/archive/nonplant_%s/` |'
                 % (len(nonplant), ctx.today))
    lines.append('| 非八主题（phase5_6） | %d | `_review/archive/topic_%s/` |'
                 % (len(topic), ctx.today))
    lines.append('')
    if topic:
        lines.append('### 非八主题隔离明细')
        lines.append('')
        for r in topic:
            lines.append('- `%s` — %s' % (r[0], r[1]))
        lines.append('')
    if nonplant:
        lines.append('### 非植物隔离明细')
        lines.append('')
        for r in nonplant:
            lines.append('- `%s` %s — %s' % (r[4], r[0], r[3]))
        lines.append('')
    lines.append('> 隔离=移动到 `_review/archive/` 下按日期分目录，未删除、可整目录回滚；'
                 '证据对象同步归档。')
    lines.append('')
    lines.append(QEND)
    block = '\n'.join(lines)

    with open(report, encoding='utf-8') as fh:
        text = fh.read()
    import re as _re
    if QSTART in text and QEND in text:
        text = _re.sub(_re.escape(QSTART) + r'.*?' + _re.escape(QEND), block, text, flags=_re.S)
    else:
        text = text.rstrip() + '\n\n' + block + '\n'
    with open(report, 'w', encoding='utf-8', newline='\n') as fh:
        fh.write(text)
    ctx.log.info('  隔离登记：非植物 %d 篇，非八主题 %d 篇' % (len(nonplant), len(topic)))


def phase9_5_selfcheck(ctx):
    """运行后闭环自检（2026-11-03 第 9 轮新增，排在翻译之后、git 之前）。

    为什么必须进流水线：前面已多次出现"脚本改了、日报还是老文案"的事故，
    根因是没有人真的在真实运行里看见结果。把 7 项检查（闸门回放、当日越界
    复查、文献类型分层、综合/假说证据一致、标题异常、证据类型完整性、日报
    计数诚实性）挂到日报末尾，第二天的 08:00 运行会自己证明闸门是否生效。
    """
    try:
        append_quarantine_block(ctx)
    except Exception as exc:
        ctx.log.warn('  隔离登记写入失败（不阻断）：%s' % exc)
    script = ctx.script('pipeline_selfcheck.py')
    if not os.path.exists(script):
        raise SkipStage('pipeline_selfcheck.py 不存在')
    # --strict：有 FAIL 就以非 0 退出，才能被下面的 degrade 捕获；
    # 旧版不带 --strict 时脚本恒返回 0，FAIL 只写进报表末尾，cron 永远看不到。
    rc = run_cmd(ctx, 'phase9_5_selfcheck', [PYTHON, '-u', script, '--strict'],
                 timeout=1800, check=False)
    if rc != 0:
        ctx.degrade('闭环自检存在 FAIL 项（详见 daily_report.md 末段）')
    return rc


# 不进版本库的路径（其余一律提交）。2026-12-14：原来的"提交白名单"每加一个新产物目录
# 就漏一次（真实运行：提交后仍有 59 项未提交），改为"全部提交 + 显式排除清单"。
# 排除清单只放运行时状态、缓存与临时文件；大文件/PDF 仍由知识库自己的 .gitignore 管。
GIT_EXCLUDE = ('.pipeline_state', '.pipeline_state/*', 'logs', 'logs/*', '*.tmp', '*.lock',
               '*.swp', '*~', '.env', '.env.*', '*.sqlite', '*.sqlite-journal', '__pycache__',
               '*/__pycache__/*', '*.pyc', '.DS_Store', '.obsidian/workspace*', '_review/backup/*')


def _git_excluded(path):
    import fnmatch
    path = path.rstrip('/')
    top = path.split('/', 1)[0]
    return any(fnmatch.fnmatch(path, pat) or fnmatch.fnmatch(top, pat) for pat in GIT_EXCLUDE)


def git_dirty_paths(cwd=BASE):
    """git status 中所有未提交路径（已排除 .gitignore 命中的），-z 格式避免中文/空格路径被转义。"""
    out = subprocess.run(['git', 'status', '--porcelain', '-z', '--untracked-files=normal'],
                         cwd=cwd, capture_output=True).stdout.decode('utf-8', 'replace')
    items = out.split('\0')
    paths, i = [], 0
    while i < len(items):
        ent = items[i]
        i += 1
        if len(ent) < 4:
            continue
        code, path = ent[:2], ent[3:]
        if code[0] in 'RC':          # 重命名/复制：下一项是原路径，一并暂存（删除侧）
            if i < len(items) and items[i]:
                paths.append(items[i])
            i += 1
        paths.append(path)
    return list(dict.fromkeys(paths))


def git_commit(ctx):
    if not os.path.isdir(os.path.join(BASE, '.git')):
        raise SkipStage('非 git 仓库')
    # 2026-12-14：被杀的进程会留下 .git/index.lock，之后每次 git add 都失败、改动越积越多。
    lock = os.path.join(BASE, '.git', 'index.lock')
    if os.path.exists(lock):
        age = time.time() - os.path.getmtime(lock)
        running = subprocess.run(['ps', '-eo', 'comm'], capture_output=True, text=True).stdout
        if age > 600 and not any(ln.strip() == 'git' for ln in running.splitlines()):
            os.remove(lock)
            ctx.log.warn('  删除失效的 .git/index.lock（%.0f 分钟前遗留，无 git 进程）' % (age / 60))
        else:
            ctx.degrade('存在 .git/index.lock（%.0f 分钟前，可能有 git 在运行），本次不提交' % (age / 60))
            raise SkipStage('index.lock 存在')
    dirty = git_dirty_paths()
    take = [p for p in dirty if not _git_excluded(p)]
    skipped = [p for p in dirty if _git_excluded(p)]
    if skipped:
        ctx.log.info('  按排除清单不提交 %d 项（运行状态/缓存/临时文件），例：%s'
                     % (len(skipped), ', '.join(skipped[:5])))
    if not take:
        raise SkipStage('无待提交变更')
    if len(take) > 3000:
        # 治理保护：单次提交超过 3000 个路径说明前面积压未提交，需人工分批。
        raise RuntimeError('待提交路径 %d 超过阈值 3000：先运行 python tools/git_doctor.py --commit '
                           '按目录分批提交积压改动' % len(take))
    # -A: 必须能暂存删除；分批避免命令行过长。
    for i in range(0, len(take), 200):
        run_cmd(ctx, 'git_commit', ['git', 'add', '-A', '--'] + take[i:i + 200], timeout=600)
    status = subprocess.run(['git', 'diff', '--cached', '--name-only'],
                            cwd=BASE, capture_output=True, text=True)
    if not (status.stdout or '').strip():
        raise SkipStage('无待提交变更')
    msg = 'daily: %s — %s new papers, curated %s' % (
        ctx.today, ctx.stats.get('new_pages', 0), ctx.stats.get('curated_ratio', '0/0'))
    # 提交信息必须反映真实质量：0/N 提炼不能写得像正常完成。
    if ctx.stats.get('degraded'):
        msg += ' [degraded: %d]' % len(ctx.stats['degraded'])
    staged_count = sum(1 for ln in status.stdout.splitlines() if ln.strip())
    run_cmd(ctx, 'git_commit', ['git', 'commit', '-m', msg, '--no-verify'], timeout=300)
    ctx.stats['git_committed'] = True
    ctx.stats['git_staged'] = staged_count
    # 提交后闭环校验：排除清单之外不应再有残留；有就是真问题（如 add 失败、文件被并发改写）。
    residual = [p for p in git_dirty_paths() if not _git_excluded(p)]
    ctx.stats['git_residual'] = len(residual)
    if residual:
        ctx.log.warn('  提交后仍有 %d 项未提交变更（排除清单之外）：' % len(residual))
        for ln in residual[:12]:
            ctx.log.warn('    ' + ln)
        ctx.degrade('git 提交后仍有 %d 项未提交变更（例：%s）' % (len(residual), ', '.join(residual[:3])))
    else:
        ctx.log.info('  提交后工作区干净（排除清单内 %d 项不计）' % len(skipped))


def _proxy_env():
    """git push 的代理环境（显式开启，不再默认猜测）。

    旧实现：只要没设 HTTPS_PROXY，就把"默认网关:7897"（WSL + Windows Clash 的个人
    配置）强行设成代理 —— 换到任何其他机器都会让 git push 必然失败。
    现在：
      * KB_GIT_PROXY=http://host:port   → 使用该代理；
      * KB_GIT_PROXY=wsl-gateway[:port] → 动态解析 WSL 默认网关（旧行为，端口默认 7897）；
      * 未设置 → 原样使用当前环境。
    """
    env = dict(os.environ)
    want = os.environ.get('KB_GIT_PROXY', '').strip()
    if not want or env.get('HTTPS_PROXY') or env.get('https_proxy'):
        return env
    proxy = want
    if want.startswith('wsl-gateway'):
        port = want.split(':', 1)[1] if ':' in want else '7897'
        gw = ''
        try:
            route = subprocess.run(['ip', 'route'], capture_output=True,
                                   text=True, timeout=10).stdout
        except Exception:
            route = ''
        for line in (route or '').splitlines():
            if line.startswith('default'):
                parts = line.split()
                if len(parts) > 2:
                    gw = parts[2]
                    break
        if not gw:
            return env
        proxy = 'http://%s:%s' % (gw, port)
    for k in ('HTTPS_PROXY', 'HTTP_PROXY', 'ALL_PROXY',
              'https_proxy', 'http_proxy', 'all_proxy'):
        env[k] = proxy
    return env


def _report_append_notice(ctx, text):
    """把收尾阶段（git_push）的问题追加到日报末尾。

    日报正文由 phase9_5_selfcheck 生成，早于 git_commit/git_push，因此推送失败
    无法通过 ctx.degrade 进入当天日报。这里直接追加，保证失败在日报里可见，
    而不是只躺在 logs/pipeline/ 里。
    """
    path = os.path.join(BASE, 'daily_report.md')
    marker = '<!-- postrun-notice -->'
    try:
        with open(path, encoding='utf-8', errors='ignore') as fh:
            body = fh.read()
    except OSError:
        return
    if marker in body:
        body = body.split(marker)[0].rstrip() + '\n'
    stamp = datetime.now().strftime('%Y-%m-%d %H:%M')
    body += '\n%s\n## ⚠ 收尾阶段未完成（%s）\n\n%s\n' % (marker, stamp, text)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8', newline='\n') as fh:
        fh.write(body)
    os.replace(tmp, path)


def git_push(ctx):
    if not ctx.stats.get('git_committed'):
        raise SkipStage('本次未产生提交')
    env = _proxy_env()
    if env.get('HTTPS_PROXY'):
        ctx.log.info('  git push 使用代理 %s' % env['HTTPS_PROXY'])
    # 2026-12-14：推送重试。网络抖动（RPC failed / curl 28 / 超时）是最常见的失败原因，
    # 重试 3 次（间隔 15s、60s）；被远端拒绝（non-fast-forward）重试无用，直接报告。
    delays = [int(x) for x in os.environ.get('KB_GIT_PUSH_RETRY_DELAYS', '15,60').split(',') if x.strip()]
    rc = None
    for attempt in range(len(delays) + 1):
        try:
            rc = run_cmd(ctx, 'git_push', ['git', 'push'], timeout=600, check=False, env=env)
        except StageFailure as exc:          # 超时
            rc = 124
            ctx.log.warn('  git push 第 %d 次超时: %s' % (attempt + 1, exc))
        if rc == 0:
            break
        try:
            tail = open(os.path.join(ctx.log.run_dir, 'git_push.out'), encoding='utf-8',
                        errors='replace').read()[-3000:]
        except OSError:
            tail = ''
        if re.search(r'non-fast-forward|\[rejected\]|fetch first', tail):
            ctx.log.warn('  远端有本地没有的提交（non-fast-forward），重试无用：需先 git pull --rebase 后再推')
            break
        if attempt < len(delays):
            ctx.log.warn('  git push 失败（exit=%s），%ds 后第 %d 次重试' % (rc, delays[attempt], attempt + 2))
            time.sleep(delays[attempt])
    # 2026-11-17 修复「假绿」：此前 check=False 且不看返回码，推送失败
    # （日志里同时出现 "RPC failed; curl 28" 与 "Everything up-to-date"）
    # 仍被记成 ok，导致「每天提交、实际没推上去」长期无人发现。
    head = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=BASE,
                          capture_output=True, text=True).stdout.strip()
    # 旧实现写死 origin/main：分支叫 master 或远端不叫 origin 时恒判失败。
    remote = subprocess.run(['git', 'rev-parse', '@{u}'], cwd=BASE,
                            capture_output=True, text=True).stdout.strip()
    pushed = (rc == 0 and bool(head) and head == remote)
    ctx.stats['git_push_rc'] = rc
    ctx.stats['git_pushed'] = pushed
    if not pushed:
        detail = ('git push 未把当日提交送上远端：exit=%d，HEAD=%s，upstream=%s。'
                  '当日知识未进入 GitHub 版本历史，违反可回滚前提。'
                  '日志目录：%s'
                  % (rc, head[:10] or '?', remote[:10] or '?', ctx.log.run_dir))
        ctx.degrade(detail)
        _report_append_notice(ctx, detail)
        raise StageFailure('git push 失败（exit=%d）' % rc)
    ctx.log.info('  git push 已确认：HEAD == upstream (%s)' % head[:10])


class SkipStage(Exception):
    """阶段被有意跳过（非失败）。"""


def page_created(path):
    try:
        head = open(path, encoding='utf-8', errors='ignore').read(1200)
    except Exception:
        return ''
    m = re.search(r'^created:\s*(\d{4}-\d{2}-\d{2})', head, re.M)
    return m.group(1) if m else ''


def pages_created_on(day):
    """返回 frontmatter created 日期等于 day 的概念页（回放/补跑共用）。"""
    return sorted(p for p in snapshot_pages() if page_created(p) == day)


def _today_dois(ctx):
    dois = []
    for path in ctx.today_pages:
        doi = page_doi(path)
        if doi and doi not in dois:
            dois.append(doi)
    return dois


def _hypotheses_enabled():
    try:
        import lit_config
        return lit_config.hypotheses_mode() == 'enabled'
    except Exception:
        return False


def build_stages(args):
    return [
        Stage('phase3_pubmed', 'PubMed 主题×物种检索与导入', phase3_pubmed,
              1800, True, ('daily_update.py',)),
        Stage('phase3b_multisource', 'OpenAlex/Crossref 补充检索与导入', phase3b_multisource,
              900, False, ('multi_source_search.py',)),
        Stage('phase3c_journal', '白名单期刊×主题双限定检索', phase3c_journal,
              2400, False, ('journal_focus_search.py',)),
        Stage('phase4_fulltext', '当日新增全文获取（Europe PMC/OA/预印本/TDM/机构）', phase4_fulltext,
              4800, False, ('download_epmc.py', 'fulltext_locate.py'), when=lambda c: c.has_new),
        Stage('phase4c_merge', 'daily_new 归并去重', phase4c_merge,
              600, True, (), when=lambda c: c.has_new),
        Stage('phase4d_backlog', '存量全文补齐（投放目录 + 缺口重试）+ 深度提炼', phase4d_backlog,
              5400, False, ('fulltext_locate.py', 'fulltext_inbox.py', 'deep_curate_all.py')),
        Stage('phase5_deep_curate', '当日新增文献深度提炼', phase5_deep_curate,
              3600, True, ('deep_curate_all.py',), when=lambda c: c.has_new),
        Stage('phase5b_abstract_curate', '无全文文献摘要级提炼（降级）', phase5b_abstract_curate,
              2400, False, ('abstract_curate.py',)),
        # 2026-11-03：去掉 when=has_new。定向补跑(--only)时 has_new 恒为 False，
        # 闸门会被无声跳过；是否执行改由函数内部按磁盘当日页面判断。
        Stage('phase5_5_purity', '导入层纯度闸门（非植物隔离）', phase5_5_purity,
              600, True, ('quarantine_nonplant_pages.py',)),
        Stage('phase5_6_topic_quarantine', '主题越界回抓（非八主题隔离）',
              phase5_6_topic_quarantine, 1200, False,
              ('quarantine_offtopic_pages.py',)),
        Stage('phase6_evidence', '证据对象与实体增量更新', phase6_evidence,
              1800, False, ('batch_evidence_objects.py',)),
        Stage('phase6a_nonplant_repair', '非植物证据残留回抓（打标+归档）',
              phase6a_nonplant_repair, 600, False,
              ('repair_nonplant_import.py',)),
        Stage('phase6b_relationships', '关系层增量生成', phase6b_relationships,
              600, False, ('batch_relationships_v2.py',)),
        Stage('phase7_synthesis', '综合页增量刷新', phase7_synthesis,
              2100, False, ('batch_synthesis.py', 'rebuild_synthesis_body.py')),
        # 2026-12：共现假说层默认冻结（config knowledge.hypotheses），由
        # reports/synthesis/ 的"开放问题"替代；--only phase8_hypotheses 仍可手动跑。
        Stage('phase8_hypotheses', '假说与研究方案生成（默认冻结）', phase8_hypotheses,
              900, False, ('batch_hypotheses.py',),
              default_enabled=_hypotheses_enabled()),
        Stage('phase8_5_pollution', '当日新增页污染自检', phase8_5_pollution,
              300, True, ()),
        Stage('phase8_6_registry', 'PDF↔概念页溯源登记表', phase8_6_registry,
              900, False, ('pdf_concept_registry.py',)),
        Stage('phase8_7_validate', '知识库结构体检 + 综合页自洽（只读）', phase8_7_validate,
              900, False, ('validate_kb.py',)),
        Stage('phase8_8_titles', 'H1 标题修复（回填/登记待补）',
              phase8_8_titles, 900, False,
              ('repair_page_titles.py',)),
        Stage('phase8_9_stats', '文献统计报表 + 知识点梳理（reports/）',
              phase8_9_stats, 1800, False,
              ('literature_stats.py', 'knowledge_digest.py', 'knowledge_synthesis.py', 'theme_gaps.py',
               'fulltext_gaps.py')),
        Stage('phase9_translate', '标题翻译与交叉引用（可选）', phase9_translate,
              1200, False, ('batch_translate_metabolism.py',)),
        Stage('phase9_5_selfcheck', '运行后闭环自检（写入日报）',
              phase9_5_selfcheck, 1800, False,
              ('pipeline_selfcheck.py',)),
        Stage('git_commit', '提交知识层变更', git_commit, 300, False, ()),
        Stage('git_push', '推送远端', git_push, 600, False, ()),
    ]


# ────────────────────────────── 预检 ──────────────────────────────
def capability_limits():
    """能力缺口清单（不阻断运行）。返回 [{'key','what','impact','fix':[...]}]。"""
    import lit_config
    out = []
    if not lit_config.contact_email():
        out.append({'key': 'contact_email',
                    'what': '未设置联系邮箱',
                    'impact': 'Unpaywall 开放获取通道全部被拒（它要求 email 参数），全文率被锁在 Europe PMC 能给的范围；'
                              'NCBI/Crossref 也按匿名请求限速',
                    'fix': ['export KB_CONTACT_EMAIL=you@your-institution.edu   （写进 cron/计划任务的环境）',
                            '或在 config/search.yaml 顶层加一行  contact_email: you@your-institution.edu']})
    inst = any(os.environ.get(k, '').strip() for k in
               ('KB_EZPROXY_PREFIX', 'KB_FULLTEXT_PROXY', 'KB_FULLTEXT_COOKIES', 'KB_FULLTEXT_INBOX',
                'KB_ELSEVIER_API_KEY', 'KB_WILEY_TDM_TOKEN', 'KB_TDM_HEADERS_FILE'))
    inbox = os.path.join(RAW_DIR, 'papers', 'inbox')
    if not inst and not (os.path.isdir(inbox) and any(n.lower().endswith('.pdf') for n in os.listdir(inbox))):
        out.append({'key': 'subscription_fulltext',
                    'what': '订阅期刊没有全文通道（未配置机构访问 / TDM 令牌，投放目录为空）',
                    'impact': '非开放获取论文只能做摘要级提炼；这部分通常占缺口的大头（见 reports/fulltext_gaps.md）',
                    'fix': ['把图书馆下载的 PDF 放进 raw/papers/inbox/（文件名随意，按 DOI/标题自动匹配）',
                            '或 export KB_FULLTEXT_INBOX=~/Zotero/storage   （只复制不改动）',
                            '或 export KB_EZPROXY_PREFIX="https://login.ezproxy.<学校>.edu/login?url="'
                            ' 与 KB_FULLTEXT_COOKIES=~/cookies.txt（遵守所在机构的订阅许可）',
                            '或申请出版商 TDM 令牌：KB_ELSEVIER_API_KEY / KB_WILEY_TDM_TOKEN']})
    try:
        import llm_extract
        llm_ok = llm_extract.available()
    except RuntimeError:          # llm.enabled=true 却没有凭据：这是配置错误，交给预检报失败
        raise
    except Exception:
        llm_ok = False
    if not llm_ok:
        out.append({'key': 'llm',
                    'what': '未启用 LLM 结构化抽取（无 Anthropic 凭据 / 未安装 anthropic / llm.enabled=false）',
                    'impact': '深度提炼用正则信号句，分不清"本文证明 / 作者推测"；知识综述只能用规则法（仅作线索）',
                    'fix': ['pip install anthropic',
                            'ant auth login   （浏览器登录 Claude Console；或 export ANTHROPIC_API_KEY=sk-ant-...）',
                            '先在 config/search.yaml 把 llm.max_papers_per_run 设为 10 试跑几天，控制成本']})
    return out


def preflight(ctx, stages, args):
    problems = []
    warnings = []
    for key in ('concepts', 'evidence', 'entities', 'relationships', 'synthesis',
                'hypotheses', 'research-programs'):
        if not os.path.isdir(os.path.join(BASE, key)):
            warnings.append('目录缺失，将自动创建: %s' % key)
    only = {x.strip() for x in (args.only or '').split(',') if x.strip()}
    skip = {x.strip() for x in (args.skip or '').split(',') if x.strip()}
    for stage in stages:
        if not _selected(stage, args, only, skip):
            continue
        for dep in stage.needs:
            if not os.path.exists(os.path.join(SCRIPTS, dep)):
                msg = '%s: 缺少依赖脚本 scripts/%s' % (stage.key, dep)
                (problems if stage.required else warnings).append(msg)
    probe = subprocess.run([PDF_PYTHON, '-c', 'import fitz'],
                           capture_output=True, text=True)
    if probe.returncode != 0:
        msg = ('深度提炼依赖 PyMuPDF(fitz)，但 %s 无法 import（pip install PyMuPDF，'
               '或用 --pdf-python / KB_PDF_PYTHON 指定解释器）' % PDF_PYTHON)
        needs_pdf = any(_selected(s, args, only, skip) and s.key in ('phase5_deep_curate', 'phase4d_backlog')
                        for s in stages)
        (problems if needs_pdf else warnings).append(msg)
    try:
        import lit_config
        lit_config.load()
        limits = capability_limits()
        ctx.stats['capability_limits'] = [x['key'] for x in limits]
    except Exception as exc:
        problems.append('配置无效: %s' % exc)
        limits = []
    if os.path.abspath(BASE) == os.path.abspath(os.path.dirname(SCRIPT_DIR)) \
            and not os.environ.get('KB_BASE'):
        warnings.append('未设置 KB_BASE，知识库将写在代码仓库根目录 %s' % BASE)
    try:
        import theme_filter  # noqa: F401
        import species_registry  # noqa: F401
    except Exception as exc:
        problems.append('防污染模块导入失败: %s' % exc)
    # 2026-11-17：raw/papers/all_pdfs 已改为指向外置归档（H:\hermes_archive）
    # 的目录联接，用于给 99% 占用的 G: 腾空间。移动硬盘未插上时必须显式降级，
    # 不能让「PDF 目录不存在」被静默当成「今天没有 PDF」，也不能直接崩。
    try:
        n_pdf = len([n for n in os.listdir(PDF_DIR) if n.lower().endswith('.pdf')])
    except OSError as exc:
        n_pdf = -1
        warnings.append('PDF 归档目录不可达（%s）：%s —— 全文/深度提炼阶段将无素材，'
                        '若为外置归档请确认已插上并挂载' % (PDF_DIR, exc))
    else:
        if n_pdf == 0:
            warnings.append('PDF 归档目录为空：%s' % PDF_DIR)
        else:
            ctx.log.info('PDF 归档目录可达：%d 个 PDF（%s）' % (n_pdf, PDF_DIR))
    for item in warnings:
        ctx.log.warn('预检: ' + item)
    if limits:
        # 2026-12-14：这两项决定"深度"的物理上限（全文率、论断质量），以前只是一行 warn，
        # 夹在十几行日志里没人看见。改成醒目块 + 写进 summary（日报自检"能力配置"项读取）。
        ctx.log.warn('!' * 62)
        ctx.log.warn('!! 能力受限 %d 项：流水线照常运行，但下面这些决定了全文率与提炼深度的上限' % len(limits))
        for i, x in enumerate(limits, 1):
            ctx.log.warn('!! %d. %s' % (i, x['what']))
            ctx.log.warn('!!    影响：%s' % x['impact'])
            for step in x['fix']:
                ctx.log.warn('!!    设置：%s' % step)
        ctx.log.warn('!' * 62)
    if problems:
        for item in problems:
            ctx.log.error('预检失败: ' + item)
        return False
    ctx.log.info('预检通过（BASE=%s, pdf_python=%s）' % (BASE, PDF_PYTHON))
    return True


def ensure_dirs():
    for path in (CONCEPTS_DIR, EVIDENCE_DIR, ENTITIES_DIR, RELATIONSHIPS_DIR,
                 SYNTHESIS_DIR, HYPOTHESES_DIR, PROGRAMS_DIR):
        os.makedirs(path, exist_ok=True)
    try:
        os.makedirs(PDF_DIR, exist_ok=True)
    except OSError:
        # PDF_DIR 可能是指向外置归档的 junction；归档未挂载时不要在这里炸掉，
        # 由 preflight 记 WARNING、由阶段自身降级。
        pass


# ────────────────────────────── 主流程 ──────────────────────────────
def parse_args(argv=None):
    ap = argparse.ArgumentParser(
        description='PlantSciKB 每日文献流水线（单一入口）',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='示例:\n'
               '  python3 scripts/daily_full_pipeline.py --dry-run\n'
               '  python3 scripts/daily_full_pipeline.py --only phase3_pubmed,phase5_deep_curate\n'
               '  python3 scripts/daily_full_pipeline.py --resume\n')
    ap.add_argument('--dry-run', action='store_true', help='只打印阶段计划，不执行')
    ap.add_argument('--list-stages', action='store_true', help='列出全部阶段后退出')
    ap.add_argument('--only', help='仅运行指定阶段（逗号分隔）')
    ap.add_argument('--skip', help='跳过指定阶段（逗号分隔）')
    ap.add_argument('--from', dest='from_stage', help='从指定阶段开始')
    ap.add_argument('--resume', action='store_true', help='跳过当日已成功的阶段')
    ap.add_argument('--keep-going', action='store_true', help='必需阶段失败后继续执行后续阶段')
    ap.add_argument('--lookback-days', type=int, default=1,
                    help='检索回溯天数（默认 1 天；补漏请显式给大值或用 --backfill）')
    ap.add_argument('--backfill', action='store_true',
                    help='回溯补漏模式：lookback 取 --backfill-days（默认 1095 天）')
    ap.add_argument('--backfill-days', type=int, default=1095,
                    help='--backfill 使用的回溯天数（默认 1095）')
    ap.add_argument('--phase3-timeout', type=int, default=3600,
                    help='PubMed 检索导入阶段超时秒数（默认 3600）')
    ap.add_argument('--max-papers', type=int, default=50, help='每通道最大导入数（默认 50）')
    ap.add_argument('--python', default=PYTHON, help='通用 Python 解释器')
    ap.add_argument('--pdf-python', default=PDF_PYTHON, help='带 PyMuPDF 的解释器')
    ap.add_argument('--no-git', action='store_true', help='不提交、不推送')
    ap.add_argument('--no-push', action='store_true', help='提交但不推送')
    ap.add_argument('--force-phase3c', action='store_true', help='忽略 .phase3c_disable')
    ap.add_argument('--skip-preflight', action='store_true', help='跳过预检')
    ap.add_argument('--check', action='store_true', help='仅执行预检后退出')
    ap.add_argument('--date', help='按概念页 created 日期回放某一天（配合 --from/--only 使用）')
    ap.add_argument('--keep-temp', action='store_true', help='保留临时 DOI 文件')
    ap.add_argument('--quiet', action='store_true', help='减少控制台输出')
    ap.add_argument('--strict', action='store_true',
                    help='存在 degraded（跑完但质量不达标）时以非 0 退出，供 cron 报警')
    return ap.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    if args.backfill:
        args.lookback_days = args.backfill_days
    global PYTHON, PDF_PYTHON
    PYTHON = args.python
    PDF_PYTHON = args.pdf_python
    stages = build_stages(args)

    if args.list_stages:
        for s in stages:
            print('%-22s required=%-5s default=%-5s %s'
                  % (s.key, s.required, s.default_enabled, s.title))
        return 0

    only = set(x.strip() for x in (args.only or '').split(',') if x.strip())
    skip = set(x.strip() for x in (args.skip or '').split(',') if x.strip())
    unknown = (only | skip) - {s.key for s in stages}
    if unknown:
        print('未知阶段: %s' % ', '.join(sorted(unknown)), file=sys.stderr)
        return 2

    ensure_runtime_dirs()
    today = args.date or datetime.now().strftime('%Y-%m-%d')
    if args.date:
        try:
            datetime.strptime(args.date, '%Y-%m-%d')
        except ValueError:
            print('--date 需为 YYYY-MM-DD', file=sys.stderr)
            return 2
    run_id = datetime.now().strftime('%Y-%m-%d_%H%M%S')
    run_dir = os.path.join(LOG_DIR, run_id)
    os.makedirs(run_dir, exist_ok=True)
    log = RunLogger(run_dir)
    state_path = os.path.join(STATE_DIR, today + '.json')
    state = {}
    if args.resume and os.path.exists(state_path):
        try:
            state = json.load(open(state_path, encoding='utf-8'))
        except Exception:
            state = {}
    ctx = Context(args=args, log=log, run_id=run_id, today=today, state=state)
    ctx.stats['base'] = BASE

    lock_fh = open(os.path.join(STATE_DIR, '.run.lock'), 'w')
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log.error('已有流水线实例在运行（锁: %s）' % os.path.join(STATE_DIR, '.run.lock'))
        return 3

    log.info('=' * 62)
    log.info('PlantSciKB 流水线 %s  run=%s' % (today, run_id))
    log.info('BASE=%s' % BASE)
    log.info('SCRIPTS=%s' % SCRIPTS)

    if args.dry_run:
        log.info('DRY-RUN：仅展示计划')
        # 2026-11-02 修正：原先 dry-run 不认 --from，会把 --from 之前的阶段也印成 RUN，
        # 让人误以为会重跑检索导入。计划输出必须和真实执行一致，否则"预览"是假的。
        _keys = [s.key for s in stages]
        if args.from_stage and args.from_stage not in _keys:
            log.error('--from 指定的阶段不存在: %s' % args.from_stage)
            log.close()
            return 2
        _start = _keys.index(args.from_stage) if args.from_stage else 0
        for _i, s in enumerate(stages):
            enabled = _selected(s, args, only, skip) and _i >= _start
            deps = ','.join(s.needs) or '-'
            exists = all(os.path.exists(os.path.join(SCRIPTS, d)) for d in s.needs)
            if _i < _start:
                label = 'BEFORE'
            else:
                label = 'RUN' if enabled else 'SKIP'
            log.info('  %-22s %-8s deps=%-28s %s'
                     % (s.key, label, deps, '' if exists else '(缺少依赖)'))
        log.close()
        try:
            lock_fh.close()          # 2026-11-02：dry-run 提前返回时原来不释放 fd
        except Exception:
            pass
        return 0

    ensure_dirs()
    if not args.skip_preflight:
        if not preflight(ctx, stages, args):
            log.error('预检未通过，终止')
            log.close()
            return 2

    if args.check:
        log.info('预检完成（--check），未执行任何阶段')
        log.close()
        return 0

    if args.date:
        ctx.today_pages = pages_created_on(args.date)
        ctx.has_new = bool(ctx.today_pages)
        ctx.pre_pages = set()
        ctx.stats['new_pages'] = len(ctx.today_pages)   # 回放模式：摘要需反映命中数
        log.info('回放 %s：命中 %d 个概念页' % (args.date, len(ctx.today_pages)))
    elif args.from_stage or (only and 'phase3_pubmed' not in only):
        # 2026-12：--only 定向补跑（不含 phase3）同样需要从磁盘重建当日集合，
        # 否则 `--only phase4_fulltext` 会因 has_new=False 被静默跳过。
        # 2026-11-02 修正：has_new 只在 phase3 执行后赋值，而 phase4/phase5 的
        # when=lambda c: c.has_new 依赖它。于是 `--from phase4_fulltext` 必然打印
        # "今日无新增文献"并跳过全文与提炼——补跑通道形同虚设（当天 149 篇因此
        # 一直没有全文/提炼）。补跑时按概念页 created 日期重建当天集合。
        ctx.today_pages = pages_created_on(today)
        ctx.has_new = bool(ctx.today_pages)
        ctx.stats['new_pages'] = len(ctx.today_pages)
        log.info('补跑 %s：命中 %d 个当日概念页' % (today, len(ctx.today_pages)))

    state.setdefault('date', today)
    state.setdefault('stages', {})
    start_idx = 0
    if args.from_stage:
        keys = [s.key for s in stages]
        if args.from_stage not in keys:
            log.error('--from 指定的阶段不存在: %s' % args.from_stage)
            log.close()
            return 2
        start_idx = keys.index(args.from_stage)

    ctx.pre_pages = snapshot_pages()
    run_start_pages = set(ctx.pre_pages)      # "本次新增"的唯一口径：运行前后磁盘页面之差
    failures = []
    for stage in stages[start_idx:]:
        if not _selected(stage, args, only, skip):
            log.info('[SKIP] %s — 未选中' % stage.key)
            continue
        if stage.when is not None:
            # has_new 在 phase3 之后才能确定
            if stage.key.startswith(('phase4', 'phase5')) and not ctx.has_new:
                log.info('[SKIP] %s — 今日无新增文献' % stage.key)
                state['stages'][stage.key] = {'status': 'skipped'}
                continue
        prev = state['stages'].get(stage.key, {})
        if args.resume and prev.get('status') == 'ok':
            log.info('[SKIP] %s — --resume 已完成' % stage.key)
            continue
        if stage.key == 'phase3_pubmed':
            ctx.pre_pages = snapshot_pages()

        if stage.key == 'phase9_5_selfcheck':
            # 2026-11-16 修正：自检在 summary.json 写入之前运行，导致「运行健康（非降级）」
            # 恒定读不到本轮 summary 而 FAIL。先落一份 provisional summary。
            _dump_summary(run_dir, ctx, state, failures, provisional=True)
        log.info('▶ %s — %s' % (stage.key, stage.title))
        state['stages'][stage.key] = {'status': 'running', 'started': datetime.now().isoformat(timespec='seconds')}
        started = time.time()
        try:
            stage.func(ctx)
            status = 'ok'
        except SkipStage as exc:
            status = 'skipped'
            log.info('[SKIP] %s — %s' % (stage.key, exc))
        except StageFailure as exc:
            status = 'failed'
            msg = '%s 失败: %s' % (stage.key, exc)
            (log.error if stage.required else log.warn)(msg)
            failures.append((stage.key, stage.required, str(exc)))
        except Exception as exc:
            status = 'failed'
            log.error('%s 异常: %s' % (stage.key, exc))
            log.error(traceback.format_exc(limit=4))
            failures.append((stage.key, stage.required, str(exc)))

        elapsed = round(time.time() - started, 1)
        state['stages'][stage.key] = {'status': status, 'seconds': elapsed,
                                      'finished': datetime.now().isoformat(timespec='seconds')}
        _save_state(state_path, state)

        if stage.key == 'phase3_pubmed':
            ctx.today_pages = sorted(snapshot_pages() - ctx.pre_pages)
            ctx.has_new = bool(ctx.today_pages)
            ctx.stats['new_pages'] = len(ctx.today_pages)
            log.info('  今日新增概念页: %d' % len(ctx.today_pages))

        hard = [f for f in failures if f[1]]
        if hard and not args.keep_going:
            log.error('必需阶段失败，终止后续阶段（--keep-going 可继续）')
            break

    # 收尾
    # 2026-12：--only/--from/--date 时 today_pages 是"当日已有页面"（供补跑阶段处理），
    # 不是本次新增；以前把它当新增数写进摘要和提交信息（只跑统计也显示"新增 1 篇"）。
    added = sorted(snapshot_pages() - run_start_pages)
    if not ctx.today_pages:
        ctx.today_pages = added
    elif len(ctx.today_pages) != len(added):
        ctx.stats['replayed_pages'] = len(ctx.today_pages)
    ctx.stats['new_pages'] = len(added)
    ctx.stats['finished'] = datetime.now().isoformat(timespec='seconds')
    _save_state(state_path, state)
    _dump_summary(run_dir, ctx, state, failures)

    if not args.keep_temp:
        for path in ctx.temp_files:
            try:
                os.remove(path)
            except OSError:
                pass

    hard = [f for f in failures if f[1]]
    soft = [f for f in failures if not f[1]]
    log.info('=' * 62)
    replay = ('（补跑处理当日已有页面 %d 篇）' % ctx.stats['replayed_pages']
              if ctx.stats.get('replayed_pages') else '')
    log.info('完成：本次新增 %d 篇%s，提炼 %s，失败 %d（必需 %d）'
             % (ctx.stats.get('new_pages', 0), replay, ctx.stats.get('curated_ratio', '—'),
                len(failures), len(hard)))
    if args.no_git and os.path.isdir(os.path.join(BASE, '.git')):
        try:
            pending = [p for p in git_dirty_paths() if not _git_excluded(p)]
            ctx.stats['git_pending'] = len(pending)
            if pending:
                log.warn('本次 --no-git：知识库有 %d 项改动未提交（积压过多时运行 tools/git_doctor.py）'
                         % len(pending))
        except Exception:
            pass
    degraded = ctx.stats.get('degraded') or []
    if degraded:
        log.warn('降级记录 %d 条：' % len(degraded))
        for d in degraded:
            log.warn('  - %s' % d)
    # 退出码在关闭日志之前全部确定并写入日志，保证"跑完"与"崩了"可区分。
    if hard:
        rc, verdict = 1, '必需阶段失败'
    elif ctx.stats.get('git_pushed') is False:
        # 2026-11-17：推送失败必须让外层（计划任务 / cron）看到非 0。
        # 2026-12-14：单独用 5，与"阶段失败"(1) 区分——知识工作已完成，只是没进远端。
        rc, verdict = 5, '知识工作已完成，但推送未完成（git push exit=%s），当日提交未进入远端' % (
            ctx.stats.get('git_push_rc'))
    elif args.strict and degraded:
        rc, verdict = 1, '--strict 下存在降级项'
    else:
        rc, verdict = 0, '成功'
    (log.error if rc else log.info)('结论：%s（exit=%d）' % (verdict, rc))
    log.info('日志目录: %s' % run_dir)
    log.close()
    return rc


def _selected(stage, args, only, skip):
    """判定阶段是否执行；--skip 与 --no-git 等开关优先于 --only。"""
    if stage.key in skip:
        return False
    if stage.key in ('git_commit', 'git_push') and args.no_git:
        return False
    if stage.key == 'git_push' and args.no_push:
        return False
    if only:
        return stage.key in only
    if not stage.default_enabled:
        return False
    return True


def _dump_summary(run_dir, ctx, state, failures, provisional=False):
    """落盘 summary.json。

    2026-11-16：phase9_5_selfcheck 需要在阶段循环内读取本轮 summary，
    因此先写 provisional 版本；收尾时用最终版覆盖。
    """
    st = dict(ctx.stats)
    st['stages'] = {k: v.get('status') for k, v in state.get('stages', {}).items()}
    st['failures'] = [{'stage': k, 'required': r, 'error': e} for k, r, e in failures]
    if provisional:
        st['provisional'] = True
    with open(os.path.join(run_dir, 'summary.json'), 'w', encoding='utf-8') as fh:
        json.dump(st, fh, ensure_ascii=False, indent=2)


def _save_state(path, state):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


if __name__ == '__main__':
    sys.exit(main())
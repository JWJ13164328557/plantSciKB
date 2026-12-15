# -*- coding: utf-8 -*-
"""第六轮：真实运行反馈（存量补齐空耗、日志静默、CONFIG 状态、写入对账、翻译假成功、物种占位、git 积压）。"""
import datetime as dt
import importlib
import json
import os
import subprocess
import sys
import time

from conftest import SCRIPTS, write_page

import fulltext_locate as fl

TODAY = dt.date.today().isoformat()
REPO = os.path.dirname(SCRIPTS)


class NullHttp(object):
    """所有请求都返回给定响应；可选延迟。"""

    def __init__(self, status=404, error='', delay=0.0, by_host=None):
        self.status, self.error, self.delay, self.by_host = status, error, delay, by_host or {}
        self.calls = 0

    def get(self, url, headers=None, timeout=None, max_bytes=None):
        self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        for host, (st, err) in self.by_host.items():
            if host in url:
                return fl.Resp(st, url, b'', '', err)
        return fl.Resp(self.status, url, b'', '', self.error)


def _items(n):
    return [{'doi': '10.5555/x%03d' % i, 'title': 'Paper %d' % i} for i in range(n)]


def _led():
    return {'dois': {}, 'meta': {}}


# ─────────────────────────── ① 存量补齐 ───────────────────────────
def test_early_stop_when_nothing_comes_back(kb):
    http = NullHttp(404)
    res = fl.locate(_items(200), ['epmc', 'openalex', 'crossref'], _led(), http=http,
                    env={'mailto': ''}, workers=4, early_stop_after=30, log=lambda m: None)
    assert res['stopped'] and '0 篇新全文' in res['stopped']
    assert res['tried'] < 60                           # 不会把 200 篇 × 3 通道全跑完
    assert http.calls < 200


def test_unusable_channels_are_not_tried(kb):
    res = fl.locate(_items(3), ['epmc', 'unpaywall', 'institution'], _led(), http=NullHttp(404),
                    env={'mailto': '', 'institution_http': None}, workers=1, early_stop_after=0,
                    log=lambda m: None)
    assert res['channels'] == ['epmc']
    assert {c for c, _ in res['dropped']} == {'unpaywall', 'institution'}


def test_breaker_disables_failing_channel_only(kb):
    http = NullHttp(404, by_host={'api.openalex.org': (0, 'net_URLError')})
    res = fl.locate(_items(30), ['epmc', 'openalex'], _led(), http=http, env={'mailto': ''},
                    workers=1, early_stop_after=0, breaker=5, log=lambda m: None)
    assert 'openalex' in res['disabled'] and res['attempts']['openalex'] == 5
    assert res['attempts']['epmc'] == 30               # 其他通道照常


def test_channel_budget_and_time_limit(kb):
    res = fl.locate(_items(20), ['epmc'], _led(), http=NullHttp(404), env={'mailto': ''},
                    workers=1, early_stop_after=0, channel_budget={'epmc': 7}, log=lambda m: None)
    assert res['attempts']['epmc'] == 7
    res = fl.locate(_items(50), ['epmc'], _led(), http=NullHttp(404, delay=0.05), env={'mailto': ''},
                    workers=2, early_stop_after=0, max_minutes=0.004, log=lambda m: None)
    assert '时限' in res['stopped'] and res['tried'] < 50


def test_concurrency_is_faster(kb):
    t0 = time.time()
    fl.locate(_items(24), ['epmc'], _led(), http=NullHttp(404, delay=0.05), env={'mailto': ''},
              workers=8, early_stop_after=0, log=lambda m: None)
    assert time.time() - t0 < 24 * 0.05 * 0.6          # 串行需 ≥1.2s


def test_backlog_selection_ignores_unusable_channels(kb):
    write_page(kb, 'a', doi='10.5555/aaa', title='Paper A about nitrogen uptake in maize roots')
    led = fl.load_ledger()
    for ch in ('epmc', 'openalex', 'biorxiv', 'crossref'):
        fl.record(led, '10.5555/aaa', ch, 'no_oa')
    fl.record(led, '10.5555/aaa', 'publisher', 'paywall@example.org')     # 第七轮新增通道
    fl.save_ledger(led)
    r = subprocess.run([sys.executable, os.path.join(SCRIPTS, 'fulltext_locate.py'), '--backlog', '--dry-run'],
                       env=dict(os.environ, KB_BASE=kb, KB_CONTACT_EMAIL=''), capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert '待尝试 0 篇' in r.stdout                   # 以前：Unpaywall 永远"到期"，每篇都被选中


# ─────────────────────────── ② 实时日志 ───────────────────────────
def test_run_cmd_streams_output_live(tmp_path, monkeypatch):
    import daily_full_pipeline as dfp
    monkeypatch.setattr(dfp, 'ECHO_GAP', 0.0)
    log = dfp.RunLogger(str(tmp_path))

    class Ctx(object):
        pass
    ctx = Ctx()
    ctx.log = log
    code = ('import time\nfor i in range(3):\n    print("step", i)\n    time.sleep(0.3)\n')
    t0 = time.time()
    rc = dfp.run_cmd(ctx, 'demo', [sys.executable, '-c', code], timeout=30, cwd=str(tmp_path))
    assert rc == 0
    text = open(os.path.join(str(tmp_path), 'pipeline.log'), encoding='utf-8').read()
    assert '│ step 0' in text and '│ step 2' in text
    assert open(os.path.join(str(tmp_path), 'demo.out'), encoding='utf-8').read().count('step') == 3
    # 超时：杀进程并抛 StageFailure，日志写明最后一行
    try:
        dfp.run_cmd(ctx, 'slow', [sys.executable, '-c', 'import time; print("begin", flush=True); time.sleep(5)'],
                    timeout=1, cwd=str(tmp_path))
        raise AssertionError('应超时')
    except dfp.StageFailure:
        pass
    assert time.time() - t0 < 8
    assert '最后输出：begin' in open(os.path.join(str(tmp_path), 'pipeline.log'), encoding='utf-8').read()


# ─────────────────────────── ④ 写入底账 ───────────────────────────
def test_written_ledger_reconciles_across_channels(kb):
    import paper_intake
    sc = importlib.reload(importlib.import_module('pipeline_selfcheck'))
    p1 = {'pmid': '41000001', 'doi': '10.5555/p1', 'title': 'Pubmed paper about rice drought tolerance genes',
          'abstract': 'x', 'journal': 'Plant Cell', 'year': '2025'}
    p2 = {'doi': '10.5555/m2', 'title': 'Multisource paper about wheat rust resistance genes',
          'abstract': 'y', 'journal': 'New Phytol', 'year': '2025'}
    path1, _ = paper_intake.write_paper_page(p1, 'pubmed', TODAY)
    paper_intake.write_paper_page(p1, 'pubmed', TODAY)          # 重复：不写、不登记
    path2, _ = paper_intake.write_paper_page(p2, 'multisource', TODAY)
    # 旧口径的日报行（与底账重叠）不再参与计算
    runs = os.path.join(kb, '_review', 'daily_runs')
    open(os.path.join(runs, TODAY + '_0800.md'), 'w', encoding='utf-8').write('实际新增页面: 3 篇\n')
    q = os.path.join(kb, '_review', 'archive', 'topic_%s' % TODAY, 'papers')
    os.makedirs(q)
    os.rename(path2, os.path.join(q, os.path.basename(path2)))
    ok, detail = sc.report_honesty()
    assert ok is True and '当日写入 2 篇' in detail and '在库 1 + 已隔离 1' in detail, detail
    os.remove(path1)
    ok, detail = sc.report_honesty()
    assert ok is False and '去向不明 1 篇' in detail


# ─────────────────────────── ⑤ 翻译 ───────────────────────────
def test_translate_all_failed_is_reported(kb, monkeypatch):
    for i in range(8):
        write_page(kb, 't%d' % i, doi='10.5555/t%d' % i, created=TODAY,
                   title='An English title about plant hormone signalling number %d' % i)
    import batch_translate_metabolism as bt
    bt = importlib.reload(bt)
    calls = []
    monkeypatch.setattr(bt, 'translate_mymemory', lambda t, timeout=15: calls.append(t) or None)
    monkeypatch.setattr(bt.time, 'sleep', lambda s: None)
    monkeypatch.setattr(sys, 'argv', ['x', '--today'])
    assert bt.main() == bt.EXIT_ALL_FAILED
    assert len(calls) == bt.BREAKER                      # 熔断：不再逐条空打


def test_translate_stage_degrades_on_zero(kb):
    src = open(os.path.join(SCRIPTS, 'daily_full_pipeline.py'), encoding='utf-8').read()
    assert "if rc == 3:" in src and '标题翻译 0 成功' in src


# ─────────────────────────── ⑥ 物种占位 ───────────────────────────
def test_refresh_placeholder_species(kb):
    import abstract_curate as ac
    import kb_scan
    path = write_page(kb, 'ms-sp', doi='10.5555/sp', pmid='41000009',
                      title='A transcription factor controls lateral root number',
                      extra='## 深度提炼\n\n**主要物种**: Plant\n**物种**: Plant (unspecified)\n\n'
                            '### 核心发现\n1. We found that the factor regulates roots strongly in seedlings.\n')
    abstract = ('We studied lateral root development in Arabidopsis thaliana. ' * 6)
    st = ac.refresh_species(kb_scan.scan_papers(), fetch=lambda ids: {'41000009': {'abstract': abstract}},
                            log=lambda m: None)
    assert st == {'checked': 1, 'updated': 1, 'fetched': 1}
    text = open(path, encoding='utf-8').read()
    assert '**主要物种**: Arabidopsis thaliana' in text


# ─────────────────────────── ⑦ git ───────────────────────────
def _git(kb, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@example.org',
               GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@example.org')
    return subprocess.run(['git'] + list(args), cwd=kb, capture_output=True, text=True, env=env)


def test_git_doctor_finds_stale_lock_killed_runs_and_commits(kb):
    _git(kb, 'init', '-q', '-b', 'main')
    open(os.path.join(kb, '.gitignore'), 'w').write('raw/\n')
    _git(kb, 'add', '-A')
    _git(kb, 'commit', '-q', '-m', 'init')
    for i in range(3):
        write_page(kb, 'g%d' % i, doi='10.5555/g%d' % i)
    os.makedirs(os.path.join(kb, 'reports'))
    open(os.path.join(kb, 'reports', 'x.md'), 'w').write('x')
    lock = os.path.join(kb, '.git', 'index.lock')
    open(lock, 'w').close()
    old = time.time() - 3600
    os.utime(lock, (old, old))
    run = os.path.join(kb, 'logs', 'pipeline', '2026-12-14_080000')
    os.makedirs(run)
    json.dump({'stages': {'phase4d_backlog': 'running'}}, open(os.path.join(run, 'summary.json'), 'w'))
    run2 = os.path.join(kb, 'logs', 'pipeline', '2026-12-14_083700')
    os.makedirs(run2)
    json.dump({'finished': 'x', 'stages': {'git_commit': 'ok', 'git_push': 'failed'}},
              open(os.path.join(run2, 'summary.json'), 'w'))
    open(os.path.join(run2, 'git_push.out'), 'w').write(
        ' ! [rejected]        main -> main (fetch first)\nerror: failed to push some refs\n')
    env = dict(os.environ, KB_BASE=kb, GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@example.org',
               GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@example.org')
    tool = os.path.join(REPO, 'tools', 'git_doctor.py')
    r = subprocess.run([sys.executable, tool], env=env, capture_output=True, text=True)
    out = r.stdout + r.stderr
    assert 'index.lock' in out and '未正常结束' in out and '远端有本地没有的提交' in out, out
    assert 'pull --rebase' in out and '--commit' in out
    r = subprocess.run([sys.executable, tool, '--clear-lock', '--commit'], env=env, capture_output=True, text=True)
    assert not os.path.exists(lock), r.stdout + r.stderr
    log = _git(kb, 'log', '--format=%s').stdout
    assert 'recovery: concepts' in log and 'recovery: reports' in log
    assert 'logs' not in _git(kb, 'show', '--stat', '--format=', 'HEAD').stdout   # 运行日志按排除清单不提交

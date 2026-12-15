# -*- coding: utf-8 -*-
"""真实运行反馈（2026-12-14）：收尾日志崩溃、git 提交漏路径与推送重试、自检口径、日报计数、能力配置。"""
import json
import os
import shutil
import subprocess
import sys
from datetime import date

from conftest import SCRIPTS, write_page

TODAY = date.today().isoformat()
GIT_ENV = {'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@example.org',
           'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@example.org'}


def _run(kb, *args, **env):
    e = dict(os.environ, KB_BASE=kb, KB_LLM='off', KB_GIT_PUSH_RETRY_DELAYS='0,0', **GIT_ENV)
    e.update(env)
    return subprocess.run([sys.executable, os.path.join(SCRIPTS, 'daily_full_pipeline.py')] + list(args),
                          env=e, capture_output=True, text=True, timeout=120)


def _git(kb, *args):
    return subprocess.run(['git'] + list(args), cwd=kb, capture_output=True, text=True,
                          env=dict(os.environ, **GIT_ENV))


def _git_kb(kb, tmp_path):
    remote = str(tmp_path / 'remote.git')
    subprocess.run(['git', 'init', '-q', '--bare', remote], check=True)
    _git(kb, 'init', '-q', '-b', 'main')
    open(os.path.join(kb, '.gitignore'), 'w').write('*.pdf\nraw/\n')
    _git(kb, 'add', '-A')
    _git(kb, 'commit', '-q', '-m', 'init')
    _git(kb, 'remote', 'add', 'origin', remote)
    assert _git(kb, 'push', '-q', '-u', 'origin', 'main').returncode == 0
    return remote


def test_logger_survives_write_after_close(tmp_path):
    sys.path.insert(0, SCRIPTS)
    import daily_full_pipeline as dfp
    log = dfp.RunLogger(str(tmp_path))
    log.info('a')
    log.close()
    log.error('after close')          # 以前：ValueError: I/O operation on closed file


def test_commit_takes_all_non_excluded_paths_and_pushes(kb, tmp_path):
    _git_kb(kb, tmp_path)
    write_page(kb, 'ms-x', doi='10.1/x')
    os.makedirs(os.path.join(kb, 'brand_new_dir'))
    open(os.path.join(kb, 'brand_new_dir', 'note.md'), 'w').write('x')     # 旧白名单会漏
    os.makedirs(os.path.join(kb, '.pipeline_state'), exist_ok=True)
    open(os.path.join(kb, '.pipeline_state', 'kb.sqlite'), 'w').write('x')  # 排除清单
    open(os.path.join(kb, 'scratch.tmp'), 'w').write('x')
    r = _run(kb, '--only', 'git_commit,git_push', '--skip-preflight')
    out = r.stdout + r.stderr
    assert r.returncode == 0, out[-2000:]
    assert '提交后工作区干净' in out and 'git push 已确认' in out
    tracked = _git(kb, 'ls-files').stdout
    assert 'brand_new_dir/note.md' in tracked and 'concepts/papers/ms-x.md' in tracked
    assert '.pipeline_state' not in tracked and 'scratch.tmp' not in tracked
    assert '结论：成功（exit=0）' in out


def test_push_failure_is_exit5_not_crash(kb, tmp_path):
    remote = _git_kb(kb, tmp_path)
    shutil.rmtree(remote)                                                  # 远端不可达
    write_page(kb, 'ms-y', doi='10.1/y')
    r = _run(kb, '--only', 'git_commit,git_push', '--skip-preflight')
    out = r.stdout + r.stderr
    assert r.returncode == 5, out[-2000:]
    assert 'Traceback' not in out and 'closed file' not in out
    assert out.count('→ git push') == 3                                   # 首次 + 2 次重试
    assert '推送未完成' in out


def _selfcheck():
    import importlib
    import pipeline_selfcheck as sc
    return importlib.reload(sc)


def test_synthesis_check_uses_phase7_criteria(kb):
    sc = _selfcheck()
    ok, detail = sc.synthesis_hypothesis_consistency()
    assert ok is False and '缺页 8' in detail                              # 以前：缺页也 PASS
    import themes as th
    for k in th.THEMES:
        with open(os.path.join(kb, 'synthesis', k + '.md'), 'w', encoding='utf-8') as fh:
            fh.write('---\ntitle: "%s"\ntotal_evidence: 5\ntotal_papers: 3\nbody_status: rebuilt-x\n---\n'
                     '本页当前登记 5 条证据对象、3 篇文献\n' % k)
    ok, detail = sc.synthesis_hypothesis_consistency()
    assert ok is True, detail
    p = os.path.join(kb, 'synthesis', th.THEMES[0] + '.md')
    open(p, 'a', encoding='utf-8').write('证据条目: 7\n')
    ok, detail = sc.synthesis_hypothesis_consistency()
    assert ok is False and '不自洽 1 页' in detail and '正文证据条数 7' in detail
    assert sc._status(sc.UNKNOWN) == 'UNKNOWN' and sc._is_fail(sc.UNKNOWN) and not sc._is_fail(sc.NA)


def test_report_honesty_counts_quarantined(kb):
    sc = _selfcheck()
    assert sc.report_honesty()[0] == sc.NA
    runs = os.path.join(kb, '_review', 'daily_runs')
    os.makedirs(runs)
    open(os.path.join(runs, TODAY + '_0800.md'), 'w', encoding='utf-8').write('实际新增页面: 3 篇\n')
    write_page(kb, 'ms-a', doi='10.1/a', created=TODAY)
    write_page(kb, 'ms-b', doi='10.1/b', created=TODAY)
    q = os.path.join(kb, '_review', 'archive', 'nonplant_%s' % TODAY, 'papers')
    os.makedirs(q)
    shutil.move(write_page(kb, 'ms-c', doi='10.1/c', created=TODAY), q)
    ok, detail = sc.report_honesty()
    assert ok is True and '在库当日页面 2 + 当日隔离 1' in detail, detail
    open(os.path.join(runs, TODAY + '_0900.md'), 'w', encoding='utf-8').write('实际新增页面: 1 篇\n')
    ok, detail = sc.report_honesty()
    assert ok is False and '无法解释 +1' in detail


def test_capability_config(kb, monkeypatch):
    monkeypatch.delenv('KB_CONTACT_EMAIL', raising=False)
    sc = _selfcheck()
    ok, detail = sc.capability_config()
    # 第六轮：能力缺失是 CONFIG（提示、不计失败），不再每天判 FAIL 淹没真报警
    assert ok == sc.CONFIG and 'Unpaywall' in detail and not sc._is_fail(ok)
    assert sc._status(ok) == 'CONFIG'
    monkeypatch.setenv('KB_CONTACT_EMAIL', 'lab@example.org')
    ok, detail = sc.capability_config()
    assert '联系邮箱：已设置' in detail


def test_preflight_shows_capability_block(kb):
    r = _run(kb, '--check', KB_CONTACT_EMAIL='')
    out = r.stdout + r.stderr
    assert '能力受限' in out and 'KB_CONTACT_EMAIL' in out and 'ant auth login' in out

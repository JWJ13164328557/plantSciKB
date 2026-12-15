# -*- coding: utf-8 -*-
import os
import subprocess
import sys

from conftest import SCRIPTS


def _run(kb, *args):
    env = dict(os.environ, KB_BASE=kb)
    return subprocess.run([sys.executable, os.path.join(SCRIPTS, 'daily_full_pipeline.py')] + list(args),
                          env=env, capture_output=True, text=True, timeout=120)


def test_list_stages_includes_stats(kb):
    r = _run(kb, '--list-stages')
    assert r.returncode == 0
    assert 'phase8_9_stats' in r.stdout and 'phase3_pubmed' in r.stdout


def test_dry_run_has_no_missing_deps(kb):
    r = _run(kb, '--dry-run', '--no-git')
    assert r.returncode == 0, r.stdout + r.stderr
    assert '缺少依赖' not in r.stdout


def test_unknown_stage_rejected(kb):
    assert _run(kb, '--only', 'nope').returncode == 2


def test_only_stats_stage_runs_offline(kb):
    from conftest import write_page
    write_page(kb, 'ms-today', doi='10.1/today', created=__import__('datetime').date.today().isoformat())
    r = _run(kb, '--only', 'phase8_9_stats', '--skip-preflight', '--no-git')
    assert r.returncode == 0, r.stdout[-2000:]
    assert os.path.exists(os.path.join(kb, 'reports', 'literature_stats.md'))
    assert os.path.exists(os.path.join(kb, 'reports', 'theme_gaps.md'))
    # 只跑统计：当日已有页面不能被算成"本次新增"
    assert '本次新增 0 篇' in r.stdout + r.stderr


def test_journal_focus_dry_run(kb):
    env = dict(os.environ, KB_BASE=kb)
    r = subprocess.run([sys.executable, os.path.join(SCRIPTS, 'journal_focus_search.py'),
                        '--core-only', '--dry-run'], env=env, capture_output=True, text=True)
    assert r.returncode == 0
    assert '[Journal]' in r.stdout and '[Title/Abstract]' in r.stdout

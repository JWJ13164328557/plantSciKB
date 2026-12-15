# -*- coding: utf-8 -*-
"""git_doctor.py — 知识库版本化体检与安全恢复（第六轮，2026-12-14）

背景：真实库出现"脏改动 1427 项、最后提交停在 08:37、那次 push 失败"。可能的原因有好几种，
不看现场无法断定，这个工具把它们逐项查出来，并给出**不丢数据**的恢复步骤：

  1. 遗留的 .git/index.lock（进程被杀后留下）→ 之后每次 git add 都失败；
  2. 后续运行没有走到 git 阶段：用了 --no-git / --only，或运行被外层定时器杀掉
     （summary.json 缺 finished 字段）——第五轮 phase4d 跑满 90 分钟时最可能是这个；
  3. 推送失败的类型：远端有新提交（non-fast-forward）、认证、网络/代理；
  4. 本地领先/落后远端几个提交。

用法：
  python tools/git_doctor.py                 # 只读体检（默认不联网）
  python tools/git_doctor.py --fetch         # 先 git fetch，再算领先/落后
  python tools/git_doctor.py --clear-lock    # 删除确认已失效的 index.lock（无 git 进程且超过 10 分钟）
  python tools/git_doctor.py --commit        # 把积压改动按顶层目录分批提交（只做本地提交，不推送）

所有动作都只增加提交或删除失效锁文件，不 reset、不 checkout、不丢弃改动。推送请按输出的命令手动执行。
"""
import os as _os, sys as _sys  # 路径自举
_SCRIPTS_DIR = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "scripts")
if _SCRIPTS_DIR not in _sys.path:
    _sys.path.insert(0, _SCRIPTS_DIR)
import argparse
import glob
import json
import subprocess
import time

from kb_paths import BASE


def git(*args, check=False):
    r = subprocess.run(['git'] + list(args), cwd=BASE, capture_output=True, text=True,
                       errors='replace')
    if check and r.returncode != 0:
        raise RuntimeError('git %s 失败: %s' % (' '.join(args), r.stderr.strip()[:300]))
    return r


def _git_running():
    try:
        out = subprocess.run(['ps', '-eo', 'comm'], capture_output=True, text=True).stdout
        return any(ln.strip() == 'git' for ln in out.splitlines())
    except Exception:
        return False


def lock_status():
    lock = _os.path.join(BASE, '.git', 'index.lock')
    if not _os.path.exists(lock):
        return None
    age = time.time() - _os.path.getmtime(lock)
    return {'path': lock, 'age_min': age / 60.0, 'git_running': _git_running()}


def classify_push_error(text):
    t = (text or '').lower()
    if 'non-fast-forward' in t or 'fetch first' in t or '[rejected]' in t:
        return 'remote_ahead', '远端有本地没有的提交'
    if 'authentication' in t or 'permission denied' in t or '403' in t or 'could not read username' in t:
        return 'auth', '认证失败（令牌过期 / 无权限）'
    if 'proxy' in t or 'could not resolve' in t or 'timed out' in t or 'rpc failed' in t or 'curl' in t \
            or 'connection' in t:
        return 'network', '网络 / 代理问题'
    if 'large' in t or 'exceeds' in t or 'pack' in t:
        return 'too_large', '推送体积过大（大文件 / 一次推太多）'
    return 'other', '其他（见原文）'


def recent_runs(n=15):
    rows = []
    for d in sorted(glob.glob(_os.path.join(BASE, 'logs', 'pipeline', '*')))[-n:]:
        sj = _os.path.join(d, 'summary.json')
        try:
            with open(sj, encoding='utf-8') as fh:
                s = json.load(fh)
        except (OSError, ValueError):
            rows.append({'run': _os.path.basename(d), 'killed': True, 'stages': {}})
            continue
        push_err = ''
        po = _os.path.join(d, 'git_push.out')
        if _os.path.exists(po):
            push_err = open(po, encoding='utf-8', errors='replace').read()[-1500:]
        rows.append({'run': _os.path.basename(d), 'killed': not s.get('finished'),
                     'stages': s.get('stages') or {}, 'committed': bool(s.get('git_committed')),
                     'push_err': push_err})
    return rows


def dirty_summary():
    import daily_full_pipeline as dfp
    paths = dfp.git_dirty_paths(BASE)
    take = [p for p in paths if not dfp._git_excluded(p)]
    by_top = {}
    for p in take:
        top = p.split('/', 1)[0] if '/' in p else '(根目录)'
        by_top[top] = by_top.get(top, 0) + 1
    return paths, take, by_top


def commit_in_batches(take, max_per_commit=1500):
    """按顶层目录分批提交（每批一个提交，便于回看与回滚）。只做本地提交。"""
    groups = {}
    for p in take:
        groups.setdefault(p.split('/', 1)[0] if '/' in p else '(根目录)', []).append(p)
    made = 0
    for top, ps in sorted(groups.items()):
        for i in range(0, len(ps), max_per_commit):
            chunk = ps[i:i + max_per_commit]
            for j in range(0, len(chunk), 200):
                git('add', '-A', '--', *chunk[j:j + 200], check=True)
            if not git('diff', '--cached', '--name-only').stdout.strip():
                continue
            git('commit', '-q', '--no-verify', '-m',
                'recovery: %s (%d paths) — 积压改动分批提交' % (top, len(chunk)), check=True)
            made += 1
    return made


def main(argv=None):
    ap = argparse.ArgumentParser(description='知识库 git 体检与安全恢复')
    ap.add_argument('--fetch', action='store_true', help='先 git fetch 再比较远端')
    ap.add_argument('--clear-lock', action='store_true', help='删除已失效的 .git/index.lock')
    ap.add_argument('--commit', action='store_true', help='积压改动按顶层目录分批提交（本地）')
    a = ap.parse_args(argv)
    if not _os.path.isdir(_os.path.join(BASE, '.git')):
        print('不是 git 仓库: %s' % BASE)
        return 2
    print('# 知识库版本化体检  %s\n' % BASE)
    last = git('log', '-1', '--format=%h %ci %s').stdout.strip()
    branch = git('rev-parse', '--abbrev-ref', 'HEAD').stdout.strip()
    print('分支 %s；最后提交 %s' % (branch, last or '（无）'))

    problems, steps = [], []
    lk = lock_status()
    if lk:
        stale = lk['age_min'] > 10 and not lk['git_running']
        print('⚠ 存在 .git/index.lock（%.0f 分钟前；%s）' % (lk['age_min'],
              '有 git 进程在运行' if lk['git_running'] else '没有 git 进程'))
        if stale:
            problems.append('遗留的 index.lock 会让之后每次 git add/commit 失败')
            if a.clear_lock:
                _os.remove(lk['path'])
                print('  已删除失效的 index.lock')
            else:
                steps.append('python tools/git_doctor.py --clear-lock    # 删除失效锁（确认没有 git 在运行）')

    if a.fetch:
        r = git('fetch', '--quiet')
        print('git fetch: %s' % ('OK' if r.returncode == 0 else '失败 ' + r.stderr.strip()[:200]))
    ab = git('rev-list', '--left-right', '--count', '@{u}...HEAD')
    behind = ahead = None
    if ab.returncode == 0 and ab.stdout.strip():
        behind, ahead = [int(x) for x in ab.stdout.split()]
        print('相对远端：落后 %d、领先 %d 个提交%s' % (behind, ahead, '' if a.fetch else '（未 fetch，远端信息可能过时）'))
    else:
        print('未设置上游分支或无法比较（%s）' % ab.stderr.strip()[:120])

    paths, take, by_top = dirty_summary()
    print('\n未提交改动 %d 项（其中排除清单内 %d 项不提交，待提交 %d 项）'
          % (len(paths), len(paths) - len(take), len(take)))
    for top, n in sorted(by_top.items(), key=lambda kv: -kv[1])[:12]:
        print('  %-28s %d' % (top, n))

    runs = recent_runs()
    if runs:
        print('\n最近 %d 次流水线运行的 git 阶段：' % len(runs))
        for r in runs:
            st = r['stages']
            print('  %-20s commit=%-8s push=%-8s%s' % (
                r['run'], st.get('git_commit', '-'), st.get('git_push', '-'),
                '  ← 未正常结束（被杀/崩溃，未走到 git 阶段）' if r['killed'] else ''))
        killed = [r for r in runs if r['killed']]
        nogit = [r for r in runs if not r['killed'] and not r['stages'].get('git_commit')]
        if killed:
            problems.append('%d 次运行未正常结束，git 阶段没执行（第五轮 phase4d 跑满 90 分钟时最常见）' % len(killed))
        if nogit:
            problems.append('%d 次运行未包含 git 阶段（--no-git / --only），改动只留在工作区' % len(nogit))
        pushes = [r for r in runs if r.get('push_err')]
        if pushes:
            kind, zh = classify_push_error(pushes[-1]['push_err'])
            problems.append('最近一次推送失败：%s' % zh)
            tail = pushes[-1]['push_err'].strip().splitlines()[-3:]
            print('\n最近一次 git push 输出（末 3 行）：\n  ' + '\n  '.join(tail))
            if kind == 'remote_ahead':
                steps.append('git -C "$KB_BASE" pull --rebase      # 远端有新提交：先变基到远端（冲突时停下手工处理）')
            elif kind == 'auth':
                steps.append('更新推送凭据（个人令牌 / SSH key）后再 push')
            elif kind == 'network':
                steps.append('检查代理：KB_GIT_PROXY=http://host:port 或 KB_GIT_PROXY=wsl-gateway（见 README）')
            elif kind == 'too_large':
                steps.append('确认 PDF 等大文件在知识库 .gitignore 里（raw/、*.pdf），再分批 push')

    if a.commit and take:
        n = commit_in_batches(take)
        print('\n已按顶层目录分批提交 %d 个本地提交' % n)
        take = []
    elif take:
        steps.insert(0, 'python tools/git_doctor.py --commit       # 积压改动按目录分批提交（只做本地提交，可随时 git revert）')
    if ahead or a.commit:
        steps.append('git -C "$KB_BASE" push                    # 推送；失败时重跑本工具看原因')

    print('\n## 结论')
    if not problems and not take and not ahead:
        print('版本化正常。')
        return 0
    for p in problems:
        print('- ' + p)
    if steps:
        print('\n## 建议按顺序执行（都不会丢弃改动）')
        for i, s in enumerate(steps, 1):
            print('%d. %s' % (i, s))
    return 1


if __name__ == '__main__':
    _sys.exit(main())

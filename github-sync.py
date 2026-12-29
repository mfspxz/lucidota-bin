#!/usr/bin/env python3
"""Safe estate GitHub sync: fetch all, FF clean-behind, push clean-ahead.
Never merge (except --ff-only)/rebase/commit/reset/stash/clean/force.
Diverged/dirty reported only. Parallel (8 workers); status timeout 25s
(dirty=-1 unknown, never acted on).

Remote selection is deterministic and name-agnostic (a remote need not be
called 'origin', e.g. the sole 'mfspxz' remote on some repos):
  1. If @{upstream} names a remote-tracking branch, that remote wins
     (longest remote-name prefix of the upstream ref).
  2. Otherwise try '<remote>/<branch>' for each remote, 'origin' first
     (preserves historical behaviour), then the rest sorted by name;
     first existing remote-tracking branch wins.
Pushes go to the selected remote and the upstream branch name, then are
verified with `git ls-remote` against local HEAD.

--dry-run fetches (remote-tracking refs only) and reports would-pull /
would-push, but never fast-forwards or pushes.
--root/--out/--only exist for isolated testing; defaults are the estate."""
import argparse, os, subprocess, json, datetime
from concurrent.futures import ThreadPoolExecutor
from collections import Counter

ap = argparse.ArgumentParser()
ap.add_argument('--dry-run', action='store_true')
ap.add_argument('--root', default=os.path.expanduser('~/workspace'))
ap.add_argument('--out', default=os.path.expanduser('~/workspace/github-sync'))
ap.add_argument('--only', action='append', default=[],
                help='repo dir name under --root (repeatable)')
args = ap.parse_args()
ROOT, OUT, DRY = args.root, args.out, args.dry_run

def g(p, *a, timeout=120):
    try:
        r = subprocess.run(['git', '-C', p, *a], capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except subprocess.TimeoutExpired:
        return -1, '', 'timeout'

def select_remote(p, remotes, branch):
    """Return (remote, upstream_ref) or (None, None). Deterministic."""
    ordered = (['origin'] if 'origin' in remotes else []) + \
              sorted(r for r in remotes if r != 'origin')
    rc, upstream, _ = g(p, 'rev-parse', '--abbrev-ref',
                        '--symbolic-full-name', '@{upstream}')
    if rc == 0 and upstream:
        # Longest matching remote name wins (names may prefix each other).
        match = max((r for r in remotes if upstream.startswith(r + '/')),
                    key=len, default=None)
        if match:
            return match, upstream
    if branch:
        for r in ordered:
            cand = f'{r}/{branch}'
            rc, _, _ = g(p, 'rev-parse', '--verify', '-q',
                         f'refs/remotes/{cand}')
            if rc == 0:
                return r, cand
    return None, None

def one(name):
    p = os.path.join(ROOT, name)
    rc, remotes_out, _ = g(p, 'remote')
    remotes = remotes_out.split()
    if not remotes:
        return dict(name=name, state='no-remote')
    rc, _, _ = g(p, 'fetch', '--all')
    fetch_ok = (rc == 0)
    rc, head, _ = g(p, 'rev-parse', 'HEAD')
    if rc != 0:
        return dict(name=name, state='no-head', remotes=remotes, fetch_ok=fetch_ok)
    rc, branch, _ = g(p, 'branch', '--show-current')
    remote, upstream = select_remote(p, remotes, branch)
    rc, status, _ = g(p, 'status', '--porcelain', '--untracked-files=no', timeout=25)
    dirty = len(status.splitlines()) if status else 0
    if rc != 0:
        dirty = -1
    if not upstream:
        return dict(name=name, state='no-remote-branch', branch=branch,
                    remotes=remotes, dirty=dirty, fetch_ok=fetch_ok)
    rc, counts, _ = g(p, 'rev-list', '--left-right', '--count', f'HEAD...{upstream}')
    ahead = behind = None
    if rc == 0:
        a, b = counts.split(); ahead, behind = int(a), int(b)
    state = 'equal' if ahead == 0 and behind == 0 else 'ahead' if behind == 0 else 'behind' if ahead == 0 else 'diverged'
    action = None
    if state == 'behind' and dirty == 0:
        if DRY:
            action = 'would-pull-ff'
        else:
            rc, _, err = g(p, 'merge', '--ff-only', upstream)
            action = 'pulled-ff' if rc == 0 else f'pull-failed:{err[:120]}'
            if rc == 0: state = 'equal'
    elif state == 'ahead' and dirty == 0:
        remote_branch = upstream[len(remote) + 1:]
        if DRY:
            action = 'would-push'
        else:
            rc, _, err = g(p, 'push', remote, f'HEAD:{remote_branch}')
            if rc != 0:
                action = f'push-failed:{err[:120]}'
            else:
                rc2, ls, err2 = g(p, 'ls-remote', remote,
                                  f'refs/heads/{remote_branch}')
                if rc2 == 0 and ls.split()[:1] == [head]:
                    action = 'pushed'
                    state = 'equal'
                else:
                    action = f'push-unverified:{(err2 or ls)[:120]}'
    return dict(name=name, state=state, branch=branch, remote=remote,
                remotes=remotes, upstream=upstream,
                ahead=ahead, behind=behind, dirty=dirty,
                fetch_ok=fetch_ok, action=action)

names = [n for n in sorted(os.listdir(ROOT))
         if os.path.isdir(os.path.join(ROOT, n, '.git'))]
if args.only:
    names = [n for n in names if n in set(args.only)]
with ThreadPoolExecutor(max_workers=8) as ex:
    rows = list(ex.map(one, names))
os.makedirs(OUT, exist_ok=True)
ts = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
json.dump(rows, open(os.path.join(OUT, 'latest.json'), 'w'), indent=1)
c = Counter(r['state'] for r in rows)
summary = dict(ts=ts, dry_run=DRY, total=len(rows), states=dict(c),
               complete=sum(1 for r in rows if r['state'] == 'equal' and r.get('dirty') == 0),
               pulled=[r['name'] for r in rows if r.get('action') == 'pulled-ff'],
               pushed=[r['name'] for r in rows if r.get('action') == 'pushed'],
               would_pull=[r['name'] for r in rows if r.get('action') == 'would-pull-ff'],
               would_push=[r['name'] for r in rows if r.get('action') == 'would-push'],
               failures=[(r['name'], r['action']) for r in rows
                         if r.get('action') and ('failed' in r['action']
                                                 or 'unverified' in r['action'])])
json.dump(summary, open(os.path.join(OUT, 'latest-summary.json'), 'w'), indent=1)
print(json.dumps(summary, indent=1))

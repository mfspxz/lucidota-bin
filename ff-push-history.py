#!/usr/bin/env python3
"""Replicate local commits base..HEAD onto a GitHub branch via the Git Data API.

Faithful history: one remote commit per local commit, same messages.
Proxy-safe: urllib (OpenSSL). Fast-forward only.
Usage: ff-push-history.py <owner/repo> <workdir> <branch> <base-sha40>
  base-sha40 = remote branch tip, must be an ancestor of local HEAD.
"""
import base64
import json
import subprocess
import sys
import urllib.request
import urllib.error

REPO, WORKDIR, BRANCH, BASE = sys.argv[1:5]
PAT = open("/home/hatch/workspace/keys/GITHUB_PAT").read().strip()
API = f"https://api.github.com/repos/{REPO}"


def api(method, path, data=None):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(
        API + path, method=method, data=body,
        headers={"Authorization": f"Bearer {PAT}",
                 "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json",
                 "User-Agent": "ff-push-history"},
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.load(r) if r.status != 204 else None
    except urllib.error.HTTPError as e:
        print(f"HTTP {e.code} on {method} {path}: {e.read()[:300]}", file=sys.stderr)
        raise


def git(*args):
    return subprocess.run(["git", "-C", WORKDIR, *args],
                          capture_output=True, text=True, check=True).stdout


def main():
    commits = git("rev-list", "--reverse", f"{BASE}..HEAD").split()
    print(f"{len(commits)} commits to replicate onto {REPO}@{BRANCH}", flush=True)
    # seed: full tree of the first commit's parent state = remote base tree
    base_tree = api("GET", f"/git/commits/{BASE}")["tree"]["sha"]
    prev_commit, prev_tree = BASE, base_tree
    author_name = git("config", "user.name").strip() or "Zackary Cameron"
    author_email = git("config", "user.email").strip() or "Zack@cutecity.cc"
    for sha in commits:
        parent = git("rev-parse", f"{sha}^").strip()
        # changed files vs local parent
        diff = git("diff-tree", "--no-commit-id", "--name-status", "-r", "-z",
                   parent, sha).split("\0")
        entries = []
        it = iter([d for d in diff if d])
        for status in it:
            path = next(it)
            if status.startswith("D"):
                entries.append({"path": path, "mode": "100644",
                                "type": "blob", "sha": None})
                continue
            if status.startswith("R"):
                old = path
                new = next(it)
                entries.append({"path": old, "mode": "100644",
                                "type": "blob", "sha": None})
                path = new
            raw = subprocess.run(["git", "-C", WORKDIR, "show", f"{sha}:{path}"],
                                 capture_output=True, check=True).stdout
            try:
                blob = api("POST", "/git/blobs",
                           {"content": raw.decode("utf-8"), "encoding": "utf-8"})
            except UnicodeDecodeError:
                blob = api("POST", "/git/blobs",
                           {"content": base64.b64encode(raw).decode(),
                            "encoding": "base64"})
            mode = git("ls-tree", sha, path).split()[0]
            entries.append({"path": path, "mode": mode, "type": "blob",
                            "sha": blob["sha"]})
        tree = api("POST", "/git/trees", {"base_tree": prev_tree, "tree": entries})
        msg = git("log", "-1", "--format=%B", sha).strip()
        date = git("log", "-1", "--format=%aI", sha).strip()
        person = {"name": author_name, "email": author_email, "date": date}
        commit = api("POST", "/git/commits",
                     {"message": msg, "tree": tree["sha"],
                      "parents": [prev_commit],
                      "author": person, "committer": person})
        prev_commit, prev_tree = commit["sha"], tree["sha"]
        print(f"  {sha[:12]} -> {prev_commit[:12]}  {msg.splitlines()[0][:60]}",
              flush=True)
    ref = api("PATCH", f"/git/refs/heads/{BRANCH}", {"sha": prev_commit})
    print(f"ref updated: {ref['object']['sha'][:12]}", flush=True)


if __name__ == "__main__":
    main()

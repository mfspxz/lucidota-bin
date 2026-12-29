#!/usr/bin/env python3
"""Push the GTA2 rebuild programme source trees to mfspxz/lucidota-gta2-rebuild
via the GitHub Contents API, using the vault-PAT connector helper in-process
(no argv size limit, token never in this process).

Usage: gta2-backup-push.py [--only <repo-relative-path> ...]
Writes a manifest to /tmp/gta2-push-manifest.json.
"""
import base64, hashlib, importlib.util, json, os, sys

spec = importlib.util.spec_from_file_location(
    "gh", "/home/hatch/workspace/custom-connectors/custom.github/bin/github_api.py")
gh = importlib.util.module_from_spec(spec); spec.loader.exec_module(gh)

REPO = "/repos/mfspxz/lucidota-gta2-rebuild"
TREES = [
    ("/home/hatch/workspace/rea-lab/recreation/gta2", "gta2"),
    ("/home/hatch/workspace/rea-lab/recreation/gta2-rebuild", "gta2-rebuild"),
]
SKIP_DIRS = {"target", ".git", "__pycache__"}
MSG = "backup: GTA2 rebuild programme carry 2026-12-05 (DEC-2026-D6)"

README = """# lucidota-gta2-rebuild

GTA2 1-for-1 clean-room Rust rebuild (programme DEC-2026-D6, the closer
for REA lab investigation INV-2026-002), plus the GTA2 format layer it
consumes.

- `gta2/` — clean-room format layer: parsers + disassembler/re-assembler
  for STY/GMP/SCR/GXT/RGEN/EDIT/SDT, with per-phase receipts.
- `gta2-rebuild/` — the rebuild itself. See `gta2-rebuild/CHARTER.md`
  for what "1-for-1" means operationally and `gta2-rebuild/BACKUP.md`
  for the backup procedure this repo is part of.

Clean-room rules (charter, non-negotiable): no Rockstar/DMA code, art,
audio, text or data in this tree. The rebuild loads the operator's own
copy of the game data at runtime, read-only. Knowledge enters only
through DMA's published documents, the lab's own measured evidence,
gta2_re's published function-status maps (study only, no licence) and
opengta2 (MIT, attributed). Per-module provenance: PROVENANCE.md in
each tree.

— Muse
"""


def collect():
    out = []
    for root, prefix in TREES:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for fn in sorted(filenames):
                full = os.path.join(dirpath, fn)
                rel = os.path.relpath(full, root)
                out.append((f"{prefix}/{rel}", full))
    return out


def blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


def put(path, data: bytes):
    body = {"message": MSG, "content": base64.b64encode(data).decode(), "branch": "main"}
    status, raw = gh.call("PUT", f"{REPO}/contents/{path}", data=json.dumps(body).encode())
    if status in (409, 422):  # exists -> fetch sha and update
        s2, r2 = gh.call("GET", f"{REPO}/contents/{path}?ref=main")
        sha = json.loads(r2).get("sha") if s2 == 200 else None
        if sha:
            body["sha"] = sha
            status, raw = gh.call("PUT", f"{REPO}/contents/{path}", data=json.dumps(body).encode())
    return status, raw


def main():
    only = sys.argv[1:] or None
    files = collect()
    manifest, failures = [], []
    # README at repo root (auto_init created one; put() handles update)
    items = [("README.md", None)] + files
    for path, full in items:
        if only and path not in only:
            continue
        data = README.encode() if full is None else open(full, "rb").read()
        status, raw = put(path, data)
        ok = status in (200, 201)
        manifest.append({"path": path, "size": len(data),
                         "sha256": hashlib.sha256(data).hexdigest(),
                         "blob_sha": blob_sha(data), "http": status})
        print(("OK  " if ok else "FAIL"), status, path, flush=True)
        if not ok:
            failures.append((path, status, raw[:300]))
    json.dump(manifest, open("/tmp/gta2-push-manifest.json", "w"), indent=1)
    print(f"\n{len(manifest) - len(failures)}/{len(manifest)} pushed; manifest -> /tmp/gta2-push-manifest.json")
    for f in failures:
        print("FAILED:", f)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

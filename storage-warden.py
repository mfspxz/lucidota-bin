#!/usr/bin/env python3
"""storage-warden: deterministic storage audit for /home/hatch.

No LLM involvement. Run: python3 ~/workspace/bin/storage-warden.py
Outputs to ~/workspace/storage-audits/<UTC-timestamp>/:
  report.json  - probe result, df, du -x totals, per-dir census, lease check
  manifest-<name>.tsv - path, size, sha256 for every file in hashed dirs
Re-runnable; each run is a fresh dated directory. Never deletes anything.
"""
import hashlib, json, os, shutil, subprocess, sys, time

HOME = "/home/hatch"
WS = os.path.join(HOME, "workspace")
AUDIT_ROOT = os.path.join(WS, "storage-audits")

# dir -> "hash" (full sha256 manifest) or "census" (count + apparent bytes only)
WATCHLIST = {
    "drive-archive-embed/work": "hash",
    "factory-takeover-2026-11-24": "hash",
    "restored": "hash",
    "full-throttle/hypertimeline": "hash",
    "bedrock-ii": "hash",
    "pattern-analysis-10x": "hash",
    "memory-system/target": "census",
    "db-backup-2026-11-23": "hash",
    "gemini-haul": "hash",
}

LEASES_FILE = os.path.join(AUDIT_ROOT, "LEASES.txt")
DEFAULT_LEASES = [
    "drive-archive-embed/work",
    "memory-system/target",
    "eventd/target",
    "memory-system",
    "ledger",
]

def probe(base):
    p = os.path.join(base, ".warden-probe")
    payload = ("probe-%d" % int(time.time())).encode()
    try:
        with open(p, "wb") as f:
            f.write(payload); f.flush(); os.fsync(f.fileno())
        q = p + ".renamed"
        os.rename(p, q)
        with open(q, "rb") as f:
            back = f.read()
        os.unlink(q)
        return {"ok": back == payload, "detail": "write+fsync+rename+readback"}
    except OSError as e:
        return {"ok": False, "detail": "errno %s: %s" % (e.errno, e.strerror)}

def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(8 * 1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()

def walk_files(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            yield os.path.join(dirpath, name)

def main():
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    out = os.path.join(AUDIT_ROOT, stamp)
    os.makedirs(out, exist_ok=True)

    report = {"stamp_utc": stamp, "probe": probe(WS)}
    st = shutil.disk_usage(HOME)
    report["df"] = {"total": st.total, "used": st.used, "free": st.free}
    try:
        dux = subprocess.run(["du", "-x", "-s", "-B1", HOME],
                             capture_output=True, text=True, timeout=3600)
        report["du_x_home_bytes"] = int(dux.stdout.split()[0])
        report["du_df_ratio"] = round(report["du_x_home_bytes"] / st.used, 3)
    except Exception as e:
        report["du_x_error"] = str(e)
    try:
        lsof = subprocess.run(["lsof", "+L1"], capture_output=True, text=True, timeout=120)
        lines = [l for l in lsof.stdout.splitlines()[1:] if l.strip()]
        report["open_deleted_files"] = len(lines)
    except Exception as e:
        report["lsof_error"] = str(e)

    leases = DEFAULT_LEASES
    if os.path.exists(LEASES_FILE):
        leases = [l.strip() for l in open(LEASES_FILE) if l.strip()
                  and not l.startswith("#")]
    report["leases"] = {rel: os.path.exists(os.path.join(WS, rel)) for rel in leases}

    report["dirs"] = {}
    for rel, mode in WATCHLIST.items():
        root = os.path.join(WS, rel)
        entry = {"mode": mode, "files": 0, "apparent_bytes": 0, "errors": 0}
        if not os.path.isdir(root):
            entry["missing"] = True
            report["dirs"][rel] = entry
            continue
        man = None
        if mode == "hash":
            man = open(os.path.join(out, "manifest-" + rel.replace("/", "_") + ".tsv"), "w")
        for path in walk_files(root):
            try:
                size = os.path.getsize(path)
            except OSError:
                entry["errors"] += 1
                continue
            entry["files"] += 1
            entry["apparent_bytes"] += size
            if man is not None:
                try:
                    digest = sha256_file(path)
                except OSError:
                    entry["errors"] += 1
                    continue
                man.write("%s\t%d\t%s\n" % (os.path.relpath(path, WS), size, digest))
        if man is not None:
            man.close()
        report["dirs"][rel] = entry
        print("done %s %s" % (rel, entry), flush=True)

    with open(os.path.join(out, "report.json"), "w") as f:
        json.dump(report, f, indent=1)
    print(json.dumps(report["df"]), flush=True)
    print("REPORT " + os.path.join(out, "report.json"), flush=True)

if __name__ == "__main__":
    sys.exit(main())

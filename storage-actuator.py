#!/usr/bin/env python3
"""storage-actuator: the estate's storage-adaptation actuator.

Companion to resource-governor.sh (memory) and check-disk-free.sh
(disk floor probe). Those sense; this actuates, on a policy-supplied
response ladder, under an absolute preservation law:

  rung 1  ALERT     record band transitions (actuator log + estate
                    ledger via ledger.py append_locked). No writes
                    to any payload, ever.
  rung 2  DEFER     publish a throttle-state file that cooperating
                    producers consult (cadence multiplier + scratch
                    freeze). The actuator itself writes nothing else.
  rung 3  COMPRESS  cold artifacts of policy-named classes are
                    gzip-compressed in place: the compressed form is
                    written, fsynced, and verified by a full
                    decompress-and-hash round-trip against the
                    original's sha256 BEFORE the original is
                    replaced. Content is preserved losslessly; the
                    class's canonical form becomes the .gz.
  rung 4  OFFLOAD   policy-named files/trees are copied to a
                    policy-named destination and every copied byte
                    is sha256-verified, with a receipt. Copy-only:
                    this program NEVER removes a local original.
                    Local removal of already-authorized classes
                    (regenerable Rust target dirs, duplicate
                    Hypertimeline copies) is a separate act outside
                    this program.

Hard rules, in code, not just in this docstring:
  - No threshold, target, or class is hardcoded. Everything comes
    from the --policy JSON (Lane A law: policy is caller-supplied
    data). The code refuses to run without a policy file.
  - Paths under a protected prefix (ledger, memory, .ssh, ledger
    dirs — policy-supplied protected_prefixes) are never compressed
    or offloaded, even if a class glob matches them.
  - The sensor is one function: os.statvfs on the policy mount, or
    a JSON feed file ({"total": N, "free": N}) when the policy sets
    feed_file — the seam used for scratch demonstration. Every
    decision after sensing is identical for both sources.
  - Deterministic, stdlib only, no inference, no daemon: one cycle
    per invocation, hosted by the existing resource-governor
    eventd cycle (alert rung) or invoked directly.

Modes:
  --mode alert   rung 1 only (production wiring). Always exits 0;
                 internal errors are logged, never propagated, so
                 the host governor's exit semantics are untouched.
  --mode full    all rungs named by the current band AND enabled
                 by the policy's "enabled_rungs" list (absent list =
                 all rungs, the original scratch behaviour; a present
                 list gates each rung individually, so production
                 can run full mode with only rungs 1-2 enabled).
                 Exits nonzero on error so a failed actuation is
                 visible.
  --mode sense   print the measurement + band as JSON; act on
                 nothing.

State (policy state_file): last band, per-rung receipts, transition
history. Alerts fire on band transitions, not per cycle.
"""
import argparse, gzip, hashlib, json, os, shutil, sys, time

CHUNK = 8 * 1024 * 1024


def sha256_stream(f):
    h = hashlib.sha256()
    while True:
        b = f.read(CHUNK)
        if not b:
            break
        h.update(b)
    return h.hexdigest()


def sha256_file(path):
    with open(path, "rb") as f:
        return sha256_stream(f)


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class Actuator:
    def __init__(self, policy, mode):
        self.p = policy
        self.mode = mode
        self.errors = []
        self.actions = []

    # ---------- sensing (the single seam) ----------
    def sense(self):
        feed = self.p.get("feed_file")
        if feed:
            with open(feed) as f:
                d = json.load(f)
            return int(d["total"]), int(d["free"]), "feed:" + feed
        st = os.statvfs(self.p["mount"])
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        return total, free, "statvfs:" + self.p["mount"]

    def band_for(self, free):
        # bands are listed shallow-to-deep in the policy; the active
        # band is the deepest whose free_below_bytes exceeds free.
        active = None
        for b in self.p["bands"]:
            if free < int(b["free_below_bytes"]):
                if active is None or int(b["rung"]) > int(active["rung"]):
                    active = b
        return active  # None == "ok"

    # ---------- sinks ----------
    def log(self, msg):
        line = "%s %s" % (now_iso(), msg)
        lf = self.p.get("log_file")
        if lf:
            os.makedirs(os.path.dirname(lf), exist_ok=True)
            with open(lf, "a") as f:
                f.write(line + "\n")
        else:
            print(line, flush=True)

    def record(self, kind, payload):
        """Alert/action record: actuator log line + ledger append
        (real append_locked; LEDGER_DIR env is the ledger's own seam)
        when the policy enables the ledger sink."""
        rec = {"type": kind, "ts": now_iso(),
               "actor": "bin/storage-actuator.py",
               "mode": self.mode}
        rec.update(payload)
        self.log("%s %s" % (kind, json.dumps(payload, sort_keys=True)))
        if self.p.get("ledger"):
            sys.path.insert(0, os.path.expanduser("~/ledger"))
            import ledger as _ledger
            _ledger.append_locked(rec)
        return rec

    # ---------- state ----------
    def load_state(self):
        sf = self.p["state_file"]
        if os.path.exists(sf):
            with open(sf) as f:
                return json.load(f)
        return {"band": None, "history": []}

    def save_state(self, st):
        sf = self.p["state_file"]
        os.makedirs(os.path.dirname(sf), exist_ok=True)
        tmp = sf + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f, indent=1, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.rename(tmp, sf)

    def protected(self, path):
        ap = os.path.abspath(path)
        for pref in self.p.get("protected_prefixes", []):
            if ap == pref or ap.startswith(pref.rstrip("/") + "/"):
                return True
        return False

    # ---------- rung 2: defer / throttle ----------
    def rung_defer(self, band, free):
        tf = self.p["throttle_file"]
        d = self.p.get("defer", {})
        state = {"active": True, "band": band["name"],
                 "cadence_multiplier": d.get("cadence_multiplier"),
                 "scratch_freeze": bool(d.get("scratch_freeze")),
                 "free_bytes": free, "since": now_iso(),
                 "issued_by": "storage-actuator"}
        os.makedirs(os.path.dirname(tf), exist_ok=True)
        tmp = tf + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f, indent=1, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.rename(tmp, tf)
        self.actions.append({"rung": 2, "action": "throttle_published",
                             "throttle_file": tf})
        return state

    def rung_defer_clear(self):
        tf = self.p["throttle_file"]
        if os.path.exists(tf):
            state = {"active": False, "cleared": now_iso(),
                     "issued_by": "storage-actuator"}
            tmp = tf + ".tmp"
            with open(tmp, "w") as f:
                json.dump(state, f, indent=1, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.rename(tmp, tf)
            self.actions.append({"rung": 2, "action": "throttle_cleared",
                                 "throttle_file": tf})

    # ---------- rung 3: compress cold artifacts, verified ----------
    def rung_compress(self, band, free):
        done = []
        for cls in self.p.get("compress_classes", []):
            for path in sorted(self._glob_files(cls["glob"])):
                if self.protected(path):
                    continue
                if path.endswith(".gz"):
                    continue
                age = time.time() - os.path.getmtime(path)
                if age < int(cls.get("min_age_secs", 0)):
                    continue
                res = self._compress_one(path)
                res["class"] = cls["name"]
                done.append(res)
        self.actions.append({"rung": 3, "action": "compress",
                             "files": done})
        return done

    def _glob_files(self, pattern):
        import glob as _glob
        return [p for p in _glob.glob(pattern) if os.path.isfile(p)]

    def _compress_one(self, path):
        """Verified round-trip before replacement: hash original,
        gzip to a temp file in the same directory, decompress the
        temp and hash again; only on an exact match is the temp
        renamed over the original's compressed name and the
        original replaced. Any mismatch leaves the original
        byte-untouched."""
        orig_hash = sha256_file(path)
        orig_size = os.path.getsize(path)
        tmp = path + ".gz.tmp"
        dst = path + ".gz"
        with open(path, "rb") as fin, gzip.open(tmp, "wb") as fout:
            shutil.copyfileobj(fin, fout, CHUNK)
        with open(tmp, "rb") as f:
            os.fsync(f.fileno())
        with gzip.open(tmp, "rb") as f:
            rt_hash = sha256_stream(f)
        if rt_hash != orig_hash:
            os.unlink(tmp)
            return {"path": path, "result": "VERIFY_FAILED",
                    "sha256": orig_hash}
        os.rename(tmp, dst)
        os.unlink(path)  # replacement: content lives, verified, in dst
        return {"path": path, "result": "compressed", "sha256": orig_hash,
                "bytes_before": orig_size,
                "bytes_after": os.path.getsize(dst), "as": dst}

    # ---------- rung 4: offload, copy + verify + receipt only ----------
    def rung_offload(self, band, free):
        receipts = []
        for cls in self.p.get("offload_classes", []):
            dest_root = cls["dest_dir"]
            for src in cls["paths"]:
                if self.protected(src):
                    continue
                receipts.append(self._offload_one(src, dest_root,
                                                  cls["name"]))
        self.actions.append({"rung": 4, "action": "offload_copy",
                             "receipts": receipts})
        return receipts

    def _offload_one(self, src, dest_root, cls_name):
        files = []
        if os.path.isdir(src):
            for dirpath, dirnames, filenames in os.walk(src):
                dirnames.sort()
                for name in sorted(filenames):
                    files.append(os.path.join(dirpath, name))
        elif os.path.isfile(src):
            files = [src]
        copied = []
        base = os.path.dirname(os.path.abspath(src))
        for path in files:
            rel = os.path.relpath(os.path.abspath(path), base)
            dst = os.path.join(dest_root, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            h_before = sha256_file(path)
            with open(path, "rb") as fin, open(dst, "wb") as fout:
                shutil.copyfileobj(fin, fout, CHUNK)
                fout.flush()
                os.fsync(fout.fileno())
            h_after = sha256_file(dst)
            copied.append({"src": path, "dst": dst, "sha256": h_before,
                           "verified": h_before == h_after,
                           "bytes": os.path.getsize(path)})
        ok = all(c["verified"] for c in copied)
        return {"class": cls_name, "src": src, "dest_dir": dest_root,
                "files": copied, "all_verified": ok,
                "local_originals_retained": True}

    # ---------- one cycle ----------
    def cycle(self):
        total, free, source = self.sense()
        band = self.band_for(free)
        band_name = band["name"] if band else "ok"
        band_rung = int(band["rung"]) if band else 0
        if self.mode == "sense":
            print(json.dumps({"total": total, "free": free,
                              "source": source, "band": band_name,
                              "rung": band_rung}, indent=1))
            return 0
        st = self.load_state()
        prev_band = st.get("band")
        transition = prev_band != band_name
        if transition:
            self.record("storage.band", {
                "from_band": prev_band, "to_band": band_name,
                "rung": band_rung, "free_bytes": free,
                "total_bytes": total, "sensor": source,
                "production_rungs_enabled":
                    self.p.get("enabled_rungs", self.mode)})
            st["band"] = band_name
            st["history"].append({"ts": now_iso(), "from": prev_band,
                                  "to": band_name, "free_bytes": free})
        if self.mode == "full":
            enabled = self.p.get("enabled_rungs")

            def rung_on(r):
                return enabled is None or int(r) in \
                    [int(x) for x in enabled]

            if rung_on(2):
                if band_rung >= 2:
                    self.rung_defer(band, free)
                else:
                    self.rung_defer_clear()
            if band_rung >= 3 and rung_on(3):
                res = self.rung_compress(band, free)
                self.record("storage.compress",
                            {"band": band_name, "files": res})
            if band_rung >= 4 and rung_on(4):
                res = self.rung_offload(band, free)
                self.record("storage.offload",
                            {"band": band_name, "receipts": res})
            if self.actions:
                st.setdefault("receipts", []).append(
                    {"ts": now_iso(), "band": band_name,
                     "actions": self.actions})
        self.save_state(st)
        return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--policy", required=True)
    ap.add_argument("--mode", choices=["alert", "full", "sense"],
                    default="alert")
    args = ap.parse_args()
    with open(args.policy) as f:
        policy = json.load(f)
    act = Actuator(policy, args.mode)
    try:
        return act.cycle()
    except Exception as e:  # alert mode must never break its host
        msg = "storage-actuator ERROR mode=%s: %r" % (args.mode, e)
        print(msg, file=sys.stderr, flush=True)
        try:
            act.log(msg)
        except Exception:
            pass
        return 0 if args.mode == "alert" else 1


if __name__ == "__main__":
    sys.exit(main())

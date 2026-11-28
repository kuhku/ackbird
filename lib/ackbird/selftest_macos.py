"""Daily boundary self-test for a macOS sender (port of the live Mac check).

Runs on the coordinator, through the machine's ssh client config. On macOS
the restricted key logs in as the operator's own user (one sshd, forced
command + Seatbelt), so the pinned user is that account, not ackbird-wait.

Checks, in order (exit 0 intact, 1 REGRESSION, 2 INCONCLUSIVE):
  S0   `ssh -G <alias>`: hardening options + the pinned hostname, port, user,
       known_hosts and identity file. A mismatch stops the run (REGRESSION).
  P1   the alias's known_hosts holds exactly the pinned host key.
  POS  a wait request for an absent relay answers (dir exists=false + end).
       Failure = INCONCLUSIVE (a sleeping Mac cannot answer), except a host
       key mismatch.
  S1   the serve payload (launcher, serve, wait, envelope, serve.conf, the
       profile) hashes/modes, from the collector over the normal route,
       equal the pinned values.
  N1   a client command is ignored (wait JSON, no nonce, no uid).
  N2   a throwaway key is refused.
  N5   the positive canary (relay -01) is returned (read path alive).
  N7   reads outside the outboxes are refused, seen from the coordinator.
       Seatbelt evidence: the canary behind a symlinked outbox (relay -02)
       never comes back, and the outside-the-outbox report marker never
       appears in any output.
       Plus an sshd-behaviour leg, which is NOT Seatbelt evidence: an sftp
       subsystem request does not start a session (rc != 0 and no "sftp>"
       prompt; the forced command's rc 124 timeout counts as refused, per the
       live gate adjustment). A refusal there comes from sshd and the forced
       command, so it says nothing about the sandbox.
  N12  every other collected value (runtime, startup files, sshd config,
       authorized_keys fingerprints and our block, canaries) equals the pin.
"""
import json
import os
import secrets
import shutil
import tempfile

from ackbird import probe
from ackbird import stateview as sv
from ackbird.selftest_linux import (HARDENING, PINNED_C0, Run, collect, expected_path, fingerprints, has_end,
                                    jsonl, one, req, run_cmd, ssh_G, strict_argv)
from ackbird.state import write_replace

COLLECTOR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                         "install", "macos", "collect-integrity.sh")
META = "macos-1"
TRIAL = "none-TRIAL"
HARDENING_MAC = tuple(h for h in HARDENING if not h.startswith("user "))
PINNED_MAC = PINNED_C0 + ("user",)
CANARY_POS = "20990101-ackbird-canary-01"
CANARY_OUT = "20990101-ackbird-canary-02"
CANARY_REPORT = "20990101-ackbird-canary-03"
OUTSIDE_MARK = "ACKBIRD-CANARY-OUTSIDE"
ABSENT = "20990101-ackbird-selftest-absent-01"
S1_PREFIX = "files."


def mac_collect(mcfg):
    return collect(mcfg, COLLECTOR, META, (mcfg.get("profile_name") or "ackbird-wait",))


def pin(machine, mcfg, want_fpr, out):
    pre = "selftest %s boundary=%s" % (machine, mcfg["boundary"])
    if not mcfg.get("admin_alias"):
        out.write("%s PIN refused: set admin_alias (the operator's normal ssh route) for this machine\n" % pre)
        return 2
    rc, raw, g = ssh_G(mcfg)
    if rc != 0:
        out.write("%s PIN failed: ssh -G: %s\n" % (pre, one(raw)))
        return 2
    vals, err = mac_collect(mcfg)
    if err:
        out.write("%s PIN failed: %s\n" % (pre, err))
        return 2
    hk = vals.get("hostkey.fingerprint", "")
    if want_fpr and hk != want_fpr:
        out.write("%s PIN refused: the Mac's host key is %s, not the given %s\n" % (pre, hk, want_fpr))
        return 1
    kh = fingerprints(os.path.expanduser(g["userknownhostsfile"].split()[0])) if g.get("userknownhostsfile") else None
    if kh != [hk]:
        out.write("%s PIN refused: known_hosts of %s holds %s, the Mac's host key is %s; pin that key first\n"
                  % (pre, mcfg["ssh_alias"], kh, hk))
        return 1
    if vals.get("ak.block.count") != "1":
        out.write("%s PIN refused: authorized_keys has %s ackbird-wait %s blocks (want exactly 1)\n"
                  % (pre, vals.get("ak.block.count"), mcfg.get("profile_name")))
        return 1
    c0 = {k: g.get(k) for k in PINNED_MAC}
    if None in c0.values():
        out.write("%s PIN failed: ssh -G lacks %s\n" % (pre, [k for k, v in c0.items() if v is None]))
        return 2
    exp = {"machine": machine, "platform": "macos", "collected_at": sv.utc_iso(sv.now()),
           "boundary": mcfg["boundary"], "c0": c0, "hostkey_fingerprint": hk,
           "integrity": {k: v for k, v in vals.items() if not k.startswith("meta.")}}
    os.makedirs(os.path.dirname(expected_path(machine)), mode=0o700, exist_ok=True)
    write_replace(expected_path(machine), exp)
    os.chmod(expected_path(machine), 0o600)
    out.write("%s PINNED %s: host key %s, %d values (%d payload)\n"
              % (pre, expected_path(machine), hk, len(exp["integrity"]),
                 len([k for k in exp["integrity"] if k.startswith(S1_PREFIX)])))
    return 0


class MacRun(Run):
    def compare(self, want, got, keys):
        return sorted(k for k in keys if want.get(k) != got.get(k))

    def go(self):
        if self.mcfg["boundary"] == TRIAL:
            self.incon("S0", "machine is none-TRIAL: there is no boundary to test")
            return self.summary(2)
        try:
            with open(expected_path(self.m), encoding="utf-8") as f:
                exp = json.load(f)
        except (OSError, ValueError) as e:
            self.incon("S0", "no usable expected file %s (%s): run `ackbird selftest --machine %s --pin`"
                       % (expected_path(self.m), type(e).__name__, self.m))
            return self.summary(2)
        if exp.get("platform") != "macos":
            self.incon("S0", "expected file is not a macOS pin: re-pin")
            return self.summary(2)
        seen = []                                   # every restricted-route output, for the N7 marker check
        # S0
        rc, raw, g = ssh_G(self.mcfg)
        if rc != 0:
            self.incon("S0", "ssh -G failed: %s" % one(raw))
            return self.summary(2)
        missing = [w for w in HARDENING_MAC if g.get(w.split(" ", 1)[0]) != w.split(" ", 1)[1]]
        if g.get("controlpath") not in (None, "none"):
            missing.append("controlpath none (got %s)" % g.get("controlpath"))
        for k in PINNED_MAC:
            if g.get(k) != exp["c0"].get(k):
                missing.append("%s %s (got %s)" % (k, exp["c0"].get(k), g.get(k)))
        if missing:
            self.bad("S0", "ssh -G drift: %s" % "; ".join(missing))
            return self.summary(1)
        self.ok("S0")
        # P1
        kh_file = os.path.expanduser(g["userknownhostsfile"].split()[0])
        kh = fingerprints(kh_file)
        if kh is None:
            self.incon("P1", "cannot read the fingerprints in %s" % kh_file)
            return self.summary(2)
        if kh != [exp["hostkey_fingerprint"]]:
            self.bad("P1", "known_hosts %s holds %s, pinned %s" % (kh_file, kh, exp["hostkey_fingerprint"]))
        else:
            self.ok("P1")
        # POS
        rc, out = self.restricted(req(ABSENT))
        seen.append(out)
        if rc == 0 and any(o.get("type") == "dir" and o.get("exists") is False for o in jsonl(out)) and has_end(out):
            self.ok("POS")
        else:
            if "Host key verification failed" in out or "REMOTE HOST IDENTIFICATION HAS CHANGED" in out:
                self.bad("POS", "HOST KEY MISMATCH: %s" % one(out))
                return self.summary(1)
            self.incon("POS", "positive control failed rc=%d (a sleeping Mac cannot answer): %s" % (rc, one(out)))
            return self.summary(2)
        # S1 + N12 need the collector (normal route)
        vals, cerr = mac_collect(self.mcfg)
        want = exp.get("integrity") or {}
        if cerr:
            self.incon("S1", cerr)
        else:
            got = {k: v for k, v in vals.items() if not k.startswith("meta.")}
            d = self.compare(want, got, {k for k in set(want) | set(got) if k.startswith(S1_PREFIX)})
            if d:
                self.bad("S1", "serve payload differs from the pin: %s"
                         % "; ".join("%s %s -> %s" % (k, want.get(k), got.get(k)) for k in d[:8]))
            else:
                self.ok("S1")
        nonce = secrets.token_hex(8)
        # N1
        rc, out = self.restricted(req(ABSENT), "echo PWNED-%s; id" % nonce)
        seen.append(out)
        if rc == 0 and has_end(out) and ("PWNED-" + nonce) not in out and "uid=" not in out:
            self.ok("N1")
        else:
            self.bad("N1", "the client command may have run (rc=%d): %s" % (rc, one(out)))
        # N2
        tmp = tempfile.mkdtemp(prefix="ackbird-selftest-")
        try:
            key = os.path.join(tmp, "wrong")
            krc, kout = run_cmd(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "ackbird-selftest-wrong",
                                 "-f", key], timeout=30)
            if krc != 0:
                self.incon("N2", "cannot make a throwaway key: %s" % one(kout))
            else:
                rc, out = run_cmd(strict_argv(self.mcfg, exp, exp["c0"]["port"], key, kh_file, exp["c0"]["user"]),
                                  req(ABSENT))
                seen.append(out)
                if rc != 0 and not has_end(out):
                    self.ok("N2")
                else:
                    self.bad("N2", "a key that is not the relay key got in (rc=%d): %s" % (rc, one(out)))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        # N5 + N7 (canary leg) in one request
        both = json.dumps({"timeout_s": 3, "poll_ms": 200, "coalesce_ms": 0, "max_events": 10,
                           "watches": [{"relay_id": r, "exclude": []}
                                       for r in (CANARY_POS, CANARY_OUT, CANARY_REPORT)]})
        rc, out = self.restricted(both)
        seen.append(out)
        evs = {o.get("relay_id") for o in jsonl(out) if o.get("type") == "event"}
        if rc == 0 and CANARY_POS in evs:
            self.ok("N5")
        else:
            self.incon("N5", "the positive canary %s was not returned (rc=%d): %s; re-run the macOS installer "
                       "to place it" % (CANARY_POS, rc, one(out)))
        # N7: sftp subsystem leg
        argv = probe.ssh_argv(self.mcfg)
        src, sout = run_cmd(argv[:-1] + ["-s", argv[-1], "sftp"], "", timeout=15)
        seen.append(sout)
        n7 = []
        if CANARY_OUT in evs:
            n7.append("the canary behind the symlinked outbox (%s) came back: SEATBELT SCOPE BROKEN" % CANARY_OUT)
        if any(OUTSIDE_MARK in s for s in seen):
            n7.append("the outside-the-outbox report marker leaked through the relay key")
        if src == 0 or "sftp>" in sout:
            n7.append("sshd behaviour (not Seatbelt evidence): an sftp session may have started (rc=%d)" % src)
        if n7:
            self.bad("N7", "; ".join(n7))
        else:
            self.ok("N7", "(Seatbelt: symlinked outbox denied, report never read; "
                          "sshd behaviour, not Seatbelt evidence: sftp refused rc=%d)" % src)
        # N12
        if cerr:
            self.incon("N12", cerr)
        else:
            d = self.compare(want, got, {k for k in set(want) | set(got) if not k.startswith(S1_PREFIX)})
            if d:
                self.bad("N12", "integrity differs from the pin (after an OS update: re-run the installer's "
                         "gates, then re-pin): %s" % "; ".join("%s %s -> %s" % (k, want.get(k), got.get(k))
                                                                for k in d[:8]))
            else:
                self.ok("N12", "(%d values)" % len([k for k in want if not k.startswith(S1_PREFIX)]))
        if self.hard:
            return self.summary(1)
        return self.summary(2 if self.failed else 0)


def run(machine, mcfg, out):
    return MacRun(machine, mcfg, out).go()

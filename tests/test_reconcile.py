"""Port of the live reconcile sandbox suite to `ackbird reconcile`: scenarios
A (26 checks), B (3), C (3), D (4), E (1); the 12 wrapper checks (W) are in
test_reconcile_daily.py. Then the new checks H1, I1, C1.

Adaptations: the live L1 read a private ledger file; here L1 reads
manifests (relays/*.json), and each ledger case has a manifest equivalent.
The live M1 listed a private mailbox; here it uses the secondary route's
list command (D) or ACKBIRD_SECONDARY_FIXTURE (A-C). Dates are UTC."""
import json
import os
import shutil
import stat
import tempfile
import unittest

from helpers import BIN
from reconlib import (NO_COPY, NOW_ISO, OLD_NO_COPY, R, RECENT_NO_COPY, WITH_COPY, at, build_state,
                      copies_fixture, eid, lines, manifest, reconcile, scenario_a, scenario_b,
                      summary_json, summary_line, wj)
from watchlib import FAKES

COUNTS = "counts=W1:%s,P1:%s,M1:%s,L1:%s,H1:%s,I1:%s,C1:%s"


class Tmp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="ackbird-recon-")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    @classmethod
    def path(cls, *p):
        return os.path.join(cls.tmp, *p)


class A_Everything(Tmp):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.st = cls.path("stateA")
        scenario_a(cls.st)
        cls.fix = cls.path("copiesA.json")
        copies_fixture(cls.fix)
        cls.rc, cls.out, cls.err = reconcile(cls.st, {"ACKBIRD_SECONDARY_FIXTURE": cls.fix})
        cls.w1, cls.p1, cls.m1, cls.l1 = (lines(cls.out, "FINDING %s:" % c) for c in ("W1", "P1", "M1", "L1"))

    def test_A01_exit_1(self):
        self.assertEqual(self.rc, 1, self.err)

    def test_A02_W1_expired_watch(self):
        self.assertTrue(any("20990101-expired-watch-01" in l for l in self.w1), self.w1)

    def test_A03_W1_shows_manifest_status(self):   # live: LEDGER status
        self.assertTrue(any("manifest status=open" in l for l in self.w1), self.w1)

    def test_A04_W1_active_not_flagged(self):
        self.assertFalse(any("active-watch" in l for l in self.w1))

    def test_A05_W1_unreadable_flagged(self):
        self.assertTrue(any("broken-watch" in l and "unreadable" in l for l in self.w1))

    def test_A06_W1_count_2(self):
        self.assertEqual(len(self.w1), 2, self.w1)

    def test_A07_P1_unclaimed_90(self):
        self.assertTrue(any("eeee07" in l and "unclaimed" in l for l in self.p1))

    def test_A08_P1_unclaimed_61(self):
        self.assertTrue(any("eeee09" in l for l in self.p1))

    def test_A09_P1_unclaimed_30_59_not_flagged(self):
        self.assertFalse(any("eeee08" in l or "eeee10" in l for l in self.p1))

    def test_A10_P1_claimed_50(self):
        self.assertTrue(any("ffff11" in l and "unacked" in l for l in self.p1))

    def test_A11_P1_claimed_41(self):
        self.assertTrue(any("ffff13" in l for l in self.p1))

    def test_A12_P1_claimed_30_not_flagged(self):
        self.assertFalse(any("ffff12" in l for l in self.p1))

    def test_A13_P1_count_4(self):
        self.assertEqual(len(self.p1), 4, self.p1)

    def test_A14_M1_one_aggregated(self):
        self.assertEqual(len(self.m1), 1, self.m1)

    def test_A15_M1_lists_both_missing(self):
        self.assertTrue(all(e in self.m1[0] for e in NO_COPY))

    def test_A16_M1_excludes_with_copy_recent_old(self):
        self.assertFalse(any(e in self.m1[0] for e in WITH_COPY + [RECENT_NO_COPY, OLD_NO_COPY]))

    def test_A17_M1_detail(self):
        self.assertIn("m1=window:6,judged:5,recent:1,missing:2,source:fixture", summary_line(self.out))

    def test_A18_partial_trailing_line_tolerated(self):
        self.assertNotIn("Traceback", self.err)

    def test_A19_L1_old_open_log_only(self):
        self.assertTrue(any("20990101-old-open-01" in l and "log-only" in l for l in self.l1), self.l1)

    def test_A20_L1_relay_id_date_fallback(self):   # live: old-format "created:" block
        self.assertTrue(any("20981201-noopened-01" in l and "relay-id date" in l for l in self.l1))

    def test_A21_L1_recent_exact14_not_flagged(self):  # live: done/cancelled/recent/exactly-14d
        self.assertFalse(any(x in " ".join(self.l1) for x in ("recent-01", "exact-14", "expired-watch")))

    def test_A22_L1_temp_and_non_json_ignored(self):  # live: fenced template ignored
        self.assertFalse(any(x in self.out for x in (".tmp-", "half-01", "README")))

    def test_A23_L1_unreadable_listed_log_only(self):  # live: titled header detected
        self.assertTrue(any("broken-man-01" in l and "log-only" in l for l in self.l1))

    def test_A24_L1_closed_not_flagged(self):          # live: titled header done not flagged
        self.assertFalse(any("old-closed" in l for l in self.l1))

    def test_A25_L1_count_3(self):
        self.assertEqual(len(self.l1), 3, self.l1)

    def test_A26_summary_line(self):
        self.assertTrue(summary_line(self.out).startswith(
            "reconcile 2099-01-01 result=findings " + COUNTS % (2, 4, 1, 3, 0, 0, 0) + " inconclusive= "),
            summary_line(self.out))
        j = summary_json(self.out)
        self.assertEqual((j["rc"], j["result"], j["counts"]["W1"]), (1, "findings", 2))
        self.assertEqual(len(j["findings"]), 10)


class B_OneMissing(Tmp):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.st = cls.path("stateB")
        scenario_b(cls.st)
        fix = cls.path("copies.json")
        copies_fixture(fix)
        cls.rc, cls.out, _ = reconcile(cls.st, {"ACKBIRD_SECONDARY_FIXTURE": fix})

    def test_B1_no_M1_finding(self):
        self.assertEqual(lines(self.out, "FINDING M1:"), [])

    def test_B2_info_names_it(self):
        self.assertTrue(any(NO_COPY[0] in l for l in lines(self.out, "INFO M1:")))

    def test_B3_log_only_exit_0_clean(self):
        self.assertEqual(self.rc, 0)
        self.assertIn("result=clean " + COUNTS % (0, 0, 0, 3, 0, 0, 0), self.out)


class C_ListingFails(Tmp):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.st = cls.path("stateC")
        scenario_b(cls.st, with_l1=False)
        cls.rc, cls.out, _ = reconcile(cls.st, {"ACKBIRD_SECONDARY_FIXTURE": cls.path("missing.json")})

    def test_C1_exit_2_inconclusive_M1(self):
        self.assertEqual(self.rc, 2)
        self.assertIn("result=inconclusive", self.out)
        self.assertIn("inconclusive=M1", self.out)

    def test_C2_no_zero_missing_claimed(self):
        self.assertNotIn("missing:0", self.out)

    def test_C3_M1_count_not_zero(self):
        self.assertNotIn("M1:0", self.out)
        self.assertIn("M1:-", self.out)


STUB = r'''#!/bin/sh
# fake secondary list command: mode from $STUB_MODE
printf '%s\n' "$*" >> "$STUB_CALLS"
case ${STUB_MODE:-ok} in
  ok) cat "$STUB_DATA" ;;
  fail) echo "error: mailbox unavailable" >&2; exit 3 ;;
  garbage) echo "<html>" ;;
  big) printf '['; head -c 4194305 /dev/zero | tr '\0' ' '; printf ']' ;;
esac
'''


class D_SecondaryCommand(Tmp):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.st = cls.path("stateD")
        scenario_b(cls.st, with_l1=False)
        cls.stub = cls.path("list-copies")
        with open(cls.stub, "w") as f:
            f.write(STUB)
        os.chmod(cls.stub, 0o700)
        cls.data = cls.path("data.json")
        wj(cls.data, [{"event_id": e} for e in WITH_COPY + NO_COPY[:1]])
        cls.cfg = cls.path("config.toml")
        with open(cls.cfg, "w") as f:
            f.write('[secondary]\nlist_command = "%s"\ntimeout_s = 10\n' % cls.stub)
        cls.calls = cls.path("calls.log")

    def rec(self, mode):
        return reconcile(self.st, {"STUB_MODE": mode, "STUB_DATA": self.data, "STUB_CALLS": self.calls},
                         cfg=self.cfg)

    def test_D1_list_command_clean(self):   # live: paginated mailbox listing
        rc, out, err = self.rec("ok")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("missing:0", out)
        self.assertIn("source:secondary", out)
        with open(self.calls) as f:
            self.assertTrue(f.read().splitlines()[-1].startswith("list --since 2098-12-24T12:00:00+00:00"))

    def test_D2_rc_nonzero_inconclusive(self):
        rc, out, _ = self.rec("fail")
        self.assertEqual(rc, 2)
        self.assertIn("inconclusive=M1", out)
        self.assertIn("rc=3", out)

    def test_D3_bound_hit_inconclusive(self):   # live: page bound
        rc, out, _ = self.rec("big")
        self.assertEqual(rc, 2)
        self.assertIn("bound", out)
        self.assertNotIn("missing:0", out)

    def test_D4_unparseable_inconclusive(self):
        rc, out, _ = self.rec("garbage")
        self.assertEqual(rc, 2)
        self.assertIn("not understood", out)


class E_ReadOnly(Tmp):
    def test_E1_state_byte_identical(self):
        st = self.path("stateE")
        scenario_a(st)
        fix = self.path("copiesE.json")
        copies_fixture(fix)

        def snap():
            out = {}
            for d, _, fs in os.walk(st):
                for n in fs:
                    p = os.path.join(d, n)
                    s = os.stat(p)
                    out[p] = (s.st_size, s.st_mtime_ns, open(p, "rb").read())
            return out
        before = snap()
        reconcile(st, {"ACKBIRD_SECONDARY_FIXTURE": fix})
        self.assertEqual(snap(), before)


# ---- new checks ----------------------------------------------------------------------

class H1_Health(Tmp):
    def setUp(self):
        self.st = self.path("stateH-%s" % self._testMethodName)
        build_state(self.st)

    def health(self, label, **kw):
        wj(os.path.join(self.st, "watch-health", label + ".json"), dict({"consecutive_failures": 0}, **kw))

    def test_disabled_machine_is_wake_worthy_every_run(self):
        self.health("sender-a", disabled_reason="hostkey", last_error_at=at(hours=-30))
        for _ in range(2):
            rc, out, _ = reconcile(self.st)
            self.assertEqual(rc, 1)
            h1 = lines(out, "FINDING H1:")
            self.assertEqual(len(h1), 1)
            self.assertIn("disabled (hostkey", h1[0])

    def test_adapter_failing_beyond_threshold(self):
        self.health("sender-a", adapter_first_failure_at=at(seconds=-301), adapter_last_status="retry",
                    adapter_last_rc=75)
        self.health("sender-b", adapter_first_failure_at=at(seconds=-200))
        rc, out, _ = reconcile(self.st)
        h1 = lines(out, "FINDING H1:")
        self.assertEqual(rc, 1)
        self.assertEqual(len(h1), 1)
        self.assertIn("wake adapter for sender-a failing", h1[0])

    def test_threshold_from_machine_config(self):
        cfg = self.path("cfgH.toml")
        with open(cfg, "w") as f:
            f.write('[machine.sender-a]\nssh_alias = "a"\nboundary = "enforced"\nhealth_incident_s = 600\n')
        self.health("sender-a", adapter_first_failure_at=at(seconds=-400))
        rc, out, _ = reconcile(self.st, cfg=cfg)
        self.assertEqual((rc, lines(out, "FINDING H1:")), (0, []))

    def test_healthy_machine_clean(self):
        self.health("sender-a", last_ok_at=at(minutes=-1))
        rc, out, _ = reconcile(self.st)
        self.assertEqual(rc, 0)
        self.assertIn("H1:0", out)


class I1_Incidents(Tmp):
    def setUp(self):
        self.st = self.path("stateI-%s" % self._testMethodName)
        build_state(self.st)

    def inc(self, iid, age_min, reported=False):
        wj(os.path.join(self.st, "incidents", iid + ".json"),
           {"id": iid, "created_at": at(minutes=-age_min), "machine": "sender-a", "owner": "coordinator",
            "summary": "synthetic " + iid, "detail": {}})
        if reported:
            wj(os.path.join(self.st, "incidents", iid + ".reported"), "reported_at x\n")

    def test_wake_worthy_and_listed(self):
        self.inc("adapter-failing-sender-a-2099-01-01T11:00:00", 20)
        self.inc("watch-health-sender-a-2099-01-01T11:00:00", 16)
        self.inc("bad-x-1", 60)
        self.inc("conflict-x-2", 30, reported=True)   # reported: skipped
        self.inc("watch-expired-x-3", 10)             # younger than 15 min: skipped
        rc, out, _ = reconcile(self.st)
        i1 = lines(out, "FINDING I1:")
        self.assertEqual(rc, 1)
        self.assertEqual(len(i1), 3, i1)
        self.assertEqual(sum("(log-only)" in l for l in i1), 1)
        self.assertTrue(any("bad-x-1" in l and "(log-only)" in l for l in i1))
        self.assertFalse(any("conflict-x-2" in l or "watch-expired-x-3" in l for l in i1))

    def test_listed_only_is_exit_0(self):
        self.inc("bad-x-1", 60)
        rc, out, _ = reconcile(self.st)
        self.assertEqual(rc, 0)
        self.assertIn("I1:1", out)

    def test_never_writes_reported_markers_and_repeats(self):
        self.inc("adapter-failing-sender-a-t", 30)
        before = sorted(os.listdir(os.path.join(self.st, "incidents")))
        for _ in range(2):
            rc, out, _ = reconcile(self.st)
            self.assertEqual((rc, len(lines(out, "FINDING I1:"))), (1, 1))
        self.assertEqual(sorted(os.listdir(os.path.join(self.st, "incidents"))), before)

    def test_unreadable_incident_uses_mtime_and_is_listed(self):
        p = os.path.join(self.st, "incidents", "bad-y-9.json")
        wj(p, "{broken")
        old = os.path.getmtime(p) - 3600 * 24 * 365 * 200  # far before the frozen now
        os.utime(p, (old, old))
        rc, out, _ = reconcile(self.st)
        self.assertTrue(any("bad-y-9" in l and "unreadable" in l for l in lines(out, "FINDING I1:")))


FAIL_SSH = "#!/bin/sh\necho 'ssh: connect to host 192.0.2.20 port 2222: Connection timed out' >&2\nexit 255\n"


class C1_LateAfterClose(Tmp):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.fail_ssh = cls.path("fail-ssh")
        with open(cls.fail_ssh, "w") as f:
            f.write(FAIL_SSH)
        os.chmod(cls.fail_ssh, stat.S_IRWXU)

    def setUp(self):
        self.st = self.path("stateC1-%s" % self._testMethodName)
        self.root = self.path("root-%s" % self._testMethodName)
        self.ssh_log = self.path("ssh-%s.log" % self._testMethodName)
        self.cfg = self.path("cfg-%s.toml" % self._testMethodName)
        with open(self.cfg, "w") as f:
            f.write('[machine.sender-a]\nssh_alias = "ackbird-sender-a"\nboundary = "enforced"\n'
                    'ssh_command = "%s"\nwait_timeout_s = 1\nssh_cap_s = 15\n\n'
                    '[machine.sender-b]\nssh_alias = "ackbird-sender-b"\nboundary = "enforced"\n'
                    'ssh_command = "%s"\nwait_timeout_s = 1\nssh_cap_s = 15\n'
                    % (os.path.join(FAKES, "fake-ssh"), self.fail_ssh))
        self.env = {"FAKE_SSH_LOG": self.ssh_log, "FAKE_RELAY_ROOT": self.root, "ACKBIRD_BIN": BIN}

    def outbox(self, rid, e):
        wj(os.path.join(self.root, rid, "outbox", e + ".json"),
           {"schema": "relay-event/v2", "relay_id": rid, "event_id": e, "kind": "completed"})

    def calls(self):
        try:
            return open(self.ssh_log).read().splitlines()
        except OSError:
            return []

    def test_late_event_found_processed_excluded(self):
        rid = "20990101-closed-01"
        late, done = eid(rid, 2, "late02"), eid(rid, 1, "done01")
        build_state(self.st, relays=[(rid + ".json", manifest(rid, at(hours=-5), closed_at=at(hours=-1)))],
                    processed=[(done, at(hours=-2))])
        self.outbox(rid, done)
        self.outbox(rid, late)
        rc, out, err = reconcile(self.st, self.env, cfg=self.cfg)
        c1 = lines(out, "FINDING C1:")
        self.assertEqual(rc, 1, out + err)
        self.assertEqual(len(c1), 1)
        self.assertIn("late event after close", c1[0])
        self.assertIn(late, c1[0])
        self.assertNotIn(done, c1[0])
        self.assertEqual(len(self.calls()), 1)

    def test_nothing_late_is_clean(self):
        rid = "20990101-closed-02"
        build_state(self.st, relays=[(rid + ".json", manifest(rid, at(hours=-5), closed_at=at(hours=-3)))])
        rc, out, _ = reconcile(self.st, self.env, cfg=self.cfg)
        self.assertEqual((rc, lines(out, "FINDING C1:")), (0, []))
        self.assertIn("C1:0", out)
        self.assertEqual(len(self.calls()), 1)

    def test_only_relays_closed_within_24h_are_probed(self):
        build_state(self.st, relays=[
            ("20990101-old-closed-03.json", manifest("20990101-old-closed-03", at(days=-3), closed_at=at(hours=-25))),
            ("20990101-open-03.json", manifest("20990101-open-03", at(hours=-1)))])
        rc, out, _ = reconcile(self.st, self.env, cfg=self.cfg)
        self.assertEqual((rc, self.calls()), (0, []))

    def test_probe_failure_inconclusive_for_that_relay_only(self):
        ra, rb = "20990101-closed-a", "20990101-closed-b"
        build_state(self.st, relays=[
            (ra + ".json", manifest(ra, at(hours=-5), closed_at=at(hours=-1))),
            (rb + ".json", manifest(rb, at(hours=-5), closed_at=at(hours=-1), machine="sender-b"))])
        self.outbox(ra, eid(ra, 1, "late01"))
        rc, out, _ = reconcile(self.st, self.env, cfg=self.cfg)
        self.assertEqual(rc, 1)  # the relay that could be probed still yields its finding
        self.assertTrue(any(ra in l for l in lines(out, "FINDING C1:")))
        inc = lines(out, "INCONCLUSIVE C1:")
        self.assertEqual(len(inc), 1)
        self.assertIn(rb, inc[0])
        self.assertIn("timeout", inc[0])
        self.assertIn("inconclusive=C1", summary_line(out))

    def test_probe_failure_alone_exit_2(self):
        rb = "20990101-closed-b"
        build_state(self.st, relays=[(rb + ".json", manifest(rb, at(hours=-5), closed_at=at(hours=-1),
                                                              machine="sender-b"))])
        rc, out, _ = reconcile(self.st, self.env, cfg=self.cfg)
        self.assertEqual(rc, 2)

    def test_machine_not_configured_inconclusive(self):
        rc_ = "20990101-closed-c"
        build_state(self.st, relays=[(rc_ + ".json", manifest(rc_, at(hours=-5), closed_at=at(hours=-1),
                                                              machine="sender-z"))])
        rc, out, _ = reconcile(self.st, self.env, cfg=self.cfg)
        self.assertEqual(rc, 2)
        self.assertIn("not in config", out)


class Misc(Tmp):
    def test_closed_past_grace_watch_still_present_is_log_only(self):
        st = self.path("stateM")
        rid = "20990101-closed-w"
        build_state(st, watches=[(rid, manifest(rid, at(hours=-5), closed_at=at(minutes=-20)))])
        rc, out, _ = reconcile(st)
        w1 = lines(out, "FINDING W1:")
        self.assertEqual(rc, 0)
        self.assertEqual(len(w1), 1)
        self.assertIn("(log-only)", w1[0])
        self.assertIn("relay close %s" % rid, w1[0])

    def test_missing_state_dir_inconclusive(self):
        rc, out, _ = reconcile(self.path("does-not-exist"))
        self.assertEqual(rc, 2)

    def test_bad_now_and_arguments(self):
        st = self.path("stateN")
        build_state(st)
        rc, _, _ = reconcile(st, {"ACKBIRD_NOW": "yesterday"})
        self.assertEqual(rc, 2)
        from helpers import run
        rc, _, _ = run(["reconcile", "--extra"], env_extra={"ACKBIRD_STATE_DIR": st})
        self.assertEqual(rc, 2)

    def test_m1_not_configured_is_not_inconclusive(self):
        st = self.path("stateO")
        scenario_b(st, with_l1=False)
        rc, out, _ = reconcile(st)
        self.assertEqual(rc, 0)
        self.assertIn("m1=not-configured", out)
        self.assertIn("M1:-", out)


if __name__ == "__main__":
    unittest.main()

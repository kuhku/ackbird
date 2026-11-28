"""Port of the live watcher suite (42 checks, groups A-K) to `ackbird watch`.

The live suite ran the hook script against a scratch state dir with the wait
program local; here the real `ackbird watch --once` runs with a fake ssh
(tests/fakes/fake-ssh) that executes the real `ackbird wait` against a fake
relay root. One method per live check, numbered in the live order within
each group; groups are split into classes so each has the state it needs.

Expectations that differ from the live suite, and why (see build-report-2):
  - "wake" now means "the wake adapter handed the batch off" (jsonl adapter
    writing to a scratch file); the payload is the batch.
  - Incidents travel in the wake batch of a run with a live watch (proposal
    4.1), so F9 (escalation in live mode) is a wake carrying the incident,
    and group J checks batch delivery instead of the separate live hook.
  - H and I use a shadow-only watch: shadow never calls the adapter, so
    their decisions stay silent exactly as in the live suite.
"""
import json
import os
import unittest

from watchlib import MACHINE, RUN, Harness

R1 = "20990101-demo-01"
R2 = "20990101-demo-02"
E1 = R1 + ".sender-a.1.dddd0001"
E2 = R2 + ".sender-a.1.eeee0001"
E3 = R2 + ".sender-a.2.eeee0002"
EB = R1 + ".sender-a.2.ffff0002"


class A_NoWatch(Harness):
    def test_A1_no_watch_silent(self):
        self.assertEqual(self.watch_run()["decision"], "silent")

    def test_A2_no_health_or_log_written(self):
        self.watch_run()
        self.assertEqual((self.files("watch-health"), self.files("logs")), ([], []))


class B_Expired(Harness):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.watch(cls, R1, "shadow", -60)

    def test_B1_expired_silent(self):
        self.watch_run()
        self.watch_run()
        self.assertEqual(self.dec["decision"], "silent")

    def test_B2_one_incident_no_ssh_no_health(self):
        self.watch_run()
        self.assertEqual(len(self.files("incidents", "watch-expired-", ".json")), 1)
        self.assertEqual(self.files("watch-health"), [])
        self.assertEqual(self.ssh_calls(), [])


class C_to_H_Shadow(Harness):
    """C shadow event, D exclusion, E re-wake ladder, G gc, H bad file."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.watch(cls, R1, "shadow", 3600)
        cls.event(cls, R1, E1)

    def test_C1_shadow_event_silent(self):
        self.assertEqual(self.watch_run()["decision"], "silent")
        self.assertEqual(self.batch_lines(), [])  # shadow never calls the adapter

    def test_C2_pending_shadow_one_shadow_wake(self):
        self.assertEqual(self.pend(E1), "shadow 1 initial shadow")

    def test_C3_inbox_copy(self):
        self.assertEqual(self.files("inbox", E1), [E1 + ".json"])

    def test_C4_log_would_wake(self):
        self.assertEqual(len(self.logs("would_wake")), 1)

    def test_C5_health_ok(self):
        h = self.health()
        self.assertEqual((h["consecutive_failures"], h["last_ok_at"] is not None), (0, True))

    def test_D1_pending_excluded_no_reregister(self):
        self.watch_run()
        self.assertEqual(len(self.logs("register")), 1)

    def test_E1_170s_no_rewake(self):
        self.backdate(E1, "wake", 170)
        self.watch_run()
        self.assertEqual(self.pend(E1), "shadow 1 initial shadow")

    def test_E2_190s_shadow_rewake2(self):
        self.backdate(E1, "wake", 20)
        self.watch_run()
        self.assertEqual(self.pend(E1), "shadow 2 rewake shadow")

    def test_E3_590s_no_third(self):
        self.backdate(E1, "wake", 590)
        self.watch_run()
        self.assertEqual(self.pend(E1), "shadow 2 rewake shadow")

    def test_E4_610s_shadow_rewake3(self):
        self.backdate(E1, "wake", 20)
        self.watch_run()
        self.assertEqual(self.pend(E1), "shadow 3 rewake shadow")

    def test_E5_plus610s_escalated_shadow(self):
        self.backdate(E1, "wake", 610)
        self.watch_run()
        self.assertEqual(self.pend(E1), "escalated 3 rewake shadow")

    def test_E6_shadow_escalation_no_incident_logged(self):
        self.assertEqual((len(self.files("incidents")), len(self.logs("would_escalate"))), (0, 1))

    def test_E7_decision_stayed_silent(self):
        self.assertEqual(self.dec["decision"], "silent")

    def test_G1_gc_removes_processed_pending(self):
        with open(os.path.join(self.s, "processed.jsonl"), "a") as f:
            f.write(json.dumps({"event_id": E1, "payload_sha256": "x", "run_id": RUN,
                                "via": "secondary", "processed_at": "t"}) + "\n")
        self.watch_run()
        self.assertEqual(self.pend(E1), "none")

    def test_H1_bad_one_quarantine_one_incident(self):
        p = self.event(R1, EB, raw="{broken")
        t = os.path.getmtime(p) - 30
        os.utime(p, (t, t))
        self.watch_run()
        self.watch_run()
        self.assertEqual((len(self.files("quarantine", EB + ".bad.")),
                          len(self.files("incidents", "bad-" + EB))), (1, 1))

    def test_H2_bad_silent(self):
        self.assertEqual(self.dec["decision"], "silent")
        os.unlink(os.path.join(self.root, R1, "outbox", EB + ".json"))


class F_Live(Harness):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.watch(cls, R2, "live", 3600)
        cls.event(cls, R2, E2)

    def test_F01_live_event_wake(self):
        self.assertEqual(self.watch_run()["decision"], "wake")
        self.assertTrue(self.dec["handed_off"])

    def test_F02_wake_payload_event_ids(self):
        b = self.batch_lines()
        self.assertEqual([[w["event_id"] for w in x["wakes"]] for x in b], [[E2]])
        self.assertEqual(self.dec["batch"], b[-1])

    def test_F03_pending_woken(self):
        self.assertEqual(self.pend(E2), "woken 1 initial live")

    def test_F04_next_run_silent_no_duplicate(self):
        self.assertEqual(self.watch_run()["decision"], "silent")
        self.assertEqual(len(self.batch_lines()), 1)

    def test_F05_live_rewake2(self):
        self.backdate(E2, "wake", 200)
        self.watch_run()
        self.assertEqual("%s %s" % (self.dec["decision"], self.pend(E2)), "wake woken 2 rewake live")
        self.assertEqual([(w["kind"], w["wake_no"]) for w in self.dec["batch"]["wakes"]], [("rewake", 2)])

    def test_F06_claim(self):
        self.assertEqual(self.st("claim", E2), "CLAIMED")

    def test_F07_claimed_no_rewake(self):
        self.backdate(E2, "wake", 900)
        self.watch_run()
        self.assertEqual("%s %s" % (self.dec["decision"], " ".join(self.pend(E2).split()[:2])),
                         "silent claimed 2")

    def test_F08_claimed_21min_resume(self):
        self.backdate(E2, "claimed", 1300)
        self.watch_run()
        self.assertEqual("%s %s" % (self.dec["decision"], self.pend(E2)), "wake claimed 3 resume live")

    def test_F09_resume_unacked_escalate_incident(self):
        # live suite: "silent escalated 1"; here the incident rides in the batch
        self.backdate(E2, "wake", 1300)
        self.watch_run()
        b = self.dec["batch"]
        self.assertEqual((self.dec["decision"], self.pend(E2).split()[0],
                          len(self.files("incidents", "escalated-" + E2, ".json"))),
                         ("wake", "escalated", 1))
        self.assertEqual((b["wakes"], [i["id"] for i in b["incidents"]]), ([], ["escalated-" + E2]))

    def test_F10_ack(self):
        self.assertEqual(self.st("ack", E2, RUN, "outbox"), "PROCESSED")

    def test_F11_after_ack_silent_pending_gone(self):
        self.watch_run()
        self.assertEqual("%s %s" % (self.dec["decision"], self.pend(E2)), "silent none")


class K_DryRun(Harness):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.watch(cls, R2, "live", 3600)
        cls.event(cls, R2, E3)

    def test_K1_dry_run_silent_no_pending_state_unchanged(self):
        before = self.state_digest()
        self.watch_run("--dry-run")
        self.assertEqual("%s %s %s" % (self.dec["decision"], self.pend(E3),
                                       "same" if self.state_digest() == before else "changed"),
                         "silent none same")
        self.assertEqual(self.dec["would_wake"], [E3])
        self.assertEqual(self.batch_lines(), [])


class I_Failures(Harness):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.watch(cls, R1, "shadow", 3600)

    def test_I1_hostkey_disabled_incident(self):
        self.watch_run(env={"FAKE_SSH_MODE": "hostkey"})
        h = self.health()
        self.assertEqual("%s %s %d" % (h["disabled_reason"], h["last_error_class"],
                                       len(self.files("incidents", "watch-disabled-%s-hostkey" % MACHINE))),
                         "hostkey hostkey 1")

    def test_I2_disabled_no_further_attempts(self):
        n = len(self.ssh_calls())
        self.watch_run(env={"FAKE_SSH_MODE": "hostkey"})
        self.assertEqual(len(self.ssh_calls()), n)

    def test_I3_timeout_backoff(self):
        os.unlink(os.path.join(self.s, "watch-health", MACHINE + ".json"))
        self.watch_run(env={"FAKE_SSH_MODE": "timeout"})
        h = self.health()
        self.assertEqual((h["last_error_class"], h["consecutive_failures"], h["next_attempt_at"] is not None),
                         ("timeout", 1, True))

    def test_I4_within_backoff_skipped(self):
        n = len(self.ssh_calls())
        self.watch_run(env={"FAKE_SSH_MODE": "timeout"})
        self.assertEqual(len(self.ssh_calls()), n)

    def test_I5_failures_over_5min_incident_backoff10(self):
        from watchlib import utc_iso
        self.set_health(next_attempt_at=utc_iso(-1), first_failure_at=utc_iso(-400))
        self.watch_run(env={"FAKE_SSH_MODE": "timeout"})
        self.assertEqual((self.health()["consecutive_failures"],
                          len(self.files("incidents", "watch-health-%s-" % MACHINE))), (2, 1))

    def test_I6_recovery_waits_for_backoff_window(self):
        self.watch_run()
        self.assertEqual("ok" if self.health()["consecutive_failures"] == 0 else "skip", "skip")

    def test_I7_recovery_resets_failures(self):
        self.set_health(next_attempt_at=None)
        self.watch_run()
        h = self.health()
        self.assertEqual((h["consecutive_failures"], h["first_failure_at"]), (0, None))


class J_Incidents(Harness):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.watch(cls, R2, "live", 3600)
        for k in ("bad-x-1", "conflict-x-2", "watch-health-x-3"):
            cls.incident(cls, k)
        cls.incident(cls, "other-owner-1", owner="someone-else")
        cls.incident(cls, "already-1", reported=True)

    def test_J1_incidents_wake_with_all(self):
        self.watch_run()
        ids = [i["id"] for i in self.dec["batch"]["incidents"]]
        self.assertEqual((self.dec["decision"], ids),
                         ("wake", ["bad-x-1", "conflict-x-2", "watch-health-x-3"]))

    def test_J2_reported_markers_written(self):
        self.assertEqual(len(self.files("incidents", suffix=".reported")), 4)

    def test_J3_second_run_silent(self):
        self.assertEqual(self.watch_run()["decision"], "silent")
        self.assertEqual(len(self.batch_lines()), 1)


if __name__ == "__main__":
    unittest.main()

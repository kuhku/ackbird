"""New in build 3: `ackbird watchdog` (all three ways), `ackbird verify` (with
and without report_fetch), and the watcher's trial guard. Fake ssh harness
from build 2; synthetic fixtures only."""
import datetime
import json
import os
import shutil
import stat
import unittest

from helpers import run
from watchlib import MACHINE, OWNER, Harness, utc_iso

R1 = "20990101-demo-01"


def iso_now(**kw):
    return (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(**kw)).isoformat()


class Isolated(Harness):
    @classmethod
    def setUpClass(cls):
        pass

    @classmethod
    def tearDownClass(cls):
        pass

    def setUp(self):
        self.make_world(self)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def use(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)
        self.write_config()

    def manifest(self, rid=R1, runs=(("demo-run-01", "agent-a"),), **kw):
        m = {"relay_id": rid, "machine": MACHINE, "ssh_alias": "ackbird-" + MACHINE, "owner": OWNER,
             "runs": [{"run_id": r, "agent": a} for r, a in runs], "mode": "live",
             "expires_at": iso_now(minutes=-5), "opened_at": iso_now(hours=-3)}
        m.update(kw)
        d = os.path.join(self.s, "relays")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, rid + ".json"), "w") as f:
            json.dump(m, f)
        return m

    def envelope(self, eid, kind="completed", run_id="demo-run-01", **kw):
        rid = eid.split(".")[0]
        e = {"schema": "relay-event/v2", "relay_id": rid, "event_id": eid, "owner_chat_id": "someone-claimed",
             "machine": MACHINE, "agent": "agent-a", "run_id": run_id, "brief_version": "1", "kind": kind,
             "occurred_at": "2099-01-01T09:00:00+09:00", "source": "ackbird-emit/1",
             "state_seq": int(eid.split(".")[2]), "report_location": None, "summary": "done",
             "needs_user_action": False}
        if kind in ("blocked", "decision"):
            e["action"] = {"question": "q", "options": None, "recommendation": None, "blocked_on": None}
        e.update(kw)
        return e

    def processed_event(self, env):
        d = os.path.join(self.s, "inbox")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, env["event_id"] + ".json"), "w") as f:
            json.dump(env, f)
        with open(os.path.join(self.s, "processed.jsonl"), "a") as f:
            f.write(json.dumps({"event_id": env["event_id"], "payload_sha256": "0" * 64,
                                "run_id": env["run_id"], "via": "outbox", "processed_at": utc_iso()}) + "\n")

    def tool(self, *args):
        rc, out, err = run(list(args), home=self.home, env_extra=self.env)
        self.rc, self.err = rc, err
        return out.strip()


class Watchdog(Isolated):
    def wd(self):
        return self.tool("watchdog", "--relay", R1)

    def test_not_due_is_silent(self):
        self.manifest(expires_at=iso_now(hours=1))
        out = self.wd()
        self.assertEqual(self.rc, 0)
        self.assertTrue(out.startswith("SILENT %s: not due" % R1), out)
        self.assertEqual(self.ssh_calls(), [])

    def test_closed_relay_is_silent(self):
        self.manifest(closed_at=iso_now(minutes=-1))
        self.assertTrue(self.wd().startswith("SILENT"))
        self.assertEqual(self.rc, 0)

    def test_way1_all_runs_terminal_silent(self):
        self.manifest(runs=(("demo-run-01", "agent-a"), ("demo-run-02", "agent-b")))
        self.processed_event(self.envelope(R1 + ".sender-a.1.aaaa0001"))
        self.processed_event(self.envelope(R1 + ".sender-a.2.aaaa0002", kind="error", run_id="demo-run-02",
                                           agent="agent-b"))
        out = self.wd()
        self.assertEqual(self.rc, 0)
        self.assertIn("all 2 run(s)", out)
        self.assertEqual(self.ssh_calls(), [])

    def test_non_terminal_event_does_not_count(self):
        self.manifest()
        self.processed_event(self.envelope(R1 + ".sender-a.1.aaaa0001", kind="decision"))
        out = self.wd()   # not terminal -> way 3: probe, nothing -> no completion notice
        self.assertEqual(self.rc, 1)
        self.assertTrue(out.startswith("FINDING no-completion-notice"), out)

    def test_way2_pending_delayed_once(self):
        self.manifest()
        d = os.path.join(self.s, "pending")
        os.makedirs(d)
        with open(os.path.join(d, R1 + ".sender-a.1.aaaa0001.json"), "w") as f:
            json.dump({"event_id": R1 + ".sender-a.1.aaaa0001", "relay_id": R1}, f)
        out = self.wd()
        self.assertEqual(self.rc, 1)
        self.assertTrue(out.startswith("FINDING delayed %s" % R1), out)
        inc = self.files("incidents", "watchdog-delayed-")
        self.assertEqual(len(inc), 1)
        with open(os.path.join(self.s, "incidents", inc[0])) as f:
            rec = json.load(f)
        self.assertEqual((rec["machine"], rec["owner"], rec["detail"]["relay_id"]), (MACHINE, OWNER, R1))
        out = self.wd()   # the incident now exists: no second report
        self.assertEqual(self.rc, 0)
        self.assertTrue(out.startswith("SILENT"), out)
        self.assertEqual(self.ssh_calls(), [])

    def test_way2_existing_escalation_incident_suppresses(self):
        self.manifest()
        os.makedirs(os.path.join(self.s, "pending"))
        with open(os.path.join(self.s, "pending", R1 + ".sender-a.1.aaaa0001.json"), "w") as f:
            json.dump({"event_id": R1 + ".sender-a.1.aaaa0001"}, f)
        self.incident("escalated-%s.sender-a.1.aaaa0001" % R1)
        out = self.wd()
        self.assertEqual(self.rc, 0)
        self.assertIn("already exists", out)
        self.assertEqual(self.files("incidents", "watchdog-"), [])

    def test_way2_other_relay_with_longer_id_does_not_suppress(self):
        self.manifest()
        os.makedirs(os.path.join(self.s, "pending"))
        with open(os.path.join(self.s, "pending", R1 + ".sender-a.1.aaaa0001.json"), "w") as f:
            json.dump({"event_id": R1 + ".sender-a.1.aaaa0001"}, f)
        self.incident("escalated-%s0.sender-a.1.aaaa0001" % R1)   # relay 20990101-demo-010
        self.incident("watchdog-delayed-%s0" % R1)
        out = self.wd()
        self.assertEqual(self.rc, 1)
        self.assertTrue(out.startswith("FINDING delayed %s" % R1), out)

    def test_way3_found_unprocessed_does_not_register_or_wake(self):
        self.manifest()
        self.event(R1, R1 + ".sender-a.1.aaaa0001")
        before = sorted(os.listdir(self.s))
        out = self.wd()
        self.assertEqual(self.rc, 1)
        self.assertTrue(out.startswith("FINDING found-unprocessed"), out)
        self.assertIn(R1 + ".sender-a.1.aaaa0001", out)
        self.assertEqual(sorted(os.listdir(self.s)), before)  # no pending/, inbox/, incidents/
        self.assertEqual((self.batch_lines(), len(self.ssh_calls())), ([], 1))

    def test_way3_no_completion_notice_once(self):
        self.manifest()
        out = self.wd()
        self.assertEqual(self.rc, 1)
        self.assertTrue(out.startswith("FINDING no-completion-notice"), out)
        self.assertEqual(len(self.files("incidents", "watchdog-no-completion-%s" % R1)), 1)
        out = self.wd()
        self.assertEqual(self.rc, 0)
        self.assertIn("already reported", out)
        self.assertEqual(len(self.files("incidents", "watchdog-no-completion-")), 1)

    def test_way3_probe_failure(self):
        self.manifest()
        rc, out, _ = run(["watchdog", "--relay", R1], home=self.home,
                         env_extra=dict(self.env, FAKE_SSH_MODE="timeout"))
        self.assertEqual(rc, 1)
        self.assertTrue(out.startswith("FINDING probe-failed"), out)
        self.assertEqual(self.files("incidents"), [])

    def test_usage_and_missing_manifest(self):
        self.tool("watchdog")
        self.assertEqual(self.rc, 2)
        self.tool("watchdog", "--relay", "../x")
        self.assertEqual(self.rc, 2)
        self.tool("watchdog", "--relay", R1)
        self.assertEqual(self.rc, 2)
        self.assertIn("no readable manifest", self.err)


FETCH = r'''#!/bin/sh
# fake report_fetch: <machine> <path>; answer from $FETCH_ANSWER, mode $FETCH_MODE
printf '%s\n' "$*" >> "$FETCH_CALLS"
case ${FETCH_MODE:-ok} in
  ok) cat "$FETCH_ANSWER" ;;
  fail) echo "no route" >&2; exit 4 ;;
  garbage) echo "<html>" ;;
esac
'''


class Verify(Isolated):
    EID = R1 + ".sender-a.3.k3x9q2"

    def setUp(self):
        super().setUp()
        self.fetch = os.path.join(self.tmp, "report-fetch")
        with open(self.fetch, "w") as f:
            f.write(FETCH)
        os.chmod(self.fetch, stat.S_IRWXU)
        self.answer = os.path.join(self.tmp, "answer.json")
        with open(self.answer, "w") as f:
            json.dump({"sha256": "a" * 64, "lines": 12}, f)
        self.env.update(FETCH_ANSWER=self.answer, FETCH_CALLS=os.path.join(self.tmp, "fetch.log"))
        self.manifest(runs=(("demo-run-01", "agent-a"),))
        self.report = {"machine": MACHINE, "path": "/home/sender-a/relay/%s/report.md" % R1,
                       "sha256": "a" * 64, "lines": 12}

    def put(self, env):
        d = os.path.join(self.s, "inbox")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, self.EID + ".json"), "w") as f:
            json.dump(env, f)

    def verify(self, **env):
        rc, out, err = run(["verify", self.EID], home=self.home, env_extra=dict(self.env, **env))
        self.rc = rc
        return json.loads(out) if out.strip() else None

    def by_name(self, res):
        return {c["name"]: c for c in res["checks"]}

    def test_without_report_fetch_unverified_ok(self):
        self.put(self.envelope(self.EID, report_location=self.report))
        res = self.verify()
        self.assertEqual((self.rc, res["ok"], res["report"]), (0, True, "unverified"))
        self.assertIsNone(self.by_name(res)["report"]["ok"])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "fetch.log")))

    def test_with_report_fetch_verified(self):
        self.use(report_fetch=self.fetch)
        self.put(self.envelope(self.EID, report_location=self.report))
        res = self.verify()
        self.assertEqual((self.rc, res["ok"], res["report"]), (0, True, "verified"))
        with open(os.path.join(self.tmp, "fetch.log")) as f:
            self.assertEqual(f.read().split(), [MACHINE, self.report["path"]])

    def test_with_report_fetch_mismatch_not_ok(self):
        self.use(report_fetch=self.fetch)
        self.put(self.envelope(self.EID, report_location=dict(self.report, lines=13)))
        res = self.verify()
        self.assertEqual((self.rc, res["ok"], res["report"]), (1, False, "mismatch"))
        self.assertFalse(self.by_name(res)["report"]["ok"])

    def test_fetch_failure_is_unverified_not_failure(self):
        self.use(report_fetch=self.fetch)
        self.put(self.envelope(self.EID, report_location=self.report))
        for mode in ("fail", "garbage"):
            res = self.verify(FETCH_MODE=mode)
            self.assertEqual((self.rc, res["ok"], res["report"]), (0, True, "unverified"), mode)

    def test_no_report_location_unverified(self):
        self.use(report_fetch=self.fetch)
        self.put(self.envelope(self.EID))
        res = self.verify()
        self.assertEqual((res["ok"], res["report"]), (True, "unverified"))

    def test_manifest_checks_decide_ok(self):
        self.put(self.envelope(self.EID, agent="agent-b"))
        res = self.verify()
        self.assertEqual((self.rc, res["ok"]), (1, False))
        self.assertFalse(self.by_name(res)["agent"]["ok"])

    def test_owner_claim_ignored(self):
        self.put(self.envelope(self.EID, owner_chat_id="not-the-manifest-owner"))
        self.assertTrue(self.verify()["ok"])

    def test_invalid_envelope_not_ok(self):
        self.put(self.envelope(self.EID, source="someone-else/1"))
        res = self.verify()
        self.assertEqual((self.rc, res["ok"]), (1, False))
        self.assertIn("source must be", self.by_name(res)["envelope"]["detail"])

    def test_missing_inbox_and_manifest(self):
        res = self.verify()
        self.assertEqual((self.rc, res["ok"]), (1, False))
        self.assertFalse(self.by_name(res)["inbox"]["ok"])
        os.unlink(os.path.join(self.s, "relays", R1 + ".json"))
        self.put(self.envelope(self.EID))
        res = self.verify()
        self.assertFalse(self.by_name(res)["manifest"]["ok"])

    def test_usage(self):
        rc, _, _ = run(["verify", "../etc"], home=self.home, env_extra=self.env)
        self.assertEqual(rc, 2)


class TrialGuard(Isolated):
    def test_live_on_trial_refused_with_log_and_health_note(self):
        self.use(boundary="none-TRIAL")
        self.watch(R1, "live", 3600)
        self.event(R1, R1 + ".sender-a.1.aaaa0001")
        rc, out, err = run(["watch", "--once", "--machine", MACHINE, "--owner", OWNER],
                           home=self.home, env_extra=self.env)
        self.assertEqual((rc, out), (2, ""))
        self.assertIn("ack_trial = true", err)
        self.assertEqual(self.ssh_calls(), [])
        self.assertEqual(self.pend(R1 + ".sender-a.1.aaaa0001"), "none")
        logs = self.logs("trial_refused")
        self.assertEqual((len(logs), logs[0]["relays"], logs[0]["boundary"]), (1, [R1], "none-TRIAL"))
        h = self.health()
        self.assertIn("trial_refused_at", h)
        self.assertIn("none-TRIAL", h["note"])

    def test_loop_also_refused(self):
        self.use(boundary="none-TRIAL")
        self.watch(R1, "live", 3600)
        rc, _, err = run(["watch", "--loop", "--machine", MACHINE, "--owner", OWNER, "--interval", "1",
                          "--max-runs", "2"], home=self.home, env_extra=self.env)
        self.assertEqual(rc, 2)
        self.assertEqual(self.ssh_calls(), [])

    def test_ack_trial_allows_live(self):
        self.use(boundary="none-TRIAL", ack_trial=True)
        self.watch(R1, "live", 3600)
        self.event(R1, R1 + ".sender-a.1.aaaa0001")
        d = self.watch_run()
        self.assertEqual((d["decision"], d["boundary"]), ("wake", "none-TRIAL"))

    def test_shadow_unaffected(self):
        self.use(boundary="none-TRIAL")
        self.watch(R1, "shadow", 3600)
        self.event(R1, R1 + ".sender-a.1.aaaa0001")
        d = self.watch_run()
        self.assertEqual(d["decision"], "silent")
        self.assertEqual(self.pend(R1 + ".sender-a.1.aaaa0001"), "shadow 1 initial shadow")
        self.assertEqual(self.logs("trial_refused"), [])

    def test_enforced_machine_unaffected(self):
        self.watch(R1, "live", 3600)
        self.assertEqual(self.watch_run()["decision"], "silent")
        self.assertEqual(self.logs("trial_refused"), [])

    def test_ack_trial_must_be_boolean(self):
        with open(self.cfg) as f:
            text = f.read().replace("health_incident_s = 300\n", "health_incident_s = 300\nack_trial = \"yes\"\n")
        with open(self.cfg, "w") as f:
            f.write(text)
        self.watch(R1, "live", 3600)
        rc, _, err = run(["watch", "--once", "--machine", MACHINE, "--owner", OWNER],
                         home=self.home, env_extra=self.env)
        self.assertEqual(rc, 2)
        self.assertIn("true or false", err)


if __name__ == "__main__":
    unittest.main()

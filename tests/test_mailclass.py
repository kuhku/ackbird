"""Port of the live mail pre-filter suite (10 checks) to `ackbird mail-classify`,
plus new cases. The live suite read real mails from a real mailbox and the
real state dir; here every envelope is a synthetic file and the "real state"
is a synthetic processed log. Live order kept: 1-4 against a populated
state, 5-10 against a scratch state."""
import datetime
import json
import os
import shutil
import tempfile
import unittest

from helpers import canonical_hash, jsonl, run

RID = "20990101-demo-01"
EID = RID + ".sender-a.1.aaaa0001"
EID2 = RID + ".sender-a.2.aaaa0002"
NOW = datetime.datetime(2099, 1, 1, 12, 0, tzinfo=datetime.timezone.utc)


def at(**kw):
    return (NOW + datetime.timedelta(**kw)).isoformat()


def envelope(eid=EID, occurred=None, summary="done"):
    return {"schema": "relay-event/v2", "relay_id": eid.split(".")[0], "event_id": eid,
            "owner_chat_id": "coordinator", "machine": "sender-a", "agent": "agent-a",
            "run_id": "demo-run-01", "brief_version": "1", "kind": "completed",
            "occurred_at": occurred or at(hours=-3), "source": "ackbird-emit/1",
            "state_seq": int(eid.split(".")[2]), "report_location": None,
            "summary": summary, "needs_user_action": False}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ackbird-mc-")
        self.s = os.path.join(self.tmp, "state")
        for d in ("watches", "pending", "logs", "relays"):
            os.makedirs(os.path.join(self.s, d))
        open(os.path.join(self.s, "processed.jsonl"), "w").close()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def file(self, name, obj=None, raw=None):
        p = os.path.join(self.tmp, name)
        with open(p, "w") as f:
            f.write(raw if raw is not None else json.dumps(obj))
        return p

    def mc(self, path, now=NOW):
        rc, out, err = run(["mail-classify", path],
                           env_extra={"ACKBIRD_STATE_DIR": self.s, "ACKBIRD_NOW": now.isoformat()})
        self.rc, self.err = rc, err
        return out.strip()

    def log_lines(self):
        out = []
        for n in sorted(os.listdir(os.path.join(self.s, "logs"))):
            out += jsonl(open(os.path.join(self.s, "logs", n)).read())
        return out

    def processed(self, env, via="outbox"):
        with open(os.path.join(self.s, "processed.jsonl"), "a") as f:
            f.write(json.dumps({"event_id": env["event_id"], "payload_sha256": canonical_hash(env),
                                "run_id": "demo-run-01", "via": via, "processed_at": at(hours=-2)}) + "\n")

    def watch(self, mode="shadow", **kw):
        w = {"relay_id": RID, "machine": "sender-a", "owner": "coordinator", "mode": mode,
             "opened_at": at(days=-1), "expires_at": at(hours=1)}
        w.update(kw)
        with open(os.path.join(self.s, "watches", RID + ".json"), "w") as f:
            json.dump(w, f)

    def pending(self, discovered_s_ago, claimed):
        with open(os.path.join(self.s, "pending", EID + ".json"), "w") as f:
            json.dump({"event_id": EID, "discovered_at": at(seconds=-discovered_s_ago),
                       "claimed_at": at() if claimed else None, "state": "shadow",
                       "payload_sha256": "x"}, f)


class LivePort(Base):
    """The 10 live checks, one method each, in the live order (they share one
    scratch world, like the live script)."""

    @classmethod
    def setUpClass(cls):
        w = cls("test_01_processed_absorbed")
        Base.setUp(w)
        cls.w = w
        e1, e2 = envelope(), envelope(EID2)
        w.processed(e1)
        w.processed(e2, via="secondary")
        cls.f1 = w.file("e1.json", e1)
        # e2 arrives line-wrapped by the transport: a raw newline inside a string
        cls.f2 = w.file("e2.json", raw=json.dumps(e2).replace('"done"', '"do\nne"'))
        cls.f3 = w.file("note.json", {"subject": "lunch?", "text": "not an envelope"})
        cls.snap = open(os.path.join(w.s, "processed.jsonl"), "rb").read()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.w.tmp)

    def setUp(self):
        self.tmp, self.s = self.w.tmp, self.w.s

    def tearDown(self):
        pass

    def test_01_processed_absorbed(self):          # live: proto mail (real state)
        self.assertEqual(self.mc(self.f1), "ABSORB_PROCESSED")
        self.assertTrue(self.log_lines()[-1]["payload_match"])

    def test_02_wrapped_copy_absorbed(self):       # live: exp-01 mail (real state)
        self.assertEqual(self.mc(self.f2), "ABSORB_PROCESSED")
        last = self.log_lines()[-1]
        self.assertEqual((last["lenient_parse"], last["payload_match"]), (True, False))

    def test_03_non_relay(self):
        self.assertEqual((self.mc(self.f3), self.rc), ("NOT_RELAY", 0))

    def test_04_state_unchanged_except_logs(self):
        for d in ("pending", "watches", "relays"):
            self.assertEqual(os.listdir(os.path.join(self.s, d)), [])
        self.assertEqual(open(os.path.join(self.s, "processed.jsonl"), "rb").read(), self.snap)

    def test_05_scratch_nothing_known_no_watch(self):
        open(os.path.join(self.s, "processed.jsonl"), "w").close()  # now a scratch state
        type(self).f = self.file("e.json", envelope())
        self.assertEqual(self.mc(self.f), "PASS_NEW")

    def test_06_active_watch_event_hours_old(self):
        self.watch()
        self.assertEqual(self.mc(self.f), "CANARY_PASS")

    def test_07_fresh_unclaimed_pending(self):
        self.pending(30, False)
        self.assertEqual(self.mc(self.f), "ABSORB_PENDING")

    def test_08_old_but_claimed_pending(self):
        self.pending(900, True)
        self.assertEqual(self.mc(self.f), "ABSORB_PENDING")

    def test_09_unclaimed_pending_over_10_min(self):
        self.pending(900, False)
        self.assertEqual(self.mc(self.f), "PASS_STALE")

    def test_10_one_log_line_per_call(self):
        self.assertEqual(len(self.log_lines()), 8)  # 3 populated-state calls + 5 scratch calls


class New(Base):
    def test_canary_needs_60s_lead(self):
        self.watch()
        self.assertEqual(self.mc(self.file("e.json", envelope(occurred=at(seconds=-30)))), "PASS_NEW")
        self.assertEqual(self.mc(self.file("e.json", envelope(occurred=at(seconds=-60)))), "CANARY_PASS")

    def test_canary_when_watch_was_active_at_occurred(self):
        # watch closed 2 h ago (grace long over): it was active when the event occurred
        self.watch(closed_at=at(hours=-2), expires_at=at(hours=5))
        self.assertEqual(self.mc(self.file("e.json", envelope(occurred=at(hours=-3)))), "CANARY_PASS")
        # an event from after the grace: the watch was not active then, and is not now
        self.assertEqual(self.mc(self.file("e.json", envelope(occurred=at(minutes=-30)))), "PASS_NEW")

    def test_no_watch_or_expired_watch_is_pass_new(self):
        self.watch(expires_at=at(hours=-5), opened_at=at(days=-2))
        self.assertEqual(self.mc(self.file("e.json", envelope(occurred=at(hours=-3)))), "PASS_NEW")

    def test_manifest_counts_when_watch_file_is_gone(self):
        with open(os.path.join(self.s, "relays", RID + ".json"), "w") as f:
            json.dump({"relay_id": RID, "mode": "live", "opened_at": at(days=-1),
                       "expires_at": at(hours=1)}, f)
        self.assertEqual(self.mc(self.file("e.json", envelope())), "CANARY_PASS")

    def test_not_relay_variants(self):
        e = envelope()
        cases = {
            "nan": json.dumps(e)[:-1] + ', "x": NaN}',
            "dup": json.dumps(e)[:-1] + ', "summary": "b"}',
            "big": json.dumps(dict(e, summary="x" * 20000)),
            "schema": json.dumps(dict(e, schema="relay-event/v1")),
            "ids": json.dumps(dict(e, event_id="20990101-demo-02.sender-a.1.aaaa0001")),
            "path": json.dumps(dict(e, event_id="../../etc/passwd")),
            "list": "[1, 2]",
            "garbage": "{nope",
        }
        for name, raw in cases.items():
            self.assertEqual(self.mc(self.file(name + ".json", raw=raw)), "NOT_RELAY", name)
        self.assertEqual(self.mc(os.path.join(self.tmp, "missing.json")), "NOT_RELAY")
        notes = [l.get("note", "") for l in self.log_lines()]
        self.assertTrue(any("duplicate key" in n for n in notes))
        self.assertTrue(any("too large" in n for n in notes))

    def test_usage_exit_2(self):
        rc, _, _ = run(["mail-classify"], env_extra={"ACKBIRD_STATE_DIR": self.s})
        self.assertEqual(rc, 2)
        rc, _, _ = run(["mail-classify", "a", "b"], env_extra={"ACKBIRD_STATE_DIR": self.s})
        self.assertEqual(rc, 2)

    def test_never_mutates_state_except_its_log(self):
        self.watch()
        self.pending(900, False)
        before = {k: v for k, v in self._snapshot().items() if not k.startswith("logs/")}
        for _ in range(3):
            self.mc(self.file("e.json", envelope()))
        after = {k: v for k, v in self._snapshot().items() if not k.startswith("logs/")}
        self.assertEqual(after, before)

    def _snapshot(self):
        out = {}
        for d, _, fs in os.walk(self.s):
            for n in fs:
                p = os.path.join(d, n)
                st = os.stat(p)
                out[os.path.relpath(p, self.s)] = (st.st_mtime_ns, open(p, "rb").read())
        return out


if __name__ == "__main__":
    unittest.main()

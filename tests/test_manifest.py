"""Relay manifests and `ackbird relay open|close|list`."""
import datetime
import json
import os
import shutil
import tempfile
import unittest

import helpers  # noqa: F401
from helpers import jsonl, run
from ackbird import manifest as M

RID = "20990101-demo-01"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ackbird-relay-")
        self.s = os.path.join(self.tmp, "state")
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.cfg = os.path.join(self.tmp, "config.toml")
        with open(self.cfg, "w") as f:
            f.write('[machine.sender-a]\nssh_alias = "ackbird-sender-a"\nboundary = "enforced"\n')
        self.env = {"ACKBIRD_STATE_DIR": self.s, "ACKBIRD_CONFIG": self.cfg}

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def relay(self, *args):
        rc, out, err = run(["relay"] + list(args), home=self.home, env_extra=self.env)
        self.rc, self.err = rc, err
        return out.strip()

    def open_default(self, *extra):
        return self.relay("open", RID, "--machine", "sender-a", "--owner", "coordinator",
                          "--run", "demo-run-01:agent-a", *extra)

    def read(self, sub):
        with open(os.path.join(self.s, sub, RID + ".json")) as f:
            return json.load(f)

    def backdate_closed(self, sec):
        for sub in ("relays", "watches"):
            p = os.path.join(self.s, sub, RID + ".json")
            if os.path.exists(p):
                d = self.read(sub)
                t = datetime.datetime.fromisoformat(d["closed_at"]) - datetime.timedelta(seconds=sec)
                d["closed_at"] = t.isoformat()
                with open(p, "w") as f:
                    json.dump(d, f)


class Open(Base):
    def test_open_writes_manifest_and_identical_watch(self):
        self.assertEqual((self.open_default("--run", "demo-run-02:agent-b", "--mode", "live"), self.rc),
                         ("OPENED", 0))
        man, w = self.read("relays"), self.read("watches")
        self.assertEqual(man, w)
        self.assertEqual({k for k in man}, {"relay_id", "machine", "ssh_alias", "owner", "runs",
                                            "expires_at", "mode", "opened_at"})
        self.assertEqual((man["relay_id"], man["machine"], man["ssh_alias"], man["owner"], man["mode"]),
                         (RID, "sender-a", "ackbird-sender-a", "coordinator", "live"))
        self.assertEqual(man["runs"], [{"run_id": "demo-run-01", "agent": "agent-a"},
                                       {"run_id": "demo-run-02", "agent": "agent-b"}])
        exp = M.parse_ts(man["expires_at"]) - M.parse_ts(man["opened_at"])
        self.assertEqual(round(exp.total_seconds()), 7200)  # default +2h

    def test_default_mode_shadow_and_expires_forms(self):
        self.open_default("--expires", "+90m")
        man = self.read("relays")
        self.assertEqual(man["mode"], "shadow")
        self.assertEqual(round((M.parse_ts(man["expires_at"]) - M.parse_ts(man["opened_at"])).total_seconds()),
                         5400)
        shutil.rmtree(self.s)
        self.open_default("--expires", "2099-01-01T00:00:00Z")
        self.assertEqual(self.read("relays")["expires_at"], "2099-01-01T00:00:00+00:00")

    def test_same_open_again_exists_and_heals_missing_watch(self):
        self.open_default()
        os.unlink(os.path.join(self.s, "watches", RID + ".json"))
        self.assertEqual((self.open_default(), self.rc), ("EXISTS", 0))
        self.assertEqual(self.read("watches"), self.read("relays"))

    def test_different_open_conflict(self):
        self.open_default()
        before = self.read("relays")
        self.assertEqual((self.open_default("--mode", "live"), self.rc), ("CONFLICT", 1))
        self.assertEqual(self.read("relays"), before)

    def test_ssh_alias_option_overrides_config(self):
        self.open_default("--ssh-alias", "other-alias")
        self.assertEqual(self.read("relays")["ssh_alias"], "other-alias")

    def test_usage_errors_exit_2_and_write_nothing(self):
        bad = [
            ["open", "bad.relay", "--machine", "sender-a", "--owner", "o", "--run", "r:a"],
            ["open", RID + "\n", "--machine", "sender-a", "--owner", "o", "--run", "r:a"],
            ["open", RID, "--machine", "Sender", "--owner", "o", "--run", "r:a"],
            ["open", RID, "--machine", "sender-a", "--run", "r:a"],
            ["open", RID, "--machine", "sender-a", "--owner", "o"],
            ["open", RID, "--machine", "sender-a", "--owner", "o", "--run", "no-colon"],
            ["open", RID, "--machine", "sender-a", "--owner", "o", "--run", "r:a", "--run", "r:b"],
            ["open", RID, "--machine", "sender-a", "--owner", "o", "--run", "r:a", "--mode", "loud"],
            ["open", RID, "--machine", "sender-a", "--owner", "o", "--run", "r:a", "--expires", "soon"],
            ["open", RID, "--machine", "sender-a", "--owner", "o", "--run", "r:a",
             "--expires", "2000-01-01T00:00:00+00:00"],
            ["open", RID, "--machine", "sender-z", "--owner", "o", "--run", "r:a"],  # not in config
            ["open", RID, "--machine", "sender-a", "--owner", "o", "--run", "r:a", "--bogus", "x"],
            ["frobnicate"],
        ]
        for args in bad:
            self.relay(*args)
            self.assertEqual(self.rc, 2, args)
            self.assertTrue(self.err.startswith("ackbird relay: "), args)
        self.assertFalse(os.path.exists(os.path.join(self.s, "relays", RID + ".json")))


class Close(Base):
    def register_pending(self):
        env = json.dumps({"relay_id": RID, "event_id": RID + ".sender-a.1.aaaa0001",
                          "run_id": "demo-run-01", "summary": "a"})
        rc, out, _ = run(["state", "register", "outbox"], stdin=env, home=self.home, env_extra=self.env)
        self.assertEqual(out.strip(), "CREATED")

    def test_close_refused_while_pending(self):
        self.open_default()
        self.register_pending()
        self.assertEqual((self.relay("close", RID), self.rc), ("PENDING 1", 1))
        self.assertNotIn("closed_at", self.read("relays"))

    def test_close_grace_then_closed(self):
        self.open_default()
        out = self.relay("close", RID)
        self.assertEqual(self.rc, 0)
        self.assertTrue(out.startswith("CLOSING "), out)
        man, w = self.read("relays"), self.read("watches")
        self.assertEqual(man["closed_at"], w["closed_at"])
        until = M.parse_ts(out.split(" ", 1)[1]) - M.parse_ts(man["closed_at"])
        self.assertEqual(until.total_seconds(), 600)
        first = man["closed_at"]
        self.assertTrue(self.relay("close", RID).startswith("CLOSING "))  # idempotent in grace
        self.assertEqual(self.read("relays")["closed_at"], first)
        self.backdate_closed(601)
        self.assertEqual((self.relay("close", RID), self.rc), ("CLOSED", 0))
        self.assertFalse(os.path.exists(os.path.join(self.s, "watches", RID + ".json")))
        self.assertTrue(os.path.exists(os.path.join(self.s, "relays", RID + ".json")))
        self.assertEqual((self.relay("close", RID), self.rc), ("CLOSED", 0))
        self.assertEqual((self.open_default(), self.rc), ("CONFLICT", 1))  # no reopen of a closed relay

    def test_close_unknown(self):
        self.assertEqual((self.relay("close", RID), self.rc), ("NO_RELAY", 1))


class ListAndVerify(Base):
    def test_list_statuses(self):
        self.open_default()
        self.relay("open", "20990101-demo-02", "--machine", "sender-a", "--owner", "coordinator",
                   "--run", "demo-run-01:agent-a")
        self.relay("close", "20990101-demo-02")
        rows = jsonl(self.relay("list"))
        self.assertEqual([(r["relay_id"], r["status"], r["watch"], r["pending"]) for r in rows],
                         [(RID, "open", True, 0), ("20990101-demo-02", "closing", True, 0)])

    def test_status_function(self):
        now = M.now_utc()
        self.assertEqual(M.status({"expires_at": M.iso(now - datetime.timedelta(seconds=1))}, now), "expired")
        self.assertEqual(M.status({"expires_at": M.iso(now + datetime.timedelta(hours=1)),
                                   "closed_at": M.iso(now - datetime.timedelta(seconds=700))}, now), "closed")

    def test_verify_envelope_uses_manifest_only(self):
        man = {"relay_id": RID, "machine": "sender-a", "owner": "coordinator",
               "runs": [{"run_id": "demo-run-01", "agent": "agent-a"}]}
        env = {"relay_id": RID, "machine": "sender-a", "run_id": "demo-run-01", "agent": "agent-a",
               "owner_chat_id": "a-claimed-owner-that-is-ignored"}
        self.assertTrue(all(c["ok"] for c in M.verify_envelope(man, env)))
        bad = dict(env, agent="agent-b", machine="sender-b")
        failed = sorted(c["name"] for c in M.verify_envelope(man, bad) if not c["ok"])
        self.assertEqual(failed, ["agent", "machine"])
        self.assertEqual(sorted(c["name"] for c in M.verify_envelope(man, dict(env, run_id="x")) if not c["ok"]),
                         ["agent", "run_id"])

    def test_opened_watch_is_polled_by_the_watcher_selection(self):
        # the watcher reads exactly what open wrote (field names agree)
        self.open_default("--mode", "live")
        from ackbird import watch as Wt
        from ackbird import config as C
        cfg = C.load(self.cfg)
        w = Wt.Watcher(self.s, cfg, "sender-a", "coordinator", dry=True)
        import time
        w.now = time.time()
        self.assertEqual(sorted(w.active_watches()), [RID])


if __name__ == "__main__":
    unittest.main()

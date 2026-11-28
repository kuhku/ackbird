"""State-machine cases from the live fix-round suite (F1a, F2, F3, F4), ported
to `ackbird state`. Extra to the 15 + 26 required by build brief 1.

Not ported (out of scope this run, they exercise the watcher, the mail
classifier or live data): F1b, F4 watcher/classifier cases, F5, and the
three F3 cases that replayed a real proto event pair.
"""
import json
import os
import shutil
import tempfile
import unittest

from helpers import canonical_hash, run

RID = "20990101-fix-01"
RUN = "demo-run-01"
E = RID + ".sender-a.1.aaaa0001"
E2 = RID + ".sender-a.9.aaaa0009"
E3 = RID + ".sender-a.2.aaaa0002"


def envj(eid, run_id, summary, agent="agent-a"):
    return json.dumps({"schema": "relay-event/v2", "relay_id": RID, "event_id": eid,
                       "run_id": run_id, "agent": agent, "machine": "sender-a",
                       "owner_chat_id": "coordinator", "kind": "completed", "summary": summary},
                      separators=(",", ":"))


class FixRound(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="ackbird-fix-")
        cls.s = os.path.join(cls.tmp, "state")
        for d in ("pending", "inbox", "quarantine"):
            os.makedirs(os.path.join(cls.s, d))
        open(os.path.join(cls.s, "processed.jsonl"), "w").close()
        cls.home = os.path.join(cls.tmp, "home")
        os.makedirs(cls.home)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def st(self, *args, stdin=""):
        rc, out, _ = run(["state"] + list(args), stdin=stdin, home=self.home,
                         env_extra={"ACKBIRD_STATE_DIR": self.s})
        self.rc = rc
        return out.strip()

    def p(self, *parts):
        return os.path.join(self.s, *parts)

    def field(self, path, dotted):
        try:
            with open(path) as f:
                v = json.load(f)
        except OSError:
            return "none"
        for k in dotted.split("."):
            v = v.get(k) if isinstance(v, dict) else None
        return v

    def psha(self):
        with open(self.p("processed.jsonl"), "rb") as f:
            return f.read()

    # F1a: register heals a missing inbox ----------------------------------------
    def test_F1a_1_register(self):
        self.assertEqual(self.st("register", "outbox", stdin=envj(E, RUN, "a")), "CREATED")

    def test_F1a_2_reregister_with_inbox_missing(self):
        os.unlink(self.p("inbox", E + ".json"))
        self.assertEqual(self.st("register", "outbox", stdin=envj(E, RUN, "a")), "EXISTS_PENDING")

    def test_F1a_3_inbox_recreated(self):
        self.assertEqual(self.field(self.p("inbox", E + ".json"), "summary"), "a")

    def test_F1a_4_heal_recorded(self):
        self.assertEqual(self.field(self.p("pending", E + ".json"), "inbox_healed.source"), "outbox")

    def test_F1a_5_state_and_wakes_untouched(self):
        pp = self.p("pending", E + ".json")
        self.assertEqual((self.field(pp, "state"), self.field(pp, "wakes")), ("discovered", []))

    # F2: ack contract ---------------------------------------------------------------
    def test_F2_01_ack_unclaimed(self):
        before = self.psha()
        self.assertEqual((self.st("ack", E, RUN, "outbox"), self.rc), ("NOT_CLAIMED", 1))
        self.assertEqual(self.psha(), before)
        self.assertTrue(os.path.exists(self.p("pending", E + ".json")))

    def test_F2_02_invalid_via(self):
        self.st("claim", E)
        before = self.psha()
        self.assertEqual((self.st("ack", E, RUN, "bogus"), self.rc), ("", 1))
        self.assertEqual(self.psha(), before)
        self.assertTrue(os.path.exists(self.p("pending", E + ".json")))

    def test_F2_03_old_via_names_rejected(self):
        # The live vocabulary (mail / watchdog-probe) is gone: outbox|secondary|probe.
        self.assertEqual((self.st("ack", E, RUN, "mail"), self.rc), ("", 1))
        self.assertEqual((self.st("ack", E, RUN, "watchdog-probe"), self.rc), ("", 1))
        self.assertEqual(self.st("register", "mail", stdin=envj(E, RUN, "a")), "")
        self.assertEqual(self.rc, 2)

    def test_F2_04_inbox_but_no_pending(self):
        with open(self.p("inbox", E2 + ".json"), "w") as f:
            f.write(envj(E2, RUN, "z"))
        self.assertEqual((self.st("ack", E2, RUN, "outbox"), self.rc), ("NOT_CLAIMED", 1))

    def test_F2_05_nothing_at_all(self):
        self.assertEqual((self.st("ack", RID + ".sender-a.8.aaaa0008", RUN, "outbox"), self.rc),
                         ("NO_RECORD", 1))

    def test_F2_06_claimed_via_secondary(self):
        self.assertEqual(self.st("ack", E, RUN, "secondary"), "PROCESSED")

    def test_F2_07_processed_record_via(self):
        with open(self.p("processed.jsonl")) as f:
            self.assertEqual(json.loads(f.readlines()[-1])["via"], "secondary")

    def test_F2_08_invalid_via_even_when_processed(self):
        self.assertEqual((self.st("ack", E, RUN, "bogus"), self.rc), ("", 1))

    # F3: cross-route identity -------------------------------------------------------
    def test_F3_01_outbox_register(self):
        self.assertEqual(self.st("register", "outbox", stdin=envj(E3, RUN, "x y")), "CREATED")

    def test_F3_02_secondary_copy_wrapped_text(self):
        self.assertEqual(self.st("register", "secondary", stdin=envj(E3, RUN, "x\ny")), "EXISTS_PENDING")

    def test_F3_03_alt_hash_recorded(self):
        v = self.field(self.p("pending", E3 + ".json"), "alt_hashes.secondary")
        self.assertEqual(v, canonical_hash(json.loads(envj(E3, RUN, "x\ny"))))

    def test_F3_04_canonical_hash_unchanged(self):
        self.assertEqual(self.field(self.p("pending", E3 + ".json"), "payload_sha256"),
                         canonical_hash(json.loads(envj(E3, RUN, "x y"))))

    def test_F3_05_same_secondary_copy_again(self):
        self.assertEqual(self.st("register", "secondary", stdin=envj(E3, RUN, "x\ny")), "EXISTS_PENDING")

    def test_F3_06_same_source_secondary_different(self):
        self.assertEqual(self.st("register", "secondary", stdin=envj(E3, RUN, "other")), "CONFLICT")

    def test_F3_07_same_source_outbox_different(self):
        self.assertEqual(self.st("register", "outbox", stdin=envj(E3, RUN, "other2")), "CONFLICT")

    def test_F3_08_other_route_run_mismatch(self):
        self.assertEqual(self.st("register", "probe", stdin=envj(E3, "demo-run-02", "x y")), "CONFLICT")

    def test_F3_09_other_route_agent_mismatch(self):
        self.assertEqual(self.st("register", "probe", stdin=envj(E3, RUN, "x y", "agent-b")), "CONFLICT")

    def test_F3_10_conflicts_quarantined(self):
        q = [n for n in os.listdir(self.p("quarantine")) if n.startswith(E3 + ".conflict.")]
        self.assertEqual(len(q), 4)

    def test_F3_11_inbox_keeps_canonical_copy(self):
        self.assertEqual(self.field(self.p("inbox", E3 + ".json"), "summary"), "x y")

    # F4: incomplete trailing line in processed.jsonl --------------------------------
    def test_F4_1_reader_skips_partial_tail(self):
        with open(self.p("processed.jsonl"), "a") as f:
            f.write('{"event_id": "%s.sender-a.5.aaaa0005", "payload_sha' % RID)
        self.assertEqual(self.st("claim", E), "ALREADY_PROCESSED")

    def test_F4_2_register_still_sees_processed(self):
        self.assertEqual(self.st("register", "outbox", stdin=envj(E, RUN, "a")), "EXISTS_PROCESSED")

    def test_F4_3_ack_after_partial_line(self):
        self.st("claim", E3)
        self.assertEqual(self.st("ack", E3, RUN, "outbox"), "PROCESSED")

    def test_F4_4_new_record_on_own_line(self):
        ok = bad = 0
        with open(self.p("processed.jsonl")) as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    ok += json.loads(line)["event_id"] == E3
                except ValueError:
                    bad += 1
        self.assertEqual((ok, bad), (1, 1))


if __name__ == "__main__":
    unittest.main()

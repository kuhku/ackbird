"""Port of the live process_event suite (26 cases) to `ackbird state`.

Cases 01-22 are the live cases in the live order (they build on each other,
so the methods are numbered and run in sequence against one scratch state
dir). The live suite's last 4 cases exercised the mail-message-id positional mode,
which is not ported; cases 23-26 replace them (see build-report-1.md).
"""
import json
import os
import shutil
import tempfile
import unittest

from helpers import canonical_hash, run, tree_digest

RID = "20990101-demo-01"
EID = RID + ".sender-a.1.cccc0001"
EID2 = RID + ".sender-a.2.cccc0002"
EID3 = RID + ".sender-a.3.cccc0003"
RUN = "demo-run-01"


def envelope(eid=EID, summary="a"):
    return {"schema": "relay-event/v2", "relay_id": RID, "event_id": eid, "run_id": RUN,
            "machine": "sender-a", "owner_chat_id": "coordinator", "kind": "completed",
            "summary": summary}


ENV1 = json.dumps(envelope(), separators=(",", ":"))
ENV2 = json.dumps(envelope(summary="b"), separators=(",", ":"))


class StateSuite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="ackbird-state-")
        cls.s = os.path.join(cls.tmp, "state")
        for d in ("watches", "pending", "inbox", "quarantine", "incidents", "watch-health", "logs"):
            os.makedirs(os.path.join(cls.s, d))
        open(os.path.join(cls.s, "processed.jsonl"), "w").close()
        cls.home = os.path.join(cls.tmp, "home")
        os.makedirs(cls.home)
        # Decoy: a second state dir that must never be touched (replaces the live
        # suite's check that the real processed.jsonl was left alone).
        cls.decoy = os.path.join(cls.tmp, "decoy-state")
        os.makedirs(cls.decoy)
        with open(os.path.join(cls.decoy, "processed.jsonl"), "w") as f:
            f.write('{"event_id": "20990101-other-01.sender-b.1.dddd0001", "payload_sha256": "x"}\n')
        cls.decoy_digest = tree_digest(cls.decoy)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def st(self, *args, stdin=""):
        rc, out, err = run(["state"] + list(args), stdin=stdin, home=self.home,
                           env_extra={"ACKBIRD_STATE_DIR": self.s})
        self.rc, self.err = rc, err
        return out.strip()

    def pending(self, eid=EID):
        with open(os.path.join(self.s, "pending", eid + ".json")) as f:
            return json.load(f)

    def find(self, sub, pattern_prefix):
        return sorted(n for n in os.listdir(os.path.join(self.s, sub)) if n.startswith(pattern_prefix))

    # live cases ------------------------------------------------------------------
    def test_01_register(self):
        self.assertEqual(self.st("register", "outbox", stdin=ENV1), "CREATED")

    def test_02_pending_fields(self):
        r = self.pending()
        self.assertEqual((r["state"], r["source"], r["run_id"], len(r["wakes"])),
                         ("discovered", "outbox", RUN, 0))

    def test_03_inbox_written(self):
        self.assertEqual(self.find("inbox", EID + ".json"), [EID + ".json"])

    def test_04_register_again_other_route(self):
        self.assertEqual(self.st("register", "secondary", stdin=ENV1), "EXISTS_PENDING")

    def test_05_same_source_different_payload_conflict(self):
        self.assertEqual(self.st("register", "outbox", stdin=ENV2), "CONFLICT")

    def test_06_conflict_quarantined_once(self):
        self.st("register", "outbox", stdin=ENV2)
        self.assertEqual(len(self.find("quarantine", EID + ".conflict.")), 1)

    def test_07_pending_kept_original_payload(self):
        self.assertEqual(self.pending()["payload_sha256"], canonical_hash(json.loads(ENV1)))

    def test_08_note_wake_shadow(self):
        self.assertEqual(self.st("note-wake", EID, "initial", "shadow"), "OK")

    def test_09_state_after_shadow_wake(self):
        r = self.pending()
        self.assertEqual((r["state"], len(r["wakes"])), ("shadow", 1))

    def test_10_claim(self):
        self.assertEqual(self.st("claim", EID), "CLAIMED")
        type(self).claimed_at = self.pending()["claimed_at"]

    def test_11_claim_again(self):
        self.assertEqual(self.st("claim", EID), "CLAIMED")

    def test_12_claim_idempotent(self):
        self.assertEqual(self.pending()["claimed_at"], self.claimed_at)

    def test_13_ack_wrong_run(self):
        self.assertEqual(self.st("ack", EID, "other-run", "outbox"), "RUN_MISMATCH")
        self.assertEqual(self.rc, 1)

    def test_14_ack(self):
        self.assertEqual(self.st("ack", EID, RUN, "outbox"), "PROCESSED")

    def test_15_pending_gone_after_ack(self):
        self.assertEqual(self.find("pending", EID + ".json"), [])

    def test_16_ack_again(self):
        self.assertEqual(self.st("ack", EID, RUN, "outbox"), "DUPLICATE")

    def test_17_register_after_ack(self):
        self.assertEqual(self.st("register", "outbox", stdin=ENV1), "EXISTS_PROCESSED")

    def test_18_claim_after_ack(self):
        self.assertEqual(self.st("claim", EID), "ALREADY_PROCESSED")

    def test_19_claim_unknown(self):
        self.assertEqual(self.st("claim", RID + ".sender-a.9.cccc0009"), "NO_PENDING")

    def test_20_processed_line_count(self):
        with open(os.path.join(self.s, "processed.jsonl")) as f:
            self.assertEqual(len(f.readlines()), 1)

    def test_21_invalid_event_id_rejected(self):
        self.st("claim", "../etc/passwd")
        self.assertEqual(self.rc, 2)

    def test_22_gc_removes_processed_pending(self):
        self.st("register", "outbox", stdin=json.dumps(envelope(EID2)))
        with open(os.path.join(self.s, "processed.jsonl"), "a") as f:
            f.write(json.dumps({"event_id": EID2, "payload_sha256": "x", "run_id": RUN,
                                "via": "secondary", "processed_at": "t"}) + "\n")
        self.assertEqual(self.st("gc"), json.dumps({"removed": [EID2]}))

    # replacements for the 4 positional mail-mode cases ----------------------
    def test_23_positional_mail_mode_not_ported(self):
        out = self.st("123456", RUN, "agent-a", "sender-a", "0" * 64, "4")
        self.assertEqual((out, self.rc), ("", 2))

    def test_24_ack_via_secondary(self):
        self.assertEqual(self.st("register", "outbox", stdin=json.dumps(envelope(EID3))), "CREATED")
        self.assertEqual(self.st("claim", EID3), "CLAIMED")
        self.assertEqual(self.st("ack", EID3, RUN, "secondary"), "PROCESSED")
        with open(os.path.join(self.s, "processed.jsonl")) as f:
            last = json.loads(f.readlines()[-1])
        self.assertEqual((last["event_id"], last["via"]), (EID3, "secondary"))

    def test_25_payload_hash_golden_vector(self):
        # Pinned value: the canonical hash must never change (docs/protocol.md).
        from ackbird.envelope import payload_hash
        vec = {"b": [1, "éあ"], "a": {"y": None, "x": True}, "c": "line\nbreak"}
        self.assertEqual(payload_hash(vec),
                         "8beb24c346a5e5dd538395714aa1b374960184517695eed42e753000def3773e")

    def test_26_no_writes_outside_state_dir(self):
        self.assertEqual(tree_digest(self.decoy), self.decoy_digest)
        self.assertEqual(os.listdir(self.home), [])


class RegisterHardening(unittest.TestCase):
    """F-A (fix round 1): register parses with envelope.strict_loads and the
    envelope size cap; malformed input exits 2 and writes no state at all."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ackbird-reg-")
        self.s = os.path.join(self.tmp, "state")  # deliberately not created
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def register(self, body):
        return run(["state", "register", "outbox"], stdin=body, home=self.home,
                   env_extra={"ACKBIRD_STATE_DIR": self.s})

    def assertRejected(self, body, needle):
        rc, out, err = self.register(body)
        self.assertEqual((rc, out), (2, ""))
        self.assertTrue(err.startswith("ackbird state: "), err)
        self.assertIn(needle, err)
        self.assertFalse(os.path.exists(self.s), "state written for rejected input")
        self.assertEqual(os.listdir(self.home), [])

    def test_nan_rejected(self):
        self.assertRejected(ENV1[:-1] + ',"x":NaN}', "nonstandard JSON constant")

    def test_infinity_rejected(self):
        self.assertRejected(ENV1[:-1] + ',"x":-Infinity}', "nonstandard JSON constant")

    def test_duplicate_keys_rejected(self):
        self.assertRejected(ENV1[:-1] + ',"summary":"b"}', "duplicate key")

    def test_nested_duplicate_keys_rejected(self):
        self.assertRejected(ENV1[:-1] + ',"x":{"k":1,"k":2}}', "duplicate key")

    def test_oversized_rejected(self):
        from ackbird.envelope import MAX_ENVELOPE_BYTES
        big = ENV1[:-1] + ',"pad":"%s"}' % ("x" * MAX_ENVELOPE_BYTES)
        self.assertRejected(big, "too large")

    def test_invalid_json_rejected(self):
        self.assertRejected("{not json", "not JSON")

    def test_valid_register_still_created(self):
        rc, out, err = self.register(ENV1)
        self.assertEqual((rc, out.strip()), (0, "CREATED"), err)
        with open(os.path.join(self.s, "pending", EID + ".json")) as f:
            self.assertEqual(json.load(f)["payload_sha256"], canonical_hash(json.loads(ENV1)))

    def test_at_cap_accepted(self):
        from ackbird.envelope import MAX_ENVELOPE_BYTES
        head = ENV1[:-1] + ',"pad":"'
        body = head + "x" * (MAX_ENVELOPE_BYTES - len(head) - 2) + '"}'
        self.assertEqual(len(body.encode("utf-8")), MAX_ENVELOPE_BYTES)
        rc, out, err = self.register(body)
        self.assertEqual((rc, out.strip()), (0, "CREATED"), err)


if __name__ == "__main__":
    unittest.main()

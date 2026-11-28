"""Port of the live relay-wait2 suite (T1-T10, 15 cases) to `ackbird wait`.

Each case gets its own scratch root (passed with --root); synthetic relays
20990101-demo-01 / 20990101-demo-02, machine label sender-a.
"""
import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
import unittest

from helpers import jsonl, run, tree_digest

R1 = "20990101-demo-01"
R2 = "20990101-demo-02"
E1 = R1 + ".sender-a.1.aaaa0001"
E2 = R1 + ".sender-a.2.aaaa0002"
E3 = R1 + ".sender-a.3.aaaa0003"
F1 = R2 + ".sender-a.1.bbbb0001"


def env_json(rid, eid):
    return '{"schema":"relay-event/v2","relay_id":"%s","event_id":"%s","kind":"completed"}' % (rid, eid)


class WaitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ackbird-wait-")
        self.root = os.path.join(self.tmp, "relay")
        self.o1 = os.path.join(self.root, R1, "outbox")
        self.o2 = os.path.join(self.root, R2, "outbox")
        os.makedirs(self.o1)
        os.makedirs(self.o2)
        # HOME points at an empty dir: a default-root (~/relay) lookup would find nothing.
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    # helpers ------------------------------------------------------------------
    def put(self, outbox, rid, eid, text=None):
        with open(os.path.join(outbox, eid + ".json"), "w") as f:
            f.write(env_json(rid, eid) if text is None else text)

    def call(self, req):
        if not isinstance(req, str):
            req = json.dumps(req)
        rc, out, err = run(["wait", "--root", self.root], stdin=req, home=self.home)
        self.rc, self.lines, self.err = rc, jsonl(out) if rc == 0 else [], err
        self.raw = out
        return self.lines

    def count(self, typ):
        return sum(1 for l in self.lines if l["type"] == typ)

    def endreason(self):
        ends = [l for l in self.lines if l["type"] == "end"]
        return "%d %s" % (len(ends), ends[-1]["reason"] if ends else "-")

    @staticmethod
    def watch(rid, exclude=()):
        return {"relay_id": rid, "exclude": list(exclude)}

    # cases --------------------------------------------------------------------
    def test_T01_no_events_timeout(self):
        """T1 no events -> end/timeout"""
        self.call({"timeout_s": 2, "watches": [self.watch(R1)]})
        self.assertEqual(self.endreason(), "1 timeout")
        self.assertEqual(self.count("event"), 0)
        self.assertEqual(self.count("dir"), 1)

    def test_T02a_one_event_returned_once(self):
        """T2a one event -> returned once"""
        self.put(self.o1, R1, E1)
        self.call({"timeout_s": 5, "watches": [self.watch(R1)]})
        self.assertEqual(self.endreason(), "1 events")
        self.assertEqual(self.count("event"), 1)

    def test_T02b_excluded_event_not_returned(self):
        """T2b same event excluded on second call -> timeout"""
        self.put(self.o1, R1, E1)
        self.call({"timeout_s": 2, "watches": [self.watch(R1, [E1])]})
        self.assertEqual(self.endreason(), "1 timeout")
        self.assertEqual(self.count("event"), 0)

    def test_T03_two_events_one_window(self):
        """T3 two events in one window -> both returned"""
        self.put(self.o1, R1, E1)
        self.put(self.o1, R1, E2)
        self.put(self.o1, R1, E3)
        self.call({"timeout_s": 5, "watches": [self.watch(R1, [E1])]})
        self.assertEqual(self.endreason(), "1 events")
        self.assertEqual(self.count("event"), 2)

    def test_T03b_staggered_within_coalesce(self):
        """T3b staggered second event inside coalesce window -> both returned"""
        def writer():
            self.put(self.o1, R1, E2)
            time.sleep(0.6)
            self.put(self.o1, R1, E3)
        t = threading.Thread(target=writer)
        t.start()
        self.call({"timeout_s": 5, "coalesce_ms": 2000, "watches": [self.watch(R1, [E1])]})
        t.join()
        self.assertEqual(self.endreason(), "1 events")
        self.assertEqual(self.count("event"), 2)

    def test_T04_partial_file_waits_until_stable(self):
        """T4 partial file -> not returned until complete and stable"""
        full = env_json(R1, E1)
        half, rest = full[:30], full[30:]
        path = os.path.join(self.o1, E1 + ".json")

        def writer():
            with open(path, "w") as f:
                f.write(half)
            time.sleep(3)
            with open(path, "a") as f:
                f.write(rest)
        t = threading.Thread(target=writer)
        start = time.monotonic()
        t.start()
        self.call({"timeout_s": 10, "watches": [self.watch(R1)]})
        elapsed_ms = int((time.monotonic() - start) * 1000)
        t.join()
        events = [l for l in self.lines if l["type"] == "event"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["envelope"]["kind"], "completed")
        self.assertGreaterEqual(elapsed_ms, 3000)
        self.assertEqual(self.count("bad"), 0)

    def test_T04b_growing_file_not_returned(self):
        """T4b continuously growing file -> not returned while growing"""
        path = os.path.join(self.o1, E2 + ".json")

        def writer():
            for _ in range(12):
                with open(path, "a") as f:
                    f.write(" ")
                time.sleep(0.25)
        t = threading.Thread(target=writer)
        t.start()
        self.call({"timeout_s": 3, "watches": [self.watch(R1)]})
        t.join()
        self.assertEqual(self.count("event"), 0)
        self.assertEqual(self.count("bad"), 0)
        self.assertEqual(self.endreason(), "1 timeout")

    def test_T05a_bad_json_young_no_bad_line(self):
        """T5a bad JSON younger than 10 s -> no bad line yet"""
        self.put(self.o1, R1, E3, "{not json")
        self.call({"timeout_s": 3, "watches": [self.watch(R1)]})
        self.assertEqual(self.count("bad"), 0)
        self.assertEqual(self.endreason(), "1 timeout")

    def test_T05b_bad_json_reported_after_10s(self):
        """T5b bad JSON -> bad line after 10 s (call keeps holding, ends timeout)"""
        self.put(self.o1, R1, E3, "{not json")
        self.call({"timeout_s": 12, "watches": [self.watch(R1)]})
        self.assertEqual(self.count("bad"), 1)
        bad = [l for l in self.lines if l["type"] == "bad"][0]
        self.assertEqual(bad["reason"], "unparseable")
        self.assertEqual(bad["sha256"], hashlib.sha256(b"{not json").hexdigest())
        self.assertEqual(self.endreason(), "1 timeout")

    def test_T05c_relay_id_mismatch_bad_immediately(self):
        """T5c relay_id mismatch -> bad immediately"""
        self.put(self.o1, R1, E1, env_json(R2, E1))
        self.call({"timeout_s": 2, "watches": [self.watch(R1)]})
        self.assertEqual(self.count("bad"), 1)
        self.assertEqual(self.count("event"), 0)

    def test_T06_two_watches(self):
        """T6 two watches in one call -> events from both"""
        self.put(self.o1, R1, E1)
        self.put(self.o2, R2, F1)
        self.call({"timeout_s": 5, "watches": [self.watch(R1), self.watch(R2)]})
        rids = sorted(l["relay_id"] for l in self.lines if l["type"] == "event")
        self.assertEqual(rids, [R1, R2])
        self.assertEqual(self.endreason(), "1 events")

    def test_T07_max_events_limit(self):
        """T7 max_events limit -> end/limit"""
        self.put(self.o1, R1, E1)
        self.put(self.o2, R2, F1)
        self.call({"timeout_s": 5, "max_events": 1, "watches": [self.watch(R1), self.watch(R2)]})
        self.assertEqual(self.endreason(), "1 limit")
        self.assertEqual(self.count("event"), 1)

    def test_T08_invalid_ids_rejected(self):
        """T8 invalid ids / path tricks rejected (exit 2, no end line)"""
        self.call({"watches": [{"relay_id": "../../etc", "exclude": []}]})
        rc_a, end_a = self.rc, ('"end"' in self.raw)
        self.call({"watches": [self.watch(R1, ["../x"])]})
        rc_b, end_b = self.rc, ('"end"' in self.raw)
        self.call("not json")
        rc_c, end_c = self.rc, ('"end"' in self.raw)
        self.assertEqual((rc_a, rc_b, rc_c), (2, 2, 2))
        self.assertEqual((end_a, end_b, end_c), (False, False, False))

    def test_T09_missing_outbox(self):
        """T9 missing outbox dir -> dir exists=false, end/timeout"""
        self.call({"timeout_s": 1, "watches": [self.watch("20990101-demo-absent-01")]})
        dirs = [l for l in self.lines if l["type"] == "dir"]
        self.assertEqual([d["exists"] for d in dirs], [False])
        self.assertEqual(self.endreason(), "1 timeout")

    def test_T10_read_only(self):
        """T10 read-only: outbox files untouched"""
        self.put(self.o1, R1, E1)
        self.put(self.o1, R1, E2, "{not json")
        before = tree_digest(self.root)
        self.call({"timeout_s": 2, "watches": [self.watch(R1)]})
        self.assertEqual(tree_digest(self.root), before)
        self.assertTrue(os.path.isfile(os.path.join(self.o1, E1 + ".json")))
        self.assertEqual(os.listdir(self.home), [])

    # fix round 1 (F-C) --------------------------------------------------------
    def test_T11_symlink_not_followed(self):
        """T11 envelope path is a symlink to a valid envelope elsewhere -> not returned"""
        elsewhere = os.path.join(self.tmp, "elsewhere")
        os.makedirs(elsewhere)
        target = os.path.join(elsewhere, E1 + ".json")
        with open(target, "w") as f:
            f.write(env_json(R1, E1))  # would be a valid event if followed
        os.symlink(target, os.path.join(self.o1, E1 + ".json"))
        self.call({"timeout_s": 2, "watches": [self.watch(R1)]})
        self.assertEqual(self.count("event"), 0)
        self.assertEqual(self.count("bad"), 0)
        self.assertEqual(self.endreason(), "1 timeout")

    def test_T12_fifo_skipped_without_blocking(self):
        """T12 envelope path is a FIFO -> skipped, the call does not hang"""
        os.mkfifo(os.path.join(self.o1, E1 + ".json"))
        self.put(self.o1, R1, E2)
        start = time.monotonic()
        self.call({"timeout_s": 3, "watches": [self.watch(R1)]})
        self.assertLess(time.monotonic() - start, 10)
        self.assertEqual([l["event_id"] for l in self.lines if l["type"] == "event"], [E2])
        self.assertEqual(self.count("bad"), 0)

    # build 2 (F-D) ------------------------------------------------------------
    def test_T13_oversized_file_reported_too_large(self):
        """T13 file over the 256 KiB cap -> one too_large bad line (was: skipped forever)"""
        size = 300 * 1024
        self.put(self.o1, R1, E1, "x" * size)
        self.call({"timeout_s": 3, "watches": [self.watch(R1)]})
        bad = [l for l in self.lines if l["type"] == "bad"]
        self.assertEqual([(b["event_id"], b["reason"], b["size"]) for b in bad],
                         [(E1, "too_large", size)])
        self.assertEqual(bad[0]["sha256"], hashlib.sha256(b"x" * (256 * 1024 + 1)).hexdigest())
        self.assertEqual(self.count("event"), 0)
        self.assertEqual(self.endreason(), "1 timeout")

    def test_T14_file_at_cap_is_an_event(self):
        """T14 file of exactly 256 KiB is still read and returned as an event"""
        head = env_json(R1, E1)[:-1] + ',"pad":"'
        body = head + "y" * (256 * 1024 - len(head) - 2) + '"}'
        self.assertEqual(len(body), 256 * 1024)
        self.put(self.o1, R1, E1, body)
        self.call({"timeout_s": 3, "watches": [self.watch(R1)]})
        self.assertEqual(self.count("event"), 1)
        self.assertEqual(self.count("bad"), 0)


if __name__ == "__main__":
    unittest.main()

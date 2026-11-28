"""Wake adapter conformance (spec/wake-adapter.md): exit 0 / 75 / other /
timeout, duplicate batches harmless, built-ins jsonl / exec / webhook."""
import hashlib
import hmac
import http.server
import json
import os
import shutil
import socket
import stat
import tempfile
import threading
import time
import unittest

import helpers
from helpers import jsonl, run, tree_digest
from ackbird.adapters import wake as W

FAKE_ADAPTER = os.path.join(helpers.HERE, "fakes", "fake-adapter")
SCHEMA = os.path.join(helpers.ROOT, "spec", "wake-batch.schema.json")
E1 = "20990101-demo-01.sender-a.1.aaaa0001"


def sample_batch(**kw):
    wakes = kw.pop("wakes", [{"type": "event", "event_id": E1, "relay_id": "20990101-demo-01",
                              "run_id": "demo-run-01", "kind": "initial", "wake_no": 1,
                              "event_kind": "completed", "summary": "done",
                              "inbox_path": "/home/coordinator/.local/state/ackbird/inbox/%s.json" % E1}])
    inc = kw.pop("incidents", [{"type": "incident", "id": "bad-x-1", "summary": "s",
                                "created_at": "2099-01-01T00:00:00+00:00"}])
    return W.build_batch("2099-01-01T00:00:00+00:00", "sender-a", "coordinator", wakes, inc, **kw)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ackbird-adapter-")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.state)
        with open(os.path.join(self.state, "marker"), "w") as f:
            f.write("x")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def p(self, name):
        return os.path.join(self.tmp, name)


class Batch(Base):
    def test_fields_and_sorting(self):
        b = W.build_batch("2099-01-01T00:00:00+00:00", "sender-a", "coordinator",
                          [{"event_id": "b", "kind": "initial", "wake_no": 1},
                           {"event_id": "a", "kind": "rewake", "wake_no": 2}],
                          [{"id": "z"}, {"id": "y"}])
        self.assertEqual([w["event_id"] for w in b["wakes"]], ["a", "b"])
        self.assertEqual([i["id"] for i in b["incidents"]], ["y", "z"])
        self.assertEqual((b["schema"], b["mode"], b["machine"], b["owner"]),
                         ("wake-batch/1", "live", "sender-a", "coordinator"))
        self.assertNotIn("boundary", b)
        self.assertEqual(W.build_batch("2099-01-01T00:00:00+00:00", "m", "o", [], [],
                                       boundary="none-TRIAL")["boundary"], "none-TRIAL")

    def test_batch_id_deterministic(self):
        self.assertEqual(sample_batch()["batch_id"], sample_batch()["batch_id"])
        other = sample_batch(incidents=[])
        self.assertNotEqual(sample_batch()["batch_id"], other["batch_id"])
        self.assertRegex(other["batch_id"], r"^[0-9a-f]{64}$")

    def test_summary_cleaned(self):
        self.assertEqual(W.clean_summary("a\nb\tc\x7f"), "a b c ")
        self.assertEqual(len(W.clean_summary("x" * 500)), 200)
        self.assertEqual(W.clean_summary(None), "")

    def test_schema_file_agrees(self):
        with open(SCHEMA) as f:
            s = json.load(f)
        b = sample_batch(boundary="none-TRIAL")
        self.assertEqual(sorted(s["required"]), sorted(k for k in b if k != "boundary"))
        self.assertEqual(sorted(s["properties"]), sorted(b))
        self.assertEqual(sorted(s["$defs"]["wake"]["required"]), sorted(b["wakes"][0]))
        self.assertEqual(sorted(s["$defs"]["incident"]["required"]), sorted(b["incidents"][0]))
        self.assertEqual(s["properties"]["schema"]["const"], W.BATCH_SCHEMA)


class Exec(Base):
    def cfg(self, **kw):
        c = {"adapter": "exec", "command": FAKE_ADAPTER, "timeout_s": 5}
        c.update(kw)
        return c

    def runx(self, rc=0, cfg=None, **env):
        with open(self.p("rc"), "w") as f:
            f.write("%d\n" % rc)
        old = dict(os.environ)
        os.environ.update(FAKE_ADAPTER_OUT=self.p("in.jsonl"), FAKE_ADAPTER_RC_FILE=self.p("rc"), **env)
        try:
            return W.run(cfg or self.cfg(), sample_batch(), self.state, "/nonexistent/config.toml")
        finally:
            os.environ.clear()
            os.environ.update(old)

    def test_exit_0_handed_off(self):
        r = self.runx(0)
        self.assertEqual((r.status, r.rc), (W.HANDED_OFF, 0))
        self.assertEqual(jsonl(open(self.p("in.jsonl")).read()), [sample_batch()])

    def test_exit_75_retry(self):
        r = self.runx(75)
        self.assertEqual((r.status, r.rc), (W.RETRY, 75))

    def test_other_exit_failed(self):
        for rc in (1, 2, 64, 76):
            r = self.runx(rc)
            self.assertEqual((r.status, r.rc), (W.FAILED, rc))

    def test_timeout_killed_counts_as_75(self):
        t0 = time.monotonic()
        r = self.runx(0, cfg=self.cfg(timeout_s=1), FAKE_ADAPTER_SLEEP="10")
        self.assertLess(time.monotonic() - t0, 8)
        self.assertEqual((r.status, r.rc), (W.RETRY, 75))

    def test_output_capped_1kib(self):
        r = self.runx(0, FAKE_ADAPTER_PRINT="4000")
        self.assertEqual(len(r.output), 1024)

    def test_batch_only_on_stdin_not_argv_or_env(self):
        script = self.p("probe.sh")
        with open(script, "w") as f:
            f.write('#!/bin/sh\ncat > "%s"\nprintf "%%s\\n" "$#" > "%s"\nenv > "%s"\n'
                    % (self.p("stdin"), self.p("argc"), self.p("env")))
        os.chmod(script, 0o700)
        r = W.run(self.cfg(command=script), sample_batch(), self.state, "/x/config.toml")
        self.assertEqual(r.status, W.HANDED_OFF)
        self.assertEqual(json.loads(open(self.p("stdin")).read()), sample_batch())
        self.assertEqual(open(self.p("argc")).read().strip(), "0")
        env = open(self.p("env")).read()
        self.assertIn("ACKBIRD_STATE_DIR=%s" % self.state, env)
        self.assertIn("ACKBIRD_CONFIG=/x/config.toml", env)
        self.assertNotIn(sample_batch()["batch_id"], env)

    def test_missing_command_failed(self):
        r = W.run(self.cfg(command=self.p("nope")), sample_batch(), self.state)
        self.assertEqual((r.status, r.rc), (W.FAILED, 127))

    def test_no_adapter_configured_failed(self):
        self.assertEqual(W.run(None, sample_batch(), self.state).status, W.FAILED)


class Jsonl(Base):
    def test_appends_one_line_per_batch_and_is_0600(self):
        c = {"adapter": "jsonl", "path": self.p("b.jsonl"), "timeout_s": 10}
        before = tree_digest(self.state)
        for _ in range(2):
            self.assertEqual(W.run(c, sample_batch(), self.state).status, W.HANDED_OFF)
        lines = open(self.p("b.jsonl")).read().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[0]), sample_batch())
        self.assertEqual(stat.S_IMODE(os.stat(self.p("b.jsonl")).st_mode), 0o600)
        self.assertEqual(tree_digest(self.state), before)  # adapters never write state

    def test_symlink_target_refused_not_written(self):
        # X5: a symlink at path is a failure, and its target is untouched
        target = self.p("victim.txt")
        with open(target, "w") as f:
            f.write("original\n")
        link = self.p("b.jsonl")
        os.symlink(target, link)
        r = W.run({"adapter": "jsonl", "path": link, "timeout_s": 10}, sample_batch(), self.state)
        self.assertEqual((r.status, r.rc), (W.FAILED, 1))
        with open(target) as f:
            self.assertEqual(f.read(), "original\n")

    def test_dangling_symlink_not_created_through(self):
        link = self.p("b.jsonl")
        os.symlink(self.p("would-be-created"), link)
        r = W.run({"adapter": "jsonl", "path": link, "timeout_s": 10}, sample_batch(), self.state)
        self.assertEqual(r.status, W.FAILED)
        self.assertFalse(os.path.exists(self.p("would-be-created")))

    def test_fifo_refused_without_blocking(self):
        fifo = self.p("b.jsonl")
        os.mkfifo(fifo)
        t0 = time.monotonic()
        r = W.run({"adapter": "jsonl", "path": fifo, "timeout_s": 10}, sample_batch(), self.state)
        self.assertEqual(r.status, W.FAILED)
        self.assertLess(time.monotonic() - t0, 3)

    def test_unwritable_path_failed(self):
        c = {"adapter": "jsonl", "path": self.p("missing-dir/b.jsonl"), "timeout_s": 10}
        r = W.run(c, sample_batch(), self.state)
        self.assertEqual((r.status, r.rc), (W.FAILED, 1))

    def test_dash_is_stdout(self):
        code = ("import sys; sys.path.insert(0, %r); from ackbird.adapters import wake as W; "
                "b = W.build_batch('t', 'm', 'o', [], []); "
                "r = W.run({'adapter': 'jsonl', 'path': '-', 'timeout_s': 10}, b, %r); "
                "sys.stderr.write(r.status)" % (helpers.LIB, self.state))
        import subprocess
        p = subprocess.run([helpers.PYTHON, "-I", "-c", code], stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE)
        self.assertEqual(p.stderr.decode(), W.HANDED_OFF)
        self.assertEqual([l["schema"] for l in jsonl(p.stdout.decode())], ["wake-batch/1"])


class Receiver(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(n)
        srv = self.server
        srv.requests.append({"path": self.path, "headers": dict(self.headers), "body": body})
        if srv.mode == "redirect" and self.path == "/hook":
            self.send_response(307)
            self.send_header("Location", "/elsewhere")
            self.end_headers()
            return
        if srv.mode == "drip":
            # headers at once, then one body byte every 0.3 s: each read is
            # well inside the socket timeout, the whole exchange is not
            try:
                self.send_response(200)
                self.send_header("Content-Length", "4096")
                self.end_headers()
                for _ in range(40):
                    self.wfile.write(b"z")
                    self.wfile.flush()
                    time.sleep(0.3)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if srv.delay:
            time.sleep(srv.delay)
        try:
            self.send_response(srv.code)
            self.end_headers()
            self.wfile.write(b"ok")
        except (BrokenPipeError, ConnectionResetError):
            pass  # the client already gave up (timeout case)

    def log_message(self, *a):
        pass


class Webhook(Base):
    def setUp(self):
        super().setUp()
        self.srv = http.server.HTTPServer(("127.0.0.1", 0), Receiver)
        self.srv.requests, self.srv.code, self.srv.delay, self.srv.mode = [], 200, 0, None
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()
        self.secret = self.p("secret")
        fd = os.open(self.secret, os.O_WRONLY | os.O_CREAT, 0o600)
        os.write(fd, b"synthetic-test-secret\n")
        os.close(fd)

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def cfg(self, **kw):
        c = {"adapter": "webhook", "url": "http://127.0.0.1:%d/hook" % self.srv.server_port,
             "secret_file": self.secret, "timeout_s": 3}
        c.update(kw)
        return c

    def test_2xx_handed_off_with_hmac_and_batch_header(self):
        b = sample_batch()
        r = W.run(self.cfg(), b, self.state)
        self.assertEqual((r.status, r.rc), (W.HANDED_OFF, 0))
        req = self.srv.requests[-1]
        body = req["body"]
        self.assertEqual(json.loads(body), b)
        expect = "sha256=" + hmac.new(b"synthetic-test-secret", body, hashlib.sha256).hexdigest()
        self.assertEqual(req["headers"]["X-Ackbird-Signature"], expect)
        self.assertEqual(req["headers"]["X-Ackbird-Batch"], b["batch_id"])
        self.assertEqual(req["headers"]["Content-Type"], "application/json")

    def test_5xx_retry_4xx_failed(self):
        self.srv.code = 503
        self.assertEqual(W.run(self.cfg(), sample_batch(), self.state).status, W.RETRY)
        self.srv.code = 429
        self.assertEqual(W.run(self.cfg(), sample_batch(), self.state).status, W.RETRY)
        self.srv.code = 400
        r = W.run(self.cfg(), sample_batch(), self.state)
        self.assertEqual((r.status, r.rc), (W.FAILED, 1))

    def test_slow_receiver_timeout_retry(self):
        self.srv.delay = 3
        r = W.run(self.cfg(timeout_s=1), sample_batch(), self.state)
        self.assertEqual((r.status, r.rc), (W.RETRY, 75))

    def test_wall_clock_deadline_on_dripping_peer(self):
        # X3: a peer that keeps the connection busy cannot exceed timeout_s
        self.srv.mode = "drip"
        t0 = time.monotonic()
        r = W.run(self.cfg(timeout_s=1), sample_batch(), self.state)
        took = time.monotonic() - t0
        self.assertEqual((r.status, r.rc), (W.RETRY, 75))
        self.assertIn("wall-clock", r.detail)
        self.assertLess(took, 3)

    def test_deadline_restores_signal_state(self):
        import signal
        before = signal.getsignal(signal.SIGALRM)
        self.srv.mode = "drip"
        W.run(self.cfg(timeout_s=1), sample_batch(), self.state)
        self.assertIs(signal.getsignal(signal.SIGALRM), before)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))
        self.srv.mode = None
        self.assertEqual(W.run(self.cfg(), sample_batch(), self.state).status, W.HANDED_OFF)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))

    def test_redirect_not_followed_is_retry(self):
        # X3: a 3xx is never followed; the signed body goes to the configured URL only
        self.srv.mode = "redirect"
        r = W.run(self.cfg(), sample_batch(), self.state)
        self.assertEqual((r.status, r.rc), (W.RETRY, 75))
        self.assertIn("redirect", r.detail)
        self.assertEqual([q["path"] for q in self.srv.requests], ["/hook"])

    def test_connection_refused_retry(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        r = W.run(self.cfg(url="http://127.0.0.1:%d/" % port), sample_batch(), self.state)
        self.assertEqual(r.status, W.RETRY)

    def test_secret_file_must_be_0600(self):
        os.chmod(self.secret, 0o644)
        r = W.run(self.cfg(), sample_batch(), self.state)
        self.assertEqual(r.status, W.FAILED)
        self.assertIn("0600", r.detail)
        self.assertEqual(self.srv.requests, [])

    def test_secret_symlink_refused(self):
        link = self.p("secret-link")
        os.symlink(self.secret, link)
        r = W.run(self.cfg(secret_file=link), sample_batch(), self.state)
        self.assertEqual(r.status, W.FAILED)
        self.assertEqual(self.srv.requests, [])

    def test_plain_http_only_to_loopback(self):
        r = W.run(self.cfg(url="http://192.0.2.10/hook"), sample_batch(), self.state)
        self.assertEqual(r.status, W.FAILED)
        self.assertIn("loopback", r.detail)

    def test_https_verifies_certificates(self):
        # A plain-HTTP server spoken to with https: the TLS handshake fails
        # (no silent downgrade, no unverified context) -> retry, no POST body.
        r = W.run(self.cfg(url="https://127.0.0.1:%d/hook" % self.srv.server_port),
                  sample_batch(), self.state)
        self.assertEqual(r.status, W.RETRY)
        self.assertEqual(self.srv.requests, [])


class DuplicateBatch(Base):
    """At-least-once: the same batch handed off twice is harmless, because
    only `state ack` completes an event and claim/ack are idempotent."""

    def test_duplicate_delivery_harmless(self):
        env = {"ACKBIRD_STATE_DIR": self.state}
        envelope = json.dumps({"relay_id": "20990101-demo-01", "event_id": E1, "run_id": "demo-run-01",
                               "summary": "done"})
        self.assertEqual(run(["state", "register", "outbox"], stdin=envelope, env_extra=env)[1].strip(),
                         "CREATED")
        c = {"adapter": "jsonl", "path": self.p("b.jsonl"), "timeout_s": 10}
        b = sample_batch()
        results = []
        for _ in range(2):  # e.g. a crash after hand-off, before note-wake
            self.assertEqual(W.run(c, b, self.state).status, W.HANDED_OFF)
            eid = json.loads(open(self.p("b.jsonl")).read().splitlines()[-1])["wakes"][0]["event_id"]
            claim = run(["state", "claim", eid], env_extra=env)[1].strip()
            ack = run(["state", "ack", eid, "demo-run-01", "outbox"], env_extra=env)[1].strip()
            results.append((claim, ack))
        self.assertEqual(results, [("CLAIMED", "PROCESSED"), ("ALREADY_PROCESSED", "DUPLICATE")])
        with open(os.path.join(self.state, "processed.jsonl")) as f:
            self.assertEqual(len(f.readlines()), 1)


if __name__ == "__main__":
    unittest.main()

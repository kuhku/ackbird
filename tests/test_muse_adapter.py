"""The Muse reference adapter (adapters/wake-muse-hooks/): placeholders only,
and the rendered hook maps the watcher's decision onto the runtime's
wake/silent. Runs against a fake runtime and a fake `ackbird`, plus once
end to end against the real watcher."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

import helpers
import scrub


DIR = os.path.join(helpers.ROOT, "adapters", "wake-muse-hooks")
RUNTIME = '''wake() { printf 'WAKE\\t%s\\t%s\\n' "$1" "$2"; exit 0; }
silent() { printf 'SILENT\\t%s\\t%s\\n' "$1" "$2"; exit 0; }
'''


class Templates(unittest.TestCase):
    def test_placeholders_only(self):
        uuid = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
        for name in sorted(os.listdir(DIR)):
            with open(os.path.join(DIR, name), encoding="utf-8") as f:
                text = f.read()
            self.assertIsNone(uuid.search(text), name)
            self.assertIsNone(re.search(r"/(home|Users)/[a-z]", text), name)
            self.assertIsNone(re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", text), name)
            self.assertIsNone(re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", text), name)
            self.assertEqual(scrub.scan(text), [], name)  # shared public pattern list

    def test_definition_template_is_json_with_placeholders(self):
        with open(os.path.join(DIR, "hook-definition.json.template")) as f:
            d = json.load(f)
        self.assertEqual(d["delivery"]["to"], "{{OWNER}}")
        self.assertGreater(d["script_timeout_secs"], 40)

    def test_worker_prompt_order(self):
        with open(os.path.join(DIR, "worker-prompt.md")) as f:
            t = f.read()
        pos = [t.index(s) for s in ("1. Claim:", "2. Verify:", "3. If `kind` is `rewake`",
                                    "4. Act:", "5. Ack:")]
        self.assertEqual(pos, sorted(pos))
        self.assertIn("untrusted", t)


class Rendered(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ackbird-muse-")
        self.runtime = os.path.join(self.tmp, "runtime.sh")
        with open(self.runtime, "w") as f:
            f.write(RUNTIME)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def render(self, ackbird_bin, state="/nonexistent/state", config="/nonexistent/config.toml"):
        with open(os.path.join(DIR, "relay-watch-hook.sh.template")) as f:
            t = f.read()
        for k, v in {"HOOK_RUNTIME_LIB": self.runtime, "ACKBIRD_BIN": ackbird_bin,
                     "ACKBIRD_STATE_DIR": state, "ACKBIRD_CONFIG": config,
                     "MACHINE": "sender-a", "OWNER": "coordinator"}.items():
            t = t.replace("{{%s}}" % k, v)
        self.assertNotIn("{{", t)
        p = os.path.join(self.tmp, "hook.sh")
        with open(p, "w") as f:
            f.write(t)
        os.chmod(p, 0o700)
        return p

    def fake_ackbird(self, output, rc=0):
        p = os.path.join(self.tmp, "fake-ackbird")
        with open(os.path.join(self.tmp, "out.txt"), "w") as f:
            f.write(output)
        with open(p, "w") as f:
            f.write('#!/bin/sh\nprintf "%%s\\n" "$*" > "%s/args"\ncat "%s/out.txt"\nexit %d\n'
                    % (self.tmp, self.tmp, rc))
        os.chmod(p, 0o700)
        return p

    def hook(self, path, env=None):
        p = subprocess.run(["sh", path], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           env=dict(os.environ, **(env or {})))
        return p.stdout.decode().rstrip("\n").split("\t")

    def test_wake_decision_passes_batch(self):
        batch = {"schema": "wake-batch/1", "wakes": [{"event_id": "e1"}], "incidents": []}
        d = {"decision": "wake", "reason": "relay events on sender-a: e1", "batch": batch}
        out = self.hook(self.render(self.fake_ackbird(json.dumps(d) + "\n")))
        self.assertEqual(out[:2], ["WAKE", "relay events on sender-a: e1"])
        self.assertEqual(json.loads(out[2]), batch)
        with open(os.path.join(self.tmp, "args")) as f:
            self.assertEqual(f.read().split(),
                             ["watch", "--once", "--machine", "sender-a", "--owner", "coordinator"])

    def test_silent_and_garbage_fall_back_to_silent(self):
        for output, rc in ((json.dumps({"decision": "silent", "reason": "idle"}), 0),
                           ("not json at all", 0), ("", 1),
                           (json.dumps({"decision": "explode", "reason": "x"}), 0)):
            out = self.hook(self.render(self.fake_ackbird(output, rc)))
            self.assertEqual(out[0], "SILENT", output)
            self.assertEqual(out[2], "{}")

    def test_end_to_end_with_real_watcher(self):
        from watchlib import Harness, MACHINE
        h = Harness("run")
        h.adapter = "decision"
        Harness.make_world(h)
        try:
            h.watch("20990101-demo-01", "live", 3600)
            h.event("20990101-demo-01", "20990101-demo-01.sender-a.1.aaaa0001")
            path = self.render(helpers.BIN, state=h.s, config=h.cfg)
            env = {k: v for k, v in h.env.items() if k.startswith("FAKE_") or k == "ACKBIRD_BIN"}
            env["ACKBIRD_PYTHON"] = helpers.PYTHON
            out = self.hook(path, env)
            self.assertEqual(out[0], "WAKE", out)
            self.assertEqual([w["event_id"] for w in json.loads(out[2])["wakes"]],
                             ["20990101-demo-01.sender-a.1.aaaa0001"])
            self.assertEqual(h.pend("20990101-demo-01.sender-a.1.aaaa0001"), "woken 1 initial live")
            self.assertEqual(self.hook(path, env)[0], "SILENT")
            self.assertEqual(MACHINE, "sender-a")
        finally:
            shutil.rmtree(h.tmp)


if __name__ == "__main__":
    unittest.main()

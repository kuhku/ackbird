"""Harness for the watcher tests: scratch state dir, scratch config, fake ssh
that runs the real `ackbird wait` against a fake relay root (no network),
fake exec adapter. Synthetic fixtures only (machine sender-a, owner
coordinator, relays 20990101-*, documentation addresses)."""
import datetime
import hashlib
import json
import os
import shutil
import tempfile
import unittest

from helpers import BIN, HERE, jsonl, run, tree_digest

FAKES = os.path.join(HERE, "fakes")
MACHINE = "sender-a"
OWNER = "coordinator"
RUN = "demo-run-01"


def utc_iso(offset_s=0):
    return (datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(seconds=offset_s)).isoformat()


class Harness(unittest.TestCase):
    """Per-class scratch world (setUpClass) so numbered cases can build on each
    other like the live shell suite; subclasses wanting isolation call
    make_world() in setUp instead."""

    boundary = "enforced"
    ack_trial = False
    report_fetch = None
    adapter = "jsonl"
    health_incident_s = 300
    wake_timeout_s = 10

    @classmethod
    def make_world(cls, obj):
        obj.tmp = tempfile.mkdtemp(prefix="ackbird-watch-")
        obj.s = os.path.join(obj.tmp, "state")
        obj.root = os.path.join(obj.tmp, "sender-home", "relay")
        obj.home = os.path.join(obj.tmp, "home")
        for d in (obj.s, obj.root, obj.home):
            os.makedirs(d)
        open(os.path.join(obj.s, "processed.jsonl"), "w").close()
        obj.ssh_log = os.path.join(obj.tmp, "ssh.log")
        obj.batches = os.path.join(obj.tmp, "batches.jsonl")
        obj.adapter_out = os.path.join(obj.tmp, "adapter-in.jsonl")
        obj.adapter_rc = os.path.join(obj.tmp, "adapter-rc")
        obj.ssh_config = os.path.join(obj.tmp, "ssh_config")
        open(obj.ssh_config, "w").close()
        obj.cfg = os.path.join(obj.tmp, "config.toml")
        with open(obj.cfg, "w") as f:
            f.write(cls.config_text(obj))
        obj.env = {"ACKBIRD_STATE_DIR": obj.s, "ACKBIRD_CONFIG": obj.cfg,
                   "FAKE_SSH_LOG": obj.ssh_log, "FAKE_RELAY_ROOT": obj.root,
                   "ACKBIRD_BIN": BIN, "FAKE_ADAPTER_OUT": obj.adapter_out,
                   "FAKE_ADAPTER_RC_FILE": obj.adapter_rc}

    @classmethod
    def setUpClass(cls):
        cls.make_world(cls)

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "tmp", None):
            shutil.rmtree(cls.tmp)

    # config ----------------------------------------------------------------------
    @classmethod
    def config_text(cls, obj):
        wake = {"jsonl": 'adapter = "jsonl"\npath = "%s"\n' % obj.batches,
                "exec": 'adapter = "exec"\ncommand = "%s"\n' % os.path.join(FAKES, "fake-adapter"),
                "decision": 'adapter = "decision"\n'}[obj.adapter]
        return ("# synthetic test config\n"
                "[machine.%s]\n"
                'ssh_alias = "ackbird-%s"\n'
                'ssh_command = "%s"\n'
                'ssh_config = "%s"\n'
                'boundary = "%s"\n'
                "wait_timeout_s = 1\n"
                "ssh_cap_s = 15\n"
                "health_incident_s = %d\n%s%s\n"
                "[wake]\n%stimeout_s = %d\n"
                % (MACHINE, MACHINE, os.path.join(FAKES, "fake-ssh"), obj.ssh_config,
                   obj.boundary, obj.health_incident_s,
                   "ack_trial = true\n" if obj.ack_trial else "",
                   'report_fetch = "%s"\n' % obj.report_fetch if obj.report_fetch else "",
                   wake, obj.wake_timeout_s))

    def write_config(self):
        with open(self.cfg, "w") as f:
            f.write(self.config_text(self))

    # fixtures -----------------------------------------------------------------------
    def watch(self, rid, mode, expires_offset_s, owner=OWNER, **extra):
        """A watch file as `ackbird relay open` writes it (fixture shortcut:
        lets a test create already-expired watches)."""
        d = os.path.join(self.s, "watches")
        os.makedirs(d, exist_ok=True)
        man = {"relay_id": rid, "machine": MACHINE, "ssh_alias": "ackbird-" + MACHINE,
               "owner": owner, "runs": [{"run_id": RUN, "agent": "agent-a"}],
               "expires_at": utc_iso(expires_offset_s), "mode": mode, "opened_at": utc_iso()}
        man.update(extra)
        with open(os.path.join(d, rid + ".json"), "w") as f:
            json.dump(man, f)

    def event(self, rid, eid, summary="done", raw=None):
        d = os.path.join(self.root, rid, "outbox")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, eid + ".json"), "w") as f:
            f.write(raw if raw is not None else json.dumps(
                {"schema": "relay-event/v2", "relay_id": rid, "event_id": eid, "run_id": RUN,
                 "agent": "agent-a", "machine": MACHINE, "owner_chat_id": OWNER,
                 "kind": "completed", "summary": summary}))
        return os.path.join(d, eid + ".json")

    # running -----------------------------------------------------------------------
    def watch_run(self, *extra, env=None):
        e = dict(self.env)
        if env:
            e.update(env)
        rc, out, err = run(["watch", "--once", "--machine", MACHINE, "--owner", OWNER] + list(extra),
                           home=self.home, env_extra=e)
        lines = jsonl(out)
        # stored on the class: numbered cases in one class build on each other
        cls = type(self)
        cls.rc, cls.out, cls.err = rc, out, err
        cls.dec = lines[-1] if lines else {}
        self.assertEqual(rc, 0, "watch rc=%s stderr=%s out=%s" % (rc, err, out))
        return self.dec

    def st(self, *args):
        rc, out, _ = run(["state"] + list(args), home=self.home,
                         env_extra={"ACKBIRD_STATE_DIR": self.s})
        return out.strip()

    # inspection ----------------------------------------------------------------------
    def pend(self, eid):
        try:
            with open(os.path.join(self.s, "pending", eid + ".json")) as f:
                r = json.load(f)
        except OSError:
            return "none"
        w = r["wakes"]
        return "%s %d %s %s" % (r["state"], len(w), w[-1]["kind"] if w else "-",
                                w[-1]["mode"] if w else "-")

    def backdate(self, eid, field, sec):
        p = os.path.join(self.s, "pending", eid + ".json")
        with open(p) as f:
            r = json.load(f)

        def bd(s):
            return (datetime.datetime.fromisoformat(s) - datetime.timedelta(seconds=sec)).isoformat()
        if field == "wake":
            r["wakes"][-1]["at"] = bd(r["wakes"][-1]["at"])
        elif field == "claimed":
            r["claimed_at"] = bd(r["claimed_at"])
        else:
            r["discovered_at"] = bd(r["discovered_at"])
        with open(p, "w") as f:
            json.dump(r, f)

    def files(self, sub, prefix="", suffix=""):
        d = os.path.join(self.s, sub)
        if not os.path.isdir(d):
            return []
        return sorted(n for n in os.listdir(d) if n.startswith(prefix) and n.endswith(suffix))

    def logs(self, event=None):
        out = []
        for n in self.files("logs", "watch-%s-" % MACHINE, ".jsonl"):
            out += jsonl(open(os.path.join(self.s, "logs", n)).read())
        return [l for l in out if event is None or l["event"] == event]

    def health(self):
        try:
            with open(os.path.join(self.s, "watch-health", MACHINE + ".json")) as f:
                return json.load(f)
        except OSError:
            return None

    def set_health(self, **kw):
        h = self.health() or {}
        h.update(kw)
        with open(os.path.join(self.s, "watch-health", MACHINE + ".json"), "w") as f:
            json.dump(h, f)

    def ssh_calls(self):
        try:
            with open(self.ssh_log) as f:
                return f.read().splitlines()
        except OSError:
            return []

    def batch_lines(self):
        try:
            return jsonl(open(self.batches).read())
        except OSError:
            return []

    def adapter_inputs(self):
        try:
            return jsonl(open(self.adapter_out).read())
        except OSError:
            return []

    def set_adapter_rc(self, rc):
        with open(self.adapter_rc, "w") as f:
            f.write("%d\n" % rc)

    def incident(self, key, owner=OWNER, machine=MACHINE, reported=False):
        d = os.path.join(self.s, "incidents")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, key + ".json"), "w") as f:
            json.dump({"id": key, "created_at": utc_iso(), "machine": machine, "owner": owner,
                       "summary": "synthetic incident " + key, "detail": {}}, f)
        if reported:
            with open(os.path.join(d, key + ".reported"), "w") as f:
                f.write("reported_at %s\n" % utc_iso())

    def state_digest(self):
        return tree_digest(self.s)


def sha256_text(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()

"""install/macos/install-boundary.sh in MOCK mode (ACKBIRD_INSTALL_MOCK=1): a
scratch home, the real python3 and ssh-keygen, and the test double
tests/fakes/macos/sandbox-exec that enforces the GENERATED profile through an
audit hook. No real Seatbelt, no real ~/.ssh. Synthetic values only."""
import errno
import fcntl
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from helpers import HERE, ROOT

INSTALL = os.path.join(ROOT, "install", "macos", "install-boundary.sh")
AKPY = os.path.join(ROOT, "install", "macos", "ak_block.py")
FAKE_SBX = os.path.join(HERE, "fakes", "macos", "sandbox-exec")
KEYGEN = shutil.which("ssh-keygen")
BEGIN = "# >>> ackbird-wait ackbird-wait (managed by install/macos/install-boundary.sh; do not edit)"
END = "# <<< ackbird-wait ackbird-wait"


def sha(p):
    with open(p, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def keygen(path, comment="k"):
    subprocess.run([KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", path], check=True)
    return subprocess.run([KEYGEN, "-lf", path + ".pub"], stdout=subprocess.PIPE,
                          check=True).stdout.decode().split()[1]


# synthetic, non-key public-key lines (built at runtime, so no key-shaped literal sits in the file)
SYNTH_KEY_PREFIX = "AAAAC3NzaC1lZDI1NTE5" + "AAAAI"


def _rb(path):
    with open(path, "rb") as f:
        return f.read()


class World(unittest.TestCase):
    def setUp(self):
        os.chmod(FAKE_SBX, 0o755)
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="ackbird-mi-"))
        self.home = os.path.join(self.tmp, "home")
        self.relay = os.path.join(self.home, "relay")
        self.bin = os.path.join(self.tmp, "bin")
        for d in (self.relay, self.bin, os.path.join(self.home, ".ssh"), os.path.join(self.home, "mock-etc-ssh")):
            os.makedirs(d)
        os.symlink(FAKE_SBX, os.path.join(self.bin, "sandbox-exec"))
        self.key = os.path.join(self.tmp, "id_relay")
        self.fpr = keygen(self.key)
        self.hk = keygen(os.path.join(self.home, "mock-etc-ssh", "ssh_host_ed25519_key"), "host")
        self.ak = os.path.join(self.home, ".ssh", "authorized_keys")
        self.other = "ssh-ed25519 " + SYNTH_KEY_PREFIX + "OtherKey" * 5 + " operator-laptop"
        with open(self.ak, "w") as f:                       # an existing, unrelated key; no final newline
            f.write("# my keys\n" + self.other)
        os.chmod(self.ak, 0o600)
        self.ak_orig = _rb(self.ak)
        self.W = os.path.join(self.home, ".local", "libexec", "ackbird-wait")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def env(self):
        e = dict(os.environ, PATH=self.bin + ":" + os.environ["PATH"], ACKBIRD_INSTALL_MOCK="1",
                 ACKBIRD_INSTALL_HOME=self.home)
        e.update(getattr(self, "extra_env", {}))
        return e

    def run_inst(self, *args):
        self.cwd = os.path.join(self.tmp, "cwd")
        os.makedirs(self.cwd, exist_ok=True)
        p = subprocess.run(["sh", getattr(self, "installer", INSTALL)] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           env=self.env(), cwd=self.cwd)
        self.rc, self.out, self.err = p.returncode, p.stdout.decode(), p.stderr.decode()
        return self.rc

    def install(self, *extra, key=None, fpr=None):
        return self.run_inst("--pubkey", (key or self.key) + ".pub", "--fingerprint", fpr or self.fpr,
                             "--relay-root", self.relay, "--profile-name", "ackbird-wait",
                             "--allow-src", "192.0.2.50", *extra)

    def uninstall(self):
        return self.run_inst("--profile-name", "ackbird-wait", "--uninstall")

    def ak_text(self):
        return _rb(self.ak).decode()

    def with_template_line(self, line):
        """Run the installer from a scratch copy of the tree whose profile template gains `line`."""
        self.with_template_edit(lambda t: t + "\n%s\n" % line)

    def with_template_edit(self, edit):
        """Run the installer from a scratch copy of the tree whose profile template is edit(template)."""
        repo = os.path.join(self.tmp, "repo")             # the real template is untouched
        shutil.copytree(ROOT, repo, ignore=shutil.ignore_patterns("tests", "__pycache__", "*.mutbak"))
        tpl = os.path.join(repo, "install", "macos", "ackbird-wait.sb.template")
        with open(tpl, encoding="utf-8") as f:
            text = f.read()
        with open(tpl, "w", encoding="utf-8") as f:
            f.write(edit(text))
        self.installer = os.path.join(repo, "install", "macos", "install-boundary.sh")

    def expect_fail(self, gate):
        self.assertEqual(self.install(), 1, self.out)
        self.assertIn("FAIL [%s]" % gate, self.out)
        order = ["M1", "M2", "M3", "M4", "M5", "M6"]
        for g in order[:order.index(gate)]:
            self.assertIn("PASS: [%s]" % g, self.out)
        for g in order[order.index(gate):]:
            self.assertNotIn("PASS: [%s]" % g, self.out)
        self.assertEqual(_rb(self.ak), self.ak_orig)    # the key was never added
        self.assertNotIn("RESULT ackbird-boundary-macos BEGIN", self.out)

    def fault(self, name):
        with open(os.path.join(self.bin, "sbx-fault"), "w") as f:
            f.write(name)


class Install(World):
    def test_fingerprint_refused_before_any_change(self):
        self.assertEqual(self.install(fpr="SHA256:" + "A" * 43), 1)
        self.assertIn("fingerprint mismatch", self.err)
        self.assertEqual(_rb(self.ak), self.ak_orig)
        self.assertFalse(os.path.exists(self.W))

    def test_success_block_profile_and_result(self):
        self.assertEqual(self.install(), 0, self.out + self.err)
        for g in ("M1", "M2", "M3", "M4", "M5", "M6"):
            self.assertIn("PASS: [%s]" % g, self.out)
        self.assertIn("FINGERPRINT: %s" % self.hk, self.out)
        lines = self.ak_text().splitlines()
        self.assertEqual(lines[:2], ["# my keys", self.other])          # untouched, newline added only
        self.assertEqual(lines[2], BEGIN)
        self.assertEqual(lines[3], 'restrict,from="192.0.2.50",command="%s/relay-wait-serve" %s'
                         % (self.W, open(self.key + ".pub").read().strip()))
        self.assertEqual(lines[4], END)
        self.assertEqual(len(lines), 5)
        prof = _rb(os.path.join(self.W, "ackbird-wait.sb")).decode()
        rules = "\n".join(l.split(";;")[0] for l in prof.splitlines())
        self.assertNotRegex(rules, r"\{[0-9]+\}")                       # the {8} lesson
        self.assertIn("[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]-[a-z0-9-]+/outbox", rules)
        self.assertIn('(deny file-write-create (prefix "/cores/"))', rules)  # the /cores lesson
        self.assertIn("(deny default)", rules)
        self.assertNotIn("@", rules)
        for f in ("relay-wait-serve", "relay-wait-serve.py", "serve.conf", "ackbird/wait.py", "ackbird/envelope.py"):
            self.assertIn("sha256: %s  %s" % (sha(os.path.join(self.W, f)), os.path.join(self.W, f)), self.out)
        conf = _rb(os.path.join(self.W, "serve.conf")).decode()
        self.assertIn("ROOT=%s\n" % self.relay, conf)
        launcher = _rb(os.path.join(self.W, "relay-wait-serve")).decode()
        self.assertIn("W=%s\n" % self.W, launcher)
        self.assertNotIn("/nonexistent", launcher)

    def test_rerun_converges_unchanged(self):
        self.install()
        after = _rb(self.ak)
        self.assertEqual(self.install(), 0, self.err)
        self.assertIn("authorized_keys: UNCHANGED", self.out)
        self.assertNotIn("written:", self.out)
        self.assertEqual(_rb(self.ak), after)

    def test_new_key_replaces_our_block_in_place(self):
        self.install()
        key2 = os.path.join(self.tmp, "id_relay2")
        fpr2 = keygen(key2)
        self.assertEqual(self.install(key=key2, fpr=fpr2), 0, self.err)
        self.assertIn("authorized_keys: REPLACED", self.out)
        t = self.ak_text()
        self.assertEqual(t.count(BEGIN), 1)
        self.assertIn(open(key2 + ".pub").read().strip(), t)
        self.assertNotIn(open(self.key + ".pub").read().split()[1], t)
        self.assertTrue(t.startswith("# my keys\n" + self.other + "\n"))

    def test_malformed_markers_refused_file_untouched(self):
        with open(self.ak, "a") as f:
            f.write("\n" + BEGIN + "\nsomething\n")              # BEGIN without END
        before = _rb(self.ak)
        self.assertEqual(self.install(), 1)
        self.assertIn("FAIL [M6]", self.out)
        self.assertEqual(_rb(self.ak), before)

    def test_uninstall_exact(self):
        self.install()
        self.assertEqual(self.uninstall(), 0, self.err)
        self.assertIn("byte-identical to the pre-install snapshot", self.out)
        # only difference allowed: the newline the install added to the last line
        self.assertEqual(_rb(self.ak), self.ak_orig + b"\n")
        self.assertFalse(os.path.exists(self.W))
        self.assertFalse(os.path.exists(os.path.join(self.relay, "20990101-ackbird-canary-02")))
        self.assertEqual(self.uninstall(), 0)                    # idempotent

    def test_uninstall_keeps_lines_added_by_someone_else(self):
        self.install()
        with open(self.ak, "a") as f:
            f.write("ssh-ed25519 " + SYNTH_KEY_PREFIX + ("New" * 14)[:40] + " later\n")
        self.assertEqual(self.uninstall(), 0, self.err)
        t = self.ak_text()
        self.assertNotIn(BEGIN, t)
        self.assertIn(" later\n", t)
        self.assertIn("WARN: authorized_keys differs from the pre-install snapshot", self.out)

    def test_concurrent_run_refused(self):
        os.makedirs(os.path.join(self.home, ".local", "share", "ackbird-wait", ".install.lock.d"))
        self.assertEqual(self.install(), 2)
        self.assertIn("nothing was changed", self.err)
        self.assertFalse(os.path.exists(self.W))


class Gates(World):
    def test_M1_positive_control(self):
        self.fault("deny_outbox")
        self.expect_fail("M1")

    def test_M3_outside_read(self):
        self.fault("allow_read")
        self.expect_fail("M3")

    def test_M3_direct_read_only(self):
        # only the in-sandbox probe can see this leak (the chain never reads ~/.ssh)
        self.fault("allow_read_ssh")
        self.expect_fail("M3")
        self.assertIn("a read outside the outboxes was allowed", self.out)

    def test_profile_with_forbidden_allow_refused_before_any_change(self):
        for line in ('(allow file-write* (regex #"^@ROOTRE@/"))', "(allow network*)", "(allow process-fork)"):
            with self.subTest(line=line):
                self.with_template_line(line)
                self.assertNotEqual(self.install(), 0, self.out)
                self.assertIn("forbidden allow rule", self.err + self.out)
                self.assertEqual(_rb(self.ak), self.ak_orig)
                self.assertFalse(os.path.exists(os.path.join(self.W, "ackbird-wait.sb")))
                shutil.rmtree(os.path.join(self.tmp, "repo"))

    def test_M4_write(self):
        self.fault("allow_write")
        self.expect_fail("M4")
        # the probe's code is never treated as a path (it once created a file named after itself)
        self.assertEqual(os.listdir(self.cwd), [])


class Provider(World):
    """W9: the Python provider (an Xcode on an external "volume", found via xcrun)."""

    def setUp(self):
        super().setUp()
        self.dev = os.path.join(self.tmp, "Volumes", "ExtSSD", "Xcode.app", "Contents", "Developer")
        self.make_python(self.dev)
        os.symlink(os.path.join(HERE, "fakes", "macos", "xcrun"), os.path.join(self.bin, "xcrun"))
        # X6: python3 on PATH is an xcrun shim, as /usr/bin/python3 is on a Mac
        os.symlink(os.path.join(HERE, "fakes", "macos", "python3-shim"), os.path.join(self.bin, "python3"))
        self.extra_env = {"FAKE_XCRUN_PYTHON": self.spy}

    def env(self):
        e = super().env()
        e["FAKE_SHIM_PYTHON"] = os.path.realpath(sys.executable)
        return e

    def make_python(self, dev):
        """A provider python: a stub interpreter plus the framework dylib its loader maps."""
        os.makedirs(os.path.join(dev, "usr", "bin"))
        lib = os.path.join(dev, "Library", "Frameworks", "Python3.framework", "Versions", "3.9", "Python3")
        os.makedirs(os.path.dirname(lib))
        open(lib, "w").close()
        self.spy = os.path.join(dev, "usr", "bin", "python3")
        with open(self.spy, "w") as f:
            # a provider's own python3 never consults DEVELOPER_DIR (only the xcrun shim does)
            f.write('#!/bin/sh\nunset DEVELOPER_DIR\nexec %s "$@"\n' % os.path.realpath(sys.executable))
        os.chmod(self.spy, 0o755)
        with open(self.spy + ".deps", "w") as f:
            f.write(lib + "\n")

    def test_provider_resolved_exec_d_and_allowed_read_only(self):
        self.assertEqual(self.install(), 0, self.out + self.err)
        self.assertIn("serving python: %s (provider tree %s" % (self.spy, self.dev), self.out)
        self.assertIn("PASS: [M1]", self.out)
        conf = _rb(os.path.join(self.W, "serve.conf")).decode()
        self.assertIn("\nPY=%s\n" % self.spy, conf)
        self.assertIn("\nPYPROV=%s\n" % self.dev, conf)
        self.assertIn("\nPY=%s\n" % self.spy, _rb(os.path.join(self.W, "relay-wait-serve")).decode())
        prof = _rb(os.path.join(self.W, "ackbird-wait.sb")).decode()
        self.assertIn('(allow file-read*\n  (subpath "%s"))' % self.dev, prof)
        self.assertNotIn('(subpath "%s")' % os.path.dirname(os.path.dirname(os.path.dirname(self.dev))), prof)

    def test_collector_pins_the_resolved_python_and_provider(self):
        self.assertEqual(self.install(), 0, self.out + self.err)
        p = subprocess.run(["sh", os.path.join(ROOT, "install", "macos", "collect-integrity.sh"), "ackbird-wait",
                            self.home, os.path.join(self.home, "mock-etc-ssh")], stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, env=self.env())
        self.assertEqual(p.returncode, 0, p.stderr)
        vals = dict(l.split("\t", 1) for l in p.stdout.decode().splitlines() if "\t" in l)
        self.assertEqual(vals["runtime.python.path"], self.spy)
        self.assertEqual(vals["runtime.python.provider"], self.dev)
        self.assertEqual(vals["runtime.python"], hashlib.sha256(_rb(self.spy)).hexdigest())
        self.assertEqual(vals["ak.block.count"], "1")

    def test_M1_fails_without_the_provider_rule(self):
        self.with_template_edit(lambda t: t.replace('(allow file-read*\n  (subpath "@PYPROV@"))', ""))
        self.expect_fail("M1")
        self.assertIn("Library not loaded", self.out + self.err + self.evidence())

    def test_developer_dir_names_the_provider(self):
        other = os.path.join(self.tmp, "Volumes", "ExtSSD", "Tools", "Developer")
        self.make_python(other)
        self.extra_env = {"FAKE_XCRUN_PYTHON": self.spy, "DEVELOPER_DIR": other}
        self.assertEqual(self.install(), 0, self.out + self.err)
        self.assertIn("\nPYPROV=%s\n" % other, _rb(os.path.join(self.W, "serve.conf")).decode())

    def test_provider_containing_our_data_refused(self):
        self.make_python(os.path.join(self.tmp, "devtools"))
        self.extra_env = {"FAKE_XCRUN_PYTHON": self.spy, "DEVELOPER_DIR": self.tmp}   # holds the home
        self.assertNotEqual(self.install(), 0, self.out)
        self.assertIn("refusing to let the sandbox read it", self.err + self.out)
        self.assertEqual(_rb(self.ak), self.ak_orig)
        self.assertFalse(os.path.exists(os.path.join(self.W, "serve.conf")))

    def evidence(self):
        out = []
        for d, _, fs in os.walk(self.home):
            out += [_rb(os.path.join(d, f)).decode("utf-8", "replace") for f in fs if f.startswith("m1")]
        return "\n".join(out)


class Serve(World):
    """The forced-command pair itself: 75 busy, 70 broken, command/env ignored."""

    def setUp(self):
        super().setUp()
        self.assertEqual(self.install(), 0, self.err)
        self.chain = os.path.join(self.W, "relay-wait-serve")

    def call(self, stdin=b'{"timeout_s":1,"watches":[{"relay_id":"20990101-demo-01"}]}', args=(), env=None):
        e = dict(os.environ, PATH=self.bin + ":" + os.environ["PATH"])
        e.update(env or {})
        p = subprocess.run([self.chain] + list(args), input=stdin, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, env=e)
        return p.returncode, p.stdout.decode(), p.stderr.decode()

    def test_busy_and_unavailable(self):
        fds = [os.open(os.path.join(self.W, "slots", str(i)), os.O_RDONLY) for i in range(1, 5)]
        try:
            for fd in fds:
                fcntl.flock(fd, fcntl.LOCK_EX)
            self.assertEqual(self.call()[0::2], (75, "ackbird-wait: busy\n"))
        finally:
            for fd in fds:
                os.close(fd)
        for i in range(1, 5):
            os.unlink(os.path.join(self.W, "slots", str(i)))
        self.assertEqual(self.call()[0::2], (70, "ackbird-wait: slots unavailable\n"))

    def test_unusable_conf_is_70(self):
        with open(os.path.join(self.W, "serve.conf"), "w") as f:
            f.write("ROOT=relative/path\nSLOTS=4\n")
        self.assertEqual(self.call()[0], 70)

    def test_root_from_conf_not_request(self):
        rc, out, _ = self.call(args=("--root", "/"), env={"SSH_ORIGINAL_COMMAND": "--root /"})
        self.assertEqual(rc, 0)
        self.assertIn('"exists": false', out)   # 20990101-demo-01 is not under the configured root


class ServeSlotErrors(unittest.TestCase):
    """W12: only contention is "busy". relay-wait-serve.py in-process, flock patched."""

    def setUp(self):
        import importlib.machinery
        import importlib.util
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="ackbird-ss-"))
        os.makedirs(os.path.join(self.tmp, "slots"))
        with open(os.path.join(self.tmp, "serve.conf"), "w") as f:
            f.write("ROOT=%s\nSLOTS=3\n" % self.tmp)
        for i in (1, 2, 3):
            open(os.path.join(self.tmp, "slots", str(i)), "w").close()
        loader = importlib.machinery.SourceFileLoader("ackbird_serve_mac", os.path.join(ROOT, "bin",
                                                                                        "relay-wait-serve-macos.py"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        self.mod = importlib.util.module_from_spec(spec)
        loader.exec_module(self.mod)
        self.mod.D = self.tmp

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_with(self, errnos):
        """errnos: one errno per slot (in order) that flock raises."""
        it = iter(errnos)

        def fake_flock(fd, op):
            raise OSError(next(it), "patched")
        real, err = self.mod.fcntl.flock, io.StringIO()
        self.mod.fcntl.flock, real_err = fake_flock, sys.stderr
        sys.stderr = err
        try:
            with self.assertRaises(SystemExit) as cm:
                self.mod.main()
        finally:
            self.mod.fcntl.flock, sys.stderr = real, real_err
        return cm.exception.code, err.getvalue()

    def test_all_contended_is_busy(self):
        self.assertEqual(self.run_with([errno.EWOULDBLOCK] * 3), (75, "ackbird-wait: busy\n"))

    def test_eacces_counts_as_contention(self):
        self.assertEqual(self.run_with([errno.EACCES, errno.EWOULDBLOCK, errno.EACCES])[0], 75)

    def test_non_contention_failures_are_broken(self):
        rc, msg = self.run_with([errno.ENOLCK] * 3)
        self.assertEqual(rc, 70)
        self.assertIn("other than contention", msg)

    def test_mixed_contention_and_error_is_broken(self):
        self.assertEqual(self.run_with([errno.EWOULDBLOCK, errno.EBADF, errno.EWOULDBLOCK])[0], 70)

    def test_unopenable_slot_skipped_rest_contended_is_busy(self):
        os.unlink(os.path.join(self.tmp, "slots", "2"))
        self.assertEqual(self.run_with([errno.EWOULDBLOCK] * 2)[0], 75)

    def test_no_slot_opened_is_broken(self):
        for i in (1, 2, 3):
            os.unlink(os.path.join(self.tmp, "slots", str(i)))
        self.assertEqual(self.run_with([]), (70, "ackbird-wait: slots unavailable\n"))


class AkBlock(unittest.TestCase):
    """ak_block.py directly."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ackbird-ak-")
        self.ak = os.path.join(self.tmp, "authorized_keys")
        self.body = os.path.join(self.tmp, "body")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def py(self, *args):
        p = subprocess.run(["python3", "-I", AKPY] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return p.returncode, p.stdout.decode().strip()

    def test_add_replace_remove_cycle(self):
        with open(self.ak, "w") as f:
            f.write("a\nb\n")
        with open(self.body, "w") as f:
            f.write("line-1\n")
        self.assertEqual(self.py("apply", self.ak, "x", self.body), (0, "ADDED"))
        self.assertEqual(self.py("apply", self.ak, "x", self.body), (0, "UNCHANGED"))
        with open(self.body, "w") as f:
            f.write("line-2\n")
        self.assertEqual(self.py("apply", self.ak, "x", self.body), (0, "REPLACED"))
        self.assertEqual(_rb(self.ak).decode().count("ackbird-wait x"), 2)
        self.assertEqual(self.py("remove", self.ak, "x"), (0, "REMOVED"))
        self.assertEqual(_rb(self.ak).decode(), "a\nb\n")
        self.assertEqual(self.py("remove", self.ak, "x"), (0, "ABSENT"))
        self.assertEqual(oct(os.stat(self.ak).st_mode & 0o777), "0o600")

    def test_other_names_untouched_and_duplicates_refused(self):
        with open(self.body, "w") as f:
            f.write("b1\n")
        self.py("apply", self.ak, "one", self.body)
        self.py("apply", self.ak, "two", self.body)
        self.assertEqual(self.py("remove", self.ak, "one"), (0, "REMOVED"))
        self.assertIn("ackbird-wait two", _rb(self.ak).decode())
        with open(self.ak, "a") as f:
            f.write(_rb(self.ak).decode())               # now two "two" blocks
        before = _rb(self.ak)
        self.assertEqual(self.py("apply", self.ak, "two", self.body)[0], 3)
        self.assertEqual(_rb(self.ak), before)


class AkBlockConcurrency(unittest.TestCase):
    """W10 (lock + snapshot re-check before the rename) and W11 (marker look-alikes)."""

    def setUp(self):
        sys.path.insert(0, os.path.dirname(AKPY))
        import ak_block
        sys.path.pop(0)
        self.m = ak_block
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="ackbird-akc-"))
        self.ak = os.path.join(self.tmp, "authorized_keys")
        self.body = os.path.join(self.tmp, "body")
        with open(self.body, "w") as f:
            f.write("restrict,command=\"/x\" key-line\n")
        with open(self.ak, "w") as f:
            f.write("# my keys\nkey-a\n")

    def tearDown(self):
        self.m._before_commit = None
        shutil.rmtree(self.tmp)

    def run_main(self, args):
        import contextlib
        with contextlib.redirect_stdout(io.StringIO()):
            return self.m.main(args)

    def concurrent_append(self, path):
        with open(path, "a") as f:
            f.write("key-appended-meanwhile\n")

    def leftovers(self):
        return [n for n in os.listdir(self.tmp) if n.startswith(".ak-ackbird.")]

    def test_append_during_apply_is_never_lost(self):
        self.m._before_commit = self.concurrent_append
        self.assertEqual(self.run_main(["apply", self.ak, "x", self.body]), 3)
        self.assertEqual(_rb(self.ak), b"# my keys\nkey-a\nkey-appended-meanwhile\n")   # untouched by us
        self.assertEqual(self.leftovers(), [])
        self.m._before_commit = None
        self.assertEqual(self.run_main(["apply", self.ak, "x", self.body]), 0)          # a re-run converges
        self.assertIn(b"key-appended-meanwhile\n", _rb(self.ak))
        self.assertIn(b"# >>> ackbird-wait x", _rb(self.ak))

    def test_append_during_remove_is_never_lost(self):
        self.assertEqual(self.run_main(["apply", self.ak, "x", self.body]), 0)
        before = _rb(self.ak)
        self.m._before_commit = self.concurrent_append
        self.assertEqual(self.run_main(["remove", self.ak, "x"]), 3)
        self.assertEqual(_rb(self.ak), before + b"key-appended-meanwhile\n")
        self.assertEqual(self.leftovers(), [])

    def test_lock_file_is_0600_and_serialises(self):
        self.assertEqual(self.run_main(["apply", self.ak, "x", self.body]), 0)
        lock = self.ak + ".ackbird-lock"
        self.assertEqual(os.stat(lock).st_mode & 0o777, 0o600)
        fd = os.open(lock, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            p = subprocess.Popen(["python3", "-I", AKPY, "remove", self.ak, "x"], stdout=subprocess.PIPE)
            with self.assertRaises(subprocess.TimeoutExpired):
                p.wait(timeout=1.0)                       # blocked on our lock
            self.assertIn(b"# >>> ackbird-wait x", _rb(self.ak))
        finally:
            os.close(fd)
        self.assertEqual(p.communicate(timeout=30)[0].strip(), b"REMOVED")

    def lookalike_refused(self, line):
        with open(self.ak, "wb") as f:
            f.write(b"key-a\n" + line + b"\nkey-b\n")
        before = _rb(self.ak)
        for args in (["apply", self.ak, "x", self.body], ["remove", self.ak, "x"]):
            with self.subTest(op=args[0]):
                err, real = io.StringIO(), sys.stderr
                sys.stderr = err
                try:
                    self.assertEqual(self.run_main(args), 3)
                finally:
                    sys.stderr = real
                self.assertIn("looks like an ackbird-wait marker", err.getvalue())
                self.assertEqual(_rb(self.ak), before)

    def test_crlf_marker_refused(self):
        self.lookalike_refused(self.m.markers("x")[0].encode() + b"\r")

    def test_trailing_space_marker_refused(self):
        self.lookalike_refused(self.m.markers("x")[1].encode() + b"  ")

    def test_truncated_begin_marker_refused(self):
        self.lookalike_refused(b"# >>> ackbird-wait x")

    def test_other_names_lookalike_is_not_ours(self):
        with open(self.ak, "w") as f:
            f.write("key-a\n# >>> ackbird-wait other-name  \n")
        self.assertEqual(self.run_main(["apply", self.ak, "x", self.body]), 0)
        self.assertIn(b"# >>> ackbird-wait other-name  \n", _rb(self.ak))


if __name__ == "__main__":
    unittest.main()

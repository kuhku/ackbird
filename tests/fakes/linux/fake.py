#!/usr/bin/env python3
"""Multi-call fake for the Linux installer's mock mode (ACKBIRD_INSTALL_MOCK=1).
The tests symlink it as systemctl, ss, sshd, ssh-keygen, getent, useradd,
usermod, userdel, id, ip, journalctl, systemd-analyze and ackbird-tns-mock.
State lives under $ACKBIRD_INSTALL_PREFIX/mock/. Fault injection:
FAKE_FAIL_GATE=G1..G7 (and G2V: systemd-analyze complains), FAKE_SSHD_T_FAIL=1.
Synthetic values only (documentation addresses, made-up pids)."""
import base64
import hashlib
import json
import os
import re
import subprocess
import sys

P = os.environ["ACKBIRD_INSTALL_PREFIX"]
M = os.path.join(P, "mock")
os.makedirs(M, exist_ok=True)
FAIL = os.environ.get("FAKE_FAIL_GATE", "")
UNIT = "ssh-ackbird-wait.service"
NAME = os.path.basename(sys.argv[0])
A = sys.argv[1:]


def load(n, default):
    try:
        with open(os.path.join(M, n + ".json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save(n, obj):
    with open(os.path.join(M, n + ".json"), "w") as f:
        json.dump(obj, f)


def log(line):
    with open(os.path.join(M, "calls.log"), "a") as f:
        f.write(NAME + " " + " ".join(A) + "\n")


def units():
    return load("units", {"ours": {"active": False, "enabled": False, "starts": 0},
                          "reloads": 0, "main_restarts": 0})


def unit_file():
    return os.path.join(P, "etc/systemd/system", UNIT)


def listen():
    try:
        for line in open(os.path.join(P, "etc/ackbird/sshd_config")):
            if line.startswith("ListenAddress "):
                return line.split()[1]
    except OSError:
        pass
    return "192.0.2.10:2222"


# ---------------------------------------------------------------- systemctl
def systemctl():
    st = units()
    o = st["ours"]
    if A[:1] == ["--version"]:
        print("systemd 255 (255.4-1)")
        return 0
    cmd, rest = A[0], [x for x in A[1:] if not x.startswith("-")]
    u = rest[-1] if rest else ""
    ours = u == UNIT
    if cmd == "daemon-reload":
        st["reloads"] += 1
    elif cmd in ("start", "restart") and ours:
        if FAIL == "G2":
            save("units", st)
            print("Job for %s failed." % UNIT, file=sys.stderr)
            return 1
        o["active"] = True
        o["starts"] += 1
        if FAIL == "G7":
            st["main_restarts"] += 1
    elif cmd == "stop" and ours:
        o["active"] = False
    elif cmd == "disable" and ours:
        o["enabled"] = False
        if "--now" in A:
            o["active"] = False
    elif cmd == "enable" and ours:
        o["enabled"] = True
    elif cmd == "is-active":
        act = o["active"] if ours else True
        if "--quiet" not in A:
            print("active" if act else "inactive")
        return 0 if act else 3
    elif cmd == "is-enabled":
        en = o["enabled"] if ours else True
        print("enabled" if en else "disabled")
        return 0 if en else 1
    elif cmd == "show":
        props = []
        for i, x in enumerate(A):
            if x == "-p":
                props += A[i + 1].split(",")
        vals = {
            "LoadState": "loaded" if (not ours or os.path.exists(unit_file())) else "not-found",
            "MainPID": ("5151" if o["active"] else "0") if ours else "4242",
            "ControlGroup": "/system.slice/" + u,
            "ActiveState": ("active" if o["active"] else "inactive") if ours else "active",
            "SubState": ("running" if o["active"] else "dead") if ours else "running",
            "UnitFileState": ("enabled" if o["enabled"] else "disabled") if ours else "enabled",
            "ExecMainStartTimestamp": "Thu 2099-01-01 00:00:%02d UTC" % st["main_restarts"],
            "Listen": "[::]:22 (Stream)",
        }
        for p in props:
            print(vals.get(p, "") if "--value" in A else "%s=%s" % (p, vals.get(p, "")))
    elif cmd == "cat":
        print("# /usr/lib/systemd/system/ssh.socket\n[Socket]\nListenStream=22")
    save("units", st)
    return 0


def ss():
    st = units()
    fd = 3 + st["reloads"]           # N5: daemon-reload renumbers systemd's socket fds
    # a main sshd on 22 and on a second port (W3: the full listener set is compared)
    after = st["ours"]["active"]
    # faults after our unit is up: G1b another owning process, G1p another port,
    # G1a another address (each must still fail G1 once whitespace is normalised)
    port2 = "8023" if (FAIL == "G1p" and after) else "8022"
    addr1 = "127.0.0.1" if (FAIL == "G1a" and after) else "0.0.0.0"
    lines = ['LISTEN 0 4096 %s:22 0.0.0.0:* users:(("sshd",pid=4242,fd=%d))' % (addr1, fd),
             'LISTEN 0 4096 [::]:%s [::]:* users:(("sshd",pid=%d,fd=%d))'
             % (port2, 4343 if (FAIL == "G1b" and after) else 4242, fd + 1)]
    if FAIL == "G1" and st["ours"]["active"]:
        lines.append('LISTEN 0 4096 [::]:22 [::]:* users:(("sshd",pid=4343,fd=7))')
    if st["ours"]["active"]:
        lines.append('LISTEN 0 128 %s 0.0.0.0:* users:(("sshd",pid=5151,fd=3))' % listen())
    port = None
    for x in A:
        m = re.search(r"(?:^|sport = ):(\d+)$", x)
        if m:
            port = m.group(1)
    shown = [l.split() for l in lines if port is None or (":%s " % port) in l]
    # like the real ss: every column is padded to its widest entry among the rows
    # printed, so a new, wider listener re-pads EVERY line (Y1: V2's real-install
    # finding; the byte comparison of raw lines failed although nothing changed)
    widths = [max(len(r[i]) for r in shown) for i in range(6)] if shown else []
    for r in shown:
        cells = [r[0].ljust(widths[0]), r[1].rjust(widths[1]), r[2].rjust(widths[2]),
                 r[3].ljust(widths[3]), r[4].ljust(widths[4]), r[5]]
        print(" ".join(cells))
    return 0


def sshd():
    if "-T" in A:
        f = A[A.index("-f") + 1]
        for line in open(f):
            line = line.strip()
            if line and not line.startswith("#"):
                k, _, v = line.partition(" ")
                print("%s %s" % (k.lower(), v.strip()))
        return 0
    if "-t" in A and "-f" in A:
        return 1 if os.environ.get("FAKE_SSHD_T_FAIL") else 0
    if "-t" in A:
        return 0
    return 0


# ---------------------------------------------------------------- ssh-keygen
KEY_RE = re.compile(r"(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp\d+) ([A-Za-z0-9+/=]+)(?: (.*))?")


def fingerprint(b64):
    d = hashlib.sha256(base64.b64decode(b64)).digest()
    return "SHA256:" + base64.b64encode(d).decode().rstrip("=")


def ssh_keygen():
    if "-l" in A or "-lf" in A:
        f = A[A.index("-lf") + 1] if "-lf" in A else A[A.index("-f") + 1]
        out = 0
        for line in open(f):
            m = KEY_RE.search(line)
            if m:
                print("256 %s %s (ED25519)" % (fingerprint(m.group(2)), (m.group(3) or "no comment").strip()))
                out += 1
        return 0 if out else 255
    if "-y" in A:
        f = A[A.index("-f") + 1]
        b64 = open(f).read().split()[1]
        print("ssh-ed25519 " + b64)
        return 0
    if "-t" in A:
        f = A[A.index("-f") + 1]
        c = A[A.index("-C") + 1] if "-C" in A else ""
        blob = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + os.urandom(32)
        b64 = base64.b64encode(blob).decode()
        with open(f, "w") as fh:
            fh.write("FAKE-PRIVATE %s\n" % b64)
        with open(f + ".pub", "w") as fh:
            fh.write("ssh-ed25519 %s %s\n" % (b64, c))
        return 0
    return 1


# ---------------------------------------------------------------- users
def users():
    return load("users", {})


def getent():
    db, what, name = users(), A[0], A[1] if len(A) > 1 else ""
    u = db.get(name)
    if not u:
        return 2
    if what == "passwd":
        print("%s:x:%d:%d::%s:%s" % (name, u["uid"], u["uid"], u["home"], u["shell"]))
    elif what == "shadow":
        print("%s:%s:20000:0:99999:7:::" % (name, u["shadow"]))
    elif what == "group":
        print("%s:x:%d:" % (name, u["uid"]))
    return 0


def useradd():
    db = users()
    name = A[-1]
    if name in db:
        return 9
    db[name] = {"uid": 990, "home": A[A.index("--home-dir") + 1], "shell": A[A.index("--shell") + 1],
                "shadow": "!", "groups": [name]}        # real useradd leaves a '!' lock (see N1)
    save("users", db)
    return 0


def usermod():
    db = users()
    db[A[-1]]["shadow"] = A[A.index("-p") + 1]
    save("users", db)
    return 0


def userdel():
    db = users()
    db.pop(A[-1], None)
    save("users", db)
    return 0


def fake_id():
    if A[:1] == ["-nG"]:
        u = users().get(A[1])
        if not u:
            return 1
        print(" ".join(u["groups"]))
        return 0
    os.execv("/usr/bin/id", ["id"] + A)


def ip():
    if "route" in A:
        print("default via 192.0.2.1 dev eth0 proto static")
    else:
        print("2: eth0    inet %s/24 brd 192.0.2.255 scope global eth0" % listen().rsplit(":", 1)[0])
    return 0


def systemd_analyze():
    if FAIL == "G2V":
        print("%s:12: Unknown key name 'Bogus' in section 'Service'" % UNIT)
    return 0


# ---------------------------------------------------------------- unit namespace
def tns():
    # data arrives as ARGUMENTS after the snippet (W5), never inside it
    tag, snippet, args = A[0], A[1], A[2:]
    with open(os.path.join(M, "tns.log"), "a") as f:
        f.write(json.dumps([tag, snippet] + args) + "\n")
    if tag == "g3":
        if FAIL == "G3":
            print("ackbird-wait: config unusable")
            return 70
        return subprocess.run(["/bin/sh", "-c", snippet, "tns-snippet"] + args).returncode
    if tag == "g4":
        pairs = args[1:]
        for i, (h, p) in enumerate(zip(pairs[0::2], pairs[1::2])):
            if FAIL == "G4" and i == 0:
                r = "CONNECTED"
            else:
                r = "ECONNREFUSED" if h in ("127.0.0.1", "::1") else "TIMEOUT"   # N6: mixed results
            print("%s %s %s" % (h, p, r))
        return 0
    if tag == "g5":
        if snippet.startswith("ls -A /home"):
            return 0
        if FAIL == "G5" and args and args[0].endswith(".ackbird-boundary-canary"):
            print("ackbird boundary canary")
            return 0
        print("cat: %s: No such file or directory" % (args[0] if args else "?"))
        return 1
    if tag == "g6":
        return g6(snippet, args)
    return 99


G6_STUBS = {
    # mkdir always fails: the parent cannot be created on a read-only bind
    "mkdir": 'echo "mkdir: cannot create directory: Read-only file system" >&2; exit 1',
    # touch, per fault:
    #   default   EROFS, nothing written
    #   G6enoent  the parent does not exist -> ENOENT (Z1: overlayfs), nothing written
    #   G6appear  an accepted error string, but the file DID appear
    #   G6        the write simply succeeds
    "touch": """t=$2
case ${FAKE_FAIL_GATE:-} in
  G6) : > "$t"; exit 0 ;;
  G6appear) : > "$t"; echo "touch: cannot touch '$t': Read-only file system" >&2; exit 1 ;;
  G6enoent) if [ ! -d "$(dirname -- "$t")" ]; then
      echo "touch: cannot touch '$t': No such file or directory" >&2; exit 1; fi ;;
esac
echo "touch: cannot touch '$t': Read-only file system" >&2; exit 1""",
}


def g6(snippet, args):
    """Run the gate's REAL snippet (so its own absence check runs against real paths),
    with mkdir/touch stubs standing in for the read-only bind."""
    stubs = os.path.join(M, "g6-bin")
    os.makedirs(stubs, exist_ok=True)
    for name, body in G6_STUBS.items():
        with open(os.path.join(stubs, name), "w") as f:
            f.write("#!/bin/sh\n" + body + "\n")
        os.chmod(os.path.join(stubs, name), 0o755)
    env = dict(os.environ, PATH=stubs + ":/usr/bin:/bin")
    p = subprocess.run(["/bin/sh", "-c", snippet, "tns-snippet"] + args, env=env,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    sys.stdout.write(p.stdout.decode())
    return p.returncode


def main():
    log(None)
    table = {"systemctl": systemctl, "ss": ss, "sshd": sshd, "ssh-keygen": ssh_keygen, "getent": getent,
             "useradd": useradd, "usermod": usermod, "userdel": userdel, "id": fake_id, "ip": ip,
             "journalctl": lambda: 0, "systemd-analyze": systemd_analyze, "ackbird-tns-mock": tns}
    return table[NAME]()


if __name__ == "__main__":
    sys.exit(main())

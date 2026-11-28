# relay-wait-serve.py (macOS): the wait program behind the forced command.
#
# Started by relay-wait-serve (the sh launcher) INSIDE Seatbelt:
#   env -i HOME=<home> PATH=/usr/bin:/bin LANG=C sandbox-exec -f <profile> \
#       <python3> -I -S -B <payload>/relay-wait-serve.py
# It takes one of SLOTS flock slots (fcntl on a read-only fd: macOS has no
# flock(1)) and then runs ackbird's wait IN THIS PROCESS, so the protocol is
# exactly spec/wait-protocol.md: the request comes from stdin only. The relay
# root comes from serve.conf next to this file (written by the installer),
# never from the request, the arguments or the environment.
#
# Exit codes: wait's own (0 ok, 2 bad request); 75 busy: at least one slot
# opened and every opened slot was contended (EWOULDBLOCK/EACCES on LOCK_NB);
# 70 broken: no slot could be opened, a slot failed for any other reason, or
# serve.conf is unusable. The watcher classifies both as transport failures.
#
# Python 3.9 stdlib only (the macOS Command Line Tools python is 3.9).
import errno
import fcntl
import os
import re
import sys

D = os.path.dirname(os.path.abspath(__file__))
SAFE = re.compile(r"^/[A-Za-z0-9._/-]+\Z")


def die(code, msg):
    sys.stderr.write("ackbird-wait: %s\n" % msg)
    sys.exit(code)


def conf():
    vals = {}
    try:
        with open(os.path.join(D, "serve.conf"), encoding="utf-8") as f:
            for line in f:
                k, sep, v = line.rstrip("\n").partition("=")
                if sep and k not in vals:
                    vals[k] = v
    except OSError:
        die(70, "config unusable")
    root, slots = vals.get("ROOT", ""), vals.get("SLOTS", "")
    if not SAFE.match(root) or ".." in root.split("/") or not re.match(r"^[1-9][0-9]?\Z", slots):
        die(70, "config unusable")
    return root, int(slots)


CONTENDED = (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES)


def main():
    root, n = conf()
    opened = contended = 0
    for s in range(1, n + 1):
        try:
            fd = os.open(os.path.join(D, "slots", str(s)), os.O_RDONLY)
        except OSError:
            continue                    # unopenable slot: skip it
        opened += 1
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            os.close(fd)
            if e.errno in CONTENDED:
                contended += 1          # in use by another session
            continue                    # any other error: this slot is broken, not busy
        sys.path.insert(0, D)           # the payload's own copy of the ackbird package
        from ackbird import wait        # noqa: E402  (after the slot is held)
        sys.exit(wait.main(["--root", root]))   # the slot fd stays held until exit
    # 75 only when at least one slot opened and every opened slot was contended;
    # no slot opened, or any non-contention failure among them, is a broken install
    if opened == 0:
        die(70, "slots unavailable")
    if contended != opened:
        die(70, "slots unavailable (%d of %d opened slots failed for a reason other than contention)"
            % (opened - contended, opened))
    die(75, "busy")


if __name__ == "__main__":
    main()

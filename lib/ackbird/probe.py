"""One long-poll / one-shot probe to a sender machine through its
restricted ssh key (spec/wait-protocol.md). Shared by the watcher (every
run), reconcile C1 and the watchdog (one-shot probes)."""
import json
import os
import subprocess
import time


def ssh_argv(mcfg):
    """[ssh_command, -o BatchMode=yes, -o StrictHostKeyChecking=yes, (-F cfg), alias].
    ssh_command is a single program path (config.py rejects arguments) and
    the hardening options come first: OpenSSH keeps the first value it sees,
    so neither the command nor an ssh config file can turn BatchMode off or
    make the client accept an unknown host key. No remote command is sent:
    the forced command on the sender runs `ackbird wait`."""
    argv = [mcfg["ssh_command"], "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes"]
    if mcfg.get("ssh_config"):
        argv += ["-F", os.path.expanduser(mcfg["ssh_config"])]
    return argv + [mcfg["ssh_alias"]]


def classify(rc, stderr):
    """SSH/transport failure class (ported unchanged from the live watcher)."""
    low = (stderr or "").lower()
    if "host key verification failed" in low or "remote host identification has changed" in low \
            or "host key for" in low or "no ed25519 host key is known" in low:
        return "hostkey"
    if "permission denied" in low or "too many authentication failures" in low:
        return "auth"
    if "connection refused" in low:
        return "refused"
    if "timed out" in low or "timeout" in low:
        return "timeout"
    if "proxy" in low or "connect" in low or "kex_exchange_identification" in low \
            or "connection closed" in low or rc == 255:
        return "proxy"
    if rc == 2:
        return "protocol"
    return "no_end" if rc == 0 else "other"


def request(watches, timeout_s, poll_ms=500, coalesce_ms=1000, max_events=20):
    """watches: [(relay_id, exclude_ids)] -> the wait request object."""
    return {"timeout_s": timeout_s, "poll_ms": poll_ms, "coalesce_ms": coalesce_ms,
            "max_events": max_events,
            "watches": [{"relay_id": rid, "exclude": sorted(exc)} for rid, exc in watches]}


def run(mcfg, req, cap_s):
    """Run one wait call. Returns (err_class or None, lines, stderr, elapsed_ms).
    A response without exactly one end line is a transport failure."""
    err_class, lines, stderr = None, [], ""
    t0 = time.time()
    try:
        r = subprocess.run(ssh_argv(mcfg), input=json.dumps(req).encode("utf-8"),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=cap_s)
        stderr = r.stderr.decode("utf-8", "replace")
        for raw in r.stdout.decode("utf-8", "replace").splitlines():
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            if isinstance(obj, dict):
                lines.append(obj)
        ends = [x for x in lines if x.get("type") == "end"]
        if r.returncode != 0 or len(ends) != 1:
            err_class = classify(r.returncode, stderr)
    except subprocess.TimeoutExpired:
        err_class = "timeout"
    except (OSError, ValueError) as e:
        err_class, stderr = "other", "cannot run ssh: %s" % (getattr(e, "strerror", None) or e)
    return err_class, lines, stderr, int((time.time() - t0) * 1000)


def one_shot(mcfg, watches):
    """A short probe (watchdog, reconcile C1): at most 5 s of hold."""
    timeout_s = min(5, mcfg["wait_timeout_s"])
    return run(mcfg, request(watches, timeout_s), max(timeout_s + 10, min(mcfg["ssh_cap_s"], 60)))

"""ackbird relay: the coordinator-owned relay manifest and watch registration.

Usage:
  ackbird relay open <relay_id> --machine M --owner O --run RUN_ID:AGENT [--run ...]
                     [--mode shadow|live] [--expires +2h|+90m|+1d|<ISO 8601>]
                     [--ssh-alias ALIAS]
      -> OPENED | EXISTS (exit 0) | CONFLICT (exit 1)
  ackbird relay close <relay_id>
      -> CLOSING <until> | CLOSED (exit 0) | PENDING <n> | NO_RELAY (exit 1)
  ackbird relay list            one JSON object per relay, sorted by relay_id

Files (all under $ACKBIRD_STATE_DIR):
  relays/<rid>.json   the manifest: relay_id, machine, ssh_alias, owner,
                      runs[{run_id, agent}], expires_at, mode, opened_at
                      [, closed_at]
  watches/<rid>.json  what the watcher reads: a copy of the manifest

This module is the only writer of both. Agents never write them, and nothing
here reads an envelope's claims: verify_envelope() checks an envelope
against the manifest, never the other way round.

open writes the manifest first (exclusive create), then the watch (atomic
replace), under the state lock. A crash between the two leaves a manifest
without a watch; re-running the same open heals it (EXISTS). close refuses
while any pending record of the relay exists. The first close records
closed_at; the watcher keeps polling for CLOSE_GRACE_S (10 min) after it, so
late events are still discovered; a close after the grace removes the watch.
"""
import datetime
import fcntl
import json
import os
import re
import sys

from ackbird.envelope import MACHINE_RE, RELAY_ID_RE, TOKEN_RE, anchored
from ackbird.state import default_state_dir, write_excl, write_replace

PROG = "ackbird relay"
MODES = ("shadow", "live")
CLOSE_GRACE_S = 600
DEFAULT_EXPIRES = "+2h"
ALIAS_RE = anchored(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
OWNER_RE = TOKEN_RE
REL_RE = re.compile(r"^\+([1-9][0-9]{0,4})([mhd])\Z")
IDENTITY_KEYS = ("relay_id", "machine", "ssh_alias", "owner", "runs", "mode")


class Usage(Exception):
    pass


def now_utc():
    return datetime.datetime.now(datetime.timezone.utc)


def iso(dt):
    return dt.astimezone(datetime.timezone.utc).isoformat()


def parse_ts(s):
    """ISO 8601 with an explicit offset (Z accepted) -> aware datetime, else None."""
    if not isinstance(s, str):
        return None
    t = s[:-1] + "+00:00" if s.endswith("Z") else s
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else None


def parse_expires(s, now):
    m = REL_RE.match(s)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        units = {"m": "minutes", "h": "hours", "d": "days"}
        return now + datetime.timedelta(**{units[unit]: n})
    dt = parse_ts(s)
    if dt is None:
        raise Usage("--expires must be +<n>m|h|d or ISO 8601 with an offset: %r" % (s,))
    return dt


class Paths(object):
    def __init__(self, state_dir):
        self.state = state_dir
        self.relays = os.path.join(state_dir, "relays")
        self.watches = os.path.join(state_dir, "watches")
        self.pending = os.path.join(state_dir, "pending")
        self.lock = os.path.join(state_dir, ".lock")

    def manifest(self, rid):
        return os.path.join(self.relays, rid + ".json")

    def watch(self, rid):
        return os.path.join(self.watches, rid + ".json")


class locked(object):
    """The same exclusive lock as `ackbird state`, so close's pending check
    cannot race a register."""

    def __init__(self, paths):
        self.p = paths

    def __enter__(self):
        os.makedirs(self.p.state, mode=0o700, exist_ok=True)
        self.f = open(self.p.lock, "a")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *a):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def pending_for(paths, rid):
    if not os.path.isdir(paths.pending):
        return []
    return sorted(n[:-5] for n in os.listdir(paths.pending)
                  if n.endswith(".json") and n.startswith(rid + "."))


def status(man, now):
    closed = parse_ts(man.get("closed_at"))
    if closed is not None:
        return "closing" if now < closed + datetime.timedelta(seconds=CLOSE_GRACE_S) else "closed"
    exp = parse_ts(man.get("expires_at"))
    if exp is None or exp <= now:
        return "expired"
    return "open"


def verify_envelope(man, env):
    """Check an envelope against its manifest. Returns a list of
    {name, ok, detail}. Only manifest values are trusted; the envelope's
    owner_chat_id is not consulted."""
    runs = {r["run_id"]: r["agent"] for r in man.get("runs", [])}
    checks = []

    def check(name, ok, detail=""):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    check("relay_id", env.get("relay_id") == man.get("relay_id"),
          "envelope %r, manifest %r" % (env.get("relay_id"), man.get("relay_id")))
    check("machine", env.get("machine") == man.get("machine"),
          "envelope %r, manifest %r" % (env.get("machine"), man.get("machine")))
    rid = env.get("run_id")
    check("run_id", rid in runs, "envelope %r, manifest runs %s" % (rid, sorted(runs)))
    check("agent", rid in runs and env.get("agent") == runs[rid],
          "envelope %r, manifest %r" % (env.get("agent"), runs.get(rid)))
    return checks


# ---- commands ----------------------------------------------------------------------

def parse_run(spec):
    if ":" not in spec:
        raise Usage("--run must be RUN_ID:AGENT, got %r" % (spec,))
    run_id, agent = spec.split(":", 1)
    if not TOKEN_RE.match(run_id) or not TOKEN_RE.match(agent):
        raise Usage("--run parts must match %s: %r" % (TOKEN_RE.pattern, spec))
    return {"run_id": run_id, "agent": agent}


def ssh_alias_from_config(machine):
    from ackbird import config as cfgmod
    try:
        cfg = cfgmod.load()
    except cfgmod.ConfigError as e:
        raise Usage("no --ssh-alias given and the config is unusable: %s" % e)
    m = cfg["machines"].get(machine)
    if not m:
        raise Usage("no --ssh-alias given and machine %r is not in %s" % (machine, cfg["path"]))
    return m["ssh_alias"]


def cmd_open(paths, args):
    if not args or args[0].startswith("-"):
        raise Usage("open needs a relay_id")
    rid = args.pop(0)
    if not RELAY_ID_RE.match(rid):
        raise Usage("invalid relay_id: %r" % (rid,))
    machine = owner = alias = None
    mode, expires = "shadow", DEFAULT_EXPIRES
    runs = []
    while args:
        a = args.pop(0)
        if a not in ("--machine", "--owner", "--run", "--mode", "--expires", "--ssh-alias"):
            raise Usage("unknown option %r" % (a,))
        if not args:
            raise Usage("%s needs a value" % a)
        v = args.pop(0)
        if a == "--machine":
            machine = v
        elif a == "--owner":
            owner = v
        elif a == "--run":
            runs.append(parse_run(v))
        elif a == "--mode":
            mode = v
        elif a == "--expires":
            expires = v
        else:
            alias = v
    if machine is None or not MACHINE_RE.match(machine):
        raise Usage("--machine is required and must match ^[a-z0-9-]+$")
    if owner is None or not OWNER_RE.match(owner):
        raise Usage("--owner is required and must match %s" % TOKEN_RE.pattern)
    if not runs:
        raise Usage("at least one --run RUN_ID:AGENT is required")
    if len({r["run_id"] for r in runs}) != len(runs):
        raise Usage("duplicate run_id in --run")
    if mode not in MODES:
        raise Usage("--mode must be shadow|live")
    if alias is None:
        alias = ssh_alias_from_config(machine)
    if not ALIAS_RE.match(alias):
        raise Usage("invalid ssh alias: %r" % (alias,))
    now = now_utc()
    exp = parse_expires(expires, now)
    if exp <= now:
        raise Usage("--expires is in the past")
    man = {"relay_id": rid, "machine": machine, "ssh_alias": alias, "owner": owner,
           "runs": sorted(runs, key=lambda r: r["run_id"]), "mode": mode,
           "expires_at": iso(exp), "opened_at": iso(now)}
    with locked(paths):
        for d in (paths.relays, paths.watches):
            os.makedirs(d, mode=0o700, exist_ok=True)
        if write_excl(paths.manifest(rid), man):
            write_replace(paths.watch(rid), man)
            print("OPENED")
            return 0
        cur = read_json(paths.manifest(rid))
        if cur.get("closed_at") or any(cur.get(k) != man.get(k) for k in IDENTITY_KEYS):
            print("CONFLICT")
            return 1
        if not os.path.exists(paths.watch(rid)):
            write_replace(paths.watch(rid), cur)  # heal a crash between the two writes
        print("EXISTS")
        return 0


def cmd_close(paths, args):
    if len(args) != 1:
        raise Usage("close takes exactly one relay_id")
    rid = args[0]
    if not RELAY_ID_RE.match(rid):
        raise Usage("invalid relay_id: %r" % (rid,))
    with locked(paths):
        mp = paths.manifest(rid)
        if not os.path.exists(mp):
            print("NO_RELAY")
            return 1
        pend = pending_for(paths, rid)
        if pend:
            print("PENDING %d" % len(pend))
            return 1
        man = read_json(mp)
        now = now_utc()
        closed = parse_ts(man.get("closed_at"))
        if closed is None:
            man["closed_at"] = iso(now)
            write_replace(mp, man)
            if os.path.exists(paths.watch(rid)):
                write_replace(paths.watch(rid), man)
            closed = now
        until = closed + datetime.timedelta(seconds=CLOSE_GRACE_S)
        if now < until:
            print("CLOSING %s" % iso(until))
            return 0
        if os.path.exists(paths.watch(rid)):
            os.unlink(paths.watch(rid))
        print("CLOSED")
        return 0


def cmd_list(paths, args):
    if args:
        raise Usage("list takes no arguments")
    now = now_utc()
    if not os.path.isdir(paths.relays):
        return 0
    for name in sorted(os.listdir(paths.relays)):
        if not name.endswith(".json") or not RELAY_ID_RE.match(name[:-5]):
            continue
        try:
            man = read_json(os.path.join(paths.relays, name))
        except (OSError, ValueError):
            print(json.dumps({"relay_id": name[:-5], "status": "unreadable"}, sort_keys=True))
            continue
        rid = name[:-5]
        print(json.dumps({"relay_id": rid, "machine": man.get("machine"), "owner": man.get("owner"),
                          "mode": man.get("mode"), "expires_at": man.get("expires_at"),
                          "closed_at": man.get("closed_at"), "status": status(man, now),
                          "watch": os.path.exists(paths.watch(rid)),
                          "pending": len(pending_for(paths, rid))},
                         ensure_ascii=False, sort_keys=True))
    return 0


COMMANDS = {"open": cmd_open, "close": cmd_close, "list": cmd_list}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("-h", "--help"):
        sys.stdout.write(__doc__.split("\n\n")[1] + "\n")
        return 0
    if not argv or argv[0] not in COMMANDS:
        sys.stderr.write("%s: unknown subcommand: %r (open|close|list)\n"
                         % (PROG, argv[0] if argv else ""))
        return 2
    paths = Paths(default_state_dir())
    try:
        return COMMANDS[argv[0]](paths, argv[1:])
    except Usage as e:
        sys.stderr.write("%s: %s\n" % (PROG, e))
        return 2


if __name__ == "__main__":
    sys.exit(main())

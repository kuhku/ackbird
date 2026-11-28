"""Fixtures for the reconcile suites: the live sandbox scenarios, rebuilt on
ackbird's state layout (manifests instead of the private ledger file,
a secondary-route listing instead of a private mailbox). Synthetic only."""
import datetime
import json
import os
import shutil

from helpers import run

NOW = datetime.datetime(2099, 1, 1, 12, 0, tzinfo=datetime.timezone.utc)
NOW_ISO = NOW.isoformat()
R = "20990101-plant-01"


def at(**kw):
    return (NOW + datetime.timedelta(**kw)).isoformat()


def eid(rid, n, h):
    return "%s.sender-a.%d.%s" % (rid, n, h)


def wj(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        if isinstance(obj, str):
            f.write(obj)
        else:
            json.dump(obj, f)


def manifest(rid, opened, mode="live", **kw):
    m = {"relay_id": rid, "machine": "sender-a", "ssh_alias": "ackbird-sender-a", "owner": "coordinator",
         "runs": [{"run_id": "demo-run-01", "agent": "agent-a"}], "mode": mode,
         "expires_at": at(hours=3), "opened_at": opened}
    m.update(kw)
    return m


def pending(e, discovered, claimed=None):
    return {"event_id": e, "relay_id": e.split(".")[0], "source": "outbox", "discovered_at": discovered,
            "claimed_at": claimed, "state": "claimed" if claimed else "woken",
            "wakes": [{"at": discovered}], "payload_sha256": "0" * 64}


def build_state(d, watches=(), pendings=(), processed=(), relays=(), partial_tail=False, extra=()):
    if os.path.exists(d):
        shutil.rmtree(d)
    for s in ("pending", "watches", "inbox", "incidents", "logs", "quarantine", "relays"):
        os.makedirs(os.path.join(d, s))
    open(os.path.join(d, ".lock"), "w").close()
    for rid, w in watches:
        wj(os.path.join(d, "watches", rid + ".json"), w)
    for name, m in relays:
        wj(os.path.join(d, "relays", name), m)
    for e, p in pendings:
        wj(os.path.join(d, "pending", e + ".json"), p)
    for rel, content in extra:
        wj(os.path.join(d, rel), content)
    with open(os.path.join(d, "processed.jsonl"), "w") as f:
        for e, when in processed:
            f.write(json.dumps({"event_id": e, "payload_sha256": "0" * 64, "run_id": "demo-run-01",
                                "via": "outbox", "processed_at": when}) + "\n")
        if partial_tail:
            f.write('{"event_id": "20990101-half')


WITH_COPY = [eid(R, 1, "aaaa01"), eid(R, 2, "aaaa02"), eid(R, 3, "aaaa03")]
NO_COPY = [eid(R, 4, "bbbb04"), eid(R, 5, "bbbb05")]
RECENT_NO_COPY = eid(R, 6, "cccc06")             # processed 10 min ago: grace, not judged
OLD_NO_COPY = eid("20990101-old-01", 1, "dddd01")  # 9 days ago: outside the window

# L1 manifests (the live suite's ledger blocks, as manifests)
L1_RELAYS = [
    ("20990101-old-open-01.json", manifest("20990101-old-open-01", at(days=-20))),           # flagged
    ("20981201-noopened-01.json", manifest("20981201-noopened-01", None)),                   # flagged via relay-id date
    ("20990101-old-closed-01.json", manifest("20990101-old-closed-01", at(days=-30),
                                            closed_at=at(days=-29))),                       # closed: not flagged
    ("20990101-recent-01.json", manifest("20990101-recent-01", at(days=-2))),                # not flagged
    ("20990101-exact-14-01.json", manifest("20990101-exact-14-01", at(days=-14))),           # exactly 14 d: not flagged
    ("20990101-broken-man-01.json", "{not json"),                                            # unreadable: listed
    (".tmp-20990101-half-01.json", "{partial"),                                              # writer temp: ignored
    ("README.json.txt", "not a manifest"),                                                   # not *.json: ignored
]


def scenario_a(d):
    build_state(
        d,
        watches=[("20990101-expired-watch-01", {"relay_id": "20990101-expired-watch-01", "mode": "live",
                                                "expires_at": at(hours=-2)}),
                 ("20990101-active-watch-01", {"relay_id": "20990101-active-watch-01", "mode": "live",
                                               "expires_at": at(hours=3)}),
                 ("20990101-broken-watch-01", "{not json")],
        relays=L1_RELAYS + [("20990101-expired-watch-01.json",
                             manifest("20990101-expired-watch-01", at(days=-1), expires_at=at(hours=-2)))],
        pendings=[(eid(R, 7, "eeee07"), pending(eid(R, 7, "eeee07"), at(minutes=-90))),
                  (eid(R, 8, "eeee08"), pending(eid(R, 8, "eeee08"), at(minutes=-30))),
                  (eid(R, 9, "eeee09"), pending(eid(R, 9, "eeee09"), at(minutes=-61))),
                  (eid(R, 10, "eeee10"), pending(eid(R, 10, "eeee10"), at(minutes=-59))),
                  (eid(R, 11, "ffff11"), pending(eid(R, 11, "ffff11"), at(minutes=-70), at(minutes=-50))),
                  (eid(R, 12, "ffff12"), pending(eid(R, 12, "ffff12"), at(minutes=-70), at(minutes=-30))),
                  (eid(R, 13, "ffff13"), pending(eid(R, 13, "ffff13"), at(minutes=-70), at(minutes=-41)))],
        processed=[(e, at(hours=-5)) for e in WITH_COPY + NO_COPY]
        + [(RECENT_NO_COPY, at(minutes=-10)), (OLD_NO_COPY, at(days=-9))],
        partial_tail=True)


def scenario_b(d, with_l1=True):
    """One missing copy only (INFO, no finding); L1 manifests -> log-only."""
    build_state(d, processed=[(e, at(hours=-5)) for e in WITH_COPY + NO_COPY[:1]],
                relays=L1_RELAYS if with_l1 else ())


def copies_fixture(path):
    wj(path, {"data": [{"event_id": e, "received_at": at(hours=-5)} for e in WITH_COPY]
              + [{"note": "unrelated entry"}, {"event_id": "not-an-event-id"}]})


def reconcile(state, env=None, cfg=None):
    e = {"ACKBIRD_STATE_DIR": state, "ACKBIRD_NOW": NOW_ISO,
         "ACKBIRD_CONFIG": cfg or os.path.join(state, "..", "no-config.toml")}
    e.update(env or {})
    rc, out, err = run(["reconcile"], env_extra=e)
    return rc, out, err


def lines(out, prefix):
    return [l for l in out.splitlines() if l.startswith(prefix)]


def summary_line(out):
    s = [l for l in out.splitlines() if l.startswith("reconcile ")]
    return s[-1] if s else ""


def summary_json(out):
    return json.loads(out.splitlines()[-1])

# ackbird: the concept

## 1. The problem: agents finish and nobody notices

You delegate work to coding agents running on other machines: a build box, a
laptop, a VM. Each one works for minutes or hours, then stops: done, blocked
on a question, waiting for a decision, or failed. The hard part is not the
work. It is **noticing** that it stopped.

The usual answers each fail in their own way:
- **Watching terminals** does not scale past one or two agents, and nobody
  watches at 3 a.m.
- **Mail or chat notifications sent by the agent** depend on the agent
  remembering, on credentials living on every sender, and on a delivery path
  that can drop a message without anyone knowing.
- **Polling with a full SSH login** works, but it means the coordinator
  holds a key that can do anything on every sender, all day long.

ackbird's answer is a small protocol plus the tools around it: the agent
writes its notice to disk first, the coordinator long-polls for it through a
key that can only read, and the notice is tracked until a human-side worker
acknowledges it.

## 2. The design

### 2.1 Write-ahead outbox

The agent (through `ackbird emit`, or its skill) writes one JSON envelope,
`relay-event/v2`, into `<relay root>/<relay_id>/outbox/` on its own machine
**before** anything else happens. The outbox is the record. Every other
route is an optimisation or a backstop. If the network is down, the
coordinator is off, or the mail copy is lost, the envelope is still there,
and the next poll finds it.

The envelope carries ids (relay, run, agent, machine), a kind (`completed`,
`blocked`, `decision`, `error`), a short summary and optionally the location
and hash of a report. Everything in it is untrusted agent text
(docs/protocol.md §3).

### 2.2 Restricted long-poll

The coordinator runs `ackbird watch`. Each run opens one SSH session to the
sender and sends one request: "these relays, excluding the events I already
have". On the sender, the key's forced command runs `ackbird wait`, which
answers as soon as a new envelope appears or after a timeout (25 s by
default). There is no remote shell, and the wait program never writes.

The **boundary** confines that key (docs/security-model.md):
- **Linux:** a second, dedicated sshd for one system user, in a read-only
  systemd mount namespace with no egress.
- **macOS:** a forced command plus a Seatbelt profile that can read only the
  outbox contents.

### 2.3 Claim/ack

A discovered envelope becomes a **pending** record in the coordinator's
state dir and is copied to its inbox. The watcher then owes a **wake**. The
wake adapter tells a worker, which:
1. claims the event (`ackbird state claim`);
2. checks it against the coordinator's own manifest (`ackbird verify`);
3. acts (tells the human);
4. acknowledges it (`ackbird state ack`).

Only the ack completes an event. A successful wake does not.

### 2.4 Dedup

An event's identity is its `event_id` plus the hash of its payload. The same
event arriving twice (by re-poll, a second route or a retry) is recognised
and absorbed. The same id with a different payload is a **conflict**: it is
quarantined and becomes an incident, never silently merged. Every consumer
step is idempotent, because delivery is at-least-once.

### 2.5 Escalation

While an event is unacknowledged, the watcher keeps going:
- **Unclaimed:** it re-wakes at +3 and +10 minutes.
- **Claimed but never acked:** it sends one resume wake after 20 minutes.
- **After that:** it escalates with an incident.

Incidents go out through the same wake adapter. Separately, the daily
`ackbird reconcile` reports them again through a different channel until a
human runs `ackbird incident ack`. So a broken wake adapter is still
noticed.

## 3. What ackbird is not

- **Not a queue.** It carries notices about work, not the work. Envelopes are
  small (at most 16 KiB) and the outbox is capped per relay. Payloads such as
  reports stay where the agent wrote them.
- **Not exactly-once.** Delivery is at-least-once by design. You may be woken
  twice for one event, and the worker contract (claim, verify, check your own
  history, ack) makes that harmless. What ackbird guarantees is that an
  event is not silently lost while a watcher or the daily reconcile is
  running.
- **Not a monitoring system.** It does not watch processes, CPU or logs, and
  it does not notice an agent that hangs silently. The per-relay watchdog
  only checks whether a completion arrived by the deadline you set when you
  opened the relay.
- **Not a remote-control channel.** The coordinator cannot start, stop or
  answer agents through ackbird. The polling key is read-only by
  construction.

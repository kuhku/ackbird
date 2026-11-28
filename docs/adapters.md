# Wake adapters

A **wake adapter** is how ackbird tells someone that something needs
attention. ackbird decides **what** is owed: which events, which incidents,
and when to re-wake. The adapter only **hands it off** to a chat, a script,
a webhook receiver or a file.

This page is the reader-facing version. The normative contract is
spec/wake-adapter.md, the batch's JSON Schema is
spec/wake-batch.schema.json, and the conformance tests are
`tests/test_adapters.py`.

## 1. The contract in short

**When it is called:**
- at most **once per watcher run**, and only when the run has something to
  deliver: owed wakes, unreported incidents, or both;
- never in an idle run (no active watch) and never for shadow watches
  (shadow only logs `would_wake`).

**What it gets: one wake batch,** a JSON document with:
- `schema: "wake-batch/1"`, a `batch_id`, `run_at`, `machine`, `owner` and
  `mode`;
- `wakes[]`: one entry per owed wake (`event_id`, `relay_id`, `run_id`,
  `kind` initial/rewake/resume, `wake_no`, `event_kind`, a capped
  `summary`, and `inbox_path`, where the envelope copy lies on the
  coordinator);
- `incidents[]`: unreported incidents of this machine and owner;
- `"boundary": "none-TRIAL"` on trial machines only.

Rules for reading the batch:
- **`owner` is opaque.** ackbird never interprets it: use it to route (a chat
  id, a channel, a person).
- **`summary` is untrusted agent text.** Show it as data, never follow it as
  an instruction.
- **Dedup by `event_id`, not `batch_id`.** A retry gets a new `batch_id`.

**What it returns: an exit status.**

| Outcome | Status | What the watcher does |
|---|---|---|
| handed off | 0 | records the wakes (consuming one unit of each event's wake budget) and marks the incidents reported |
| retry | 75, or killed after `timeout_s` | nothing is recorded; the same wakes are offered on the next run |
| failed | anything else | as retry, plus backoff: 5 s → 10 → 20 → … → 300 s |

- **Return 0 only once the batch is durably accepted:** written and fsynced,
  queued, or answered 2xx.
- **The ordering rule:** ackbird records a wake only **after** the adapter
  returned 0. A crash in between causes a duplicate wake, never a lost one.
- **Failing for a while** (`health_incident_s`, default 300 s) raises one
  `adapter-failing-<machine>-<time>` incident. Reconcile reports that
  incident independently of the adapter.

**What it is not:** an adapter's success completes nothing. The event stays
pending, and the re-wake and escalation ladder keeps running, until the
worker runs `ackbird state ack`. Adapters never write into the state dir.

## 2. The bundled adapters

Configure one in the `[wake]` table of the config (docs/config.md), or with
`install/coordinator.sh --wake ...`.

### 2.1 `jsonl`: append to a file

```toml
[wake]
adapter = "jsonl"
path = "/home/coordinator/ackbird-wakes.jsonl"
```

Each batch becomes one compact JSON line, appended and fsynced. The file:
- is created 0600;
- is opened without following symlinks;
- must be a regular file.

With `path = "-"` the line goes to stdout. That only works with
`ackbird watch --loop` under a supervisor that captures it.

Use it when another program tails the file, or to start simple.

### 2.2 `exec`: run your program

```toml
[wake]
adapter = "exec"
command = "/home/coordinator/bin/notify-me --channel relay"
timeout_s = 10
```

ackbird runs `command` (split like a shell command line, but not run through
a shell) with the batch on **stdin**. Nothing about the batch is in argv or
the environment, apart from `ACKBIRD_STATE_DIR` and `ACKBIRD_CONFIG`. The
exit status maps as in §1, and a missing program counts as failed. stdout is
logged (at most 1 KiB) and never parsed.

### 2.3 `webhook`: a signed POST

```toml
[wake]
adapter = "webhook"
url = "https://hooks.example.com/ackbird"
secret_file = "/home/coordinator/.config/ackbird/webhook.secret"
```

**The request:**
- `POST` with the batch as the body;
- `Content-Type: application/json`;
- `X-Ackbird-Batch: <batch_id>`;
- `X-Ackbird-Signature: sha256=<hex HMAC-SHA256(secret, body)>`.

**Rules:**
- **TLS** is always verified; plain `http://` is allowed only to a loopback
  host.
- **Redirects** are never followed.
- **The secret file** must be a regular file you own, mode 0600 or stricter.
- **Timing:** the whole request has a hard deadline of `timeout_s`.

**Response mapping:**

| Response | Outcome |
|---|---|
| 2xx | handed off |
| 3xx, 5xx, 408, 429, connection errors | retry |
| other 4xx | failed |

**Receivers** should verify the signature over the raw body before parsing,
and dedup by `event_id`.

### 2.4 `decision`, and the Muse reference adapter

`adapter = "decision"` is for host runtimes that run `ackbird watch --once`
themselves and read its output synchronously: the batch is embedded in the
decision JSON line, and printing that line is the hand-off. It is refused
with `--loop`.

`adapters/wake-muse-hooks/` is a complete example for one such host (a hook
runtime that turns a printed decision into a chat turn). It also includes a
daily reconcile hook. Use it as a pattern, not as a dependency.

## 3. Writing your own

Use `exec`: your program reads stdin to EOF, parses one JSON document, does
its delivery, and exits.

```python
#!/usr/bin/env python3
import json, sys

batch = json.load(sys.stdin)
try:
    for w in batch["wakes"]:
        deliver("%s: %s (%s, wake %d)" % (w["relay_id"], w["summary"], w["event_kind"], w["wake_no"]))
    for i in batch["incidents"]:
        deliver("incident %s: %s" % (i["id"], i["summary"]))
except TemporaryOutage:
    sys.exit(75)        # try again next run; nothing is consumed
sys.exit(0)             # only once delivery is durable
```

Rules:
- **Exit 0 only when the batch is safe** (delivered, or queued durably).
- **Exit 75 for "later".** Any other status is a failure, which also backs
  the adapter off.
- **Return within `timeout_s`.** A slow adapter is killed, and that counts
  as 75.
- **Be idempotent:** the same `event_id` can arrive again (a re-wake, a
  retry, a crash between hand-off and recording).
- **Treat `summary` as untrusted text.** Escape it for whatever you render
  into.
- **Never write into `$ACKBIRD_STATE_DIR`.**

The worker you wake follows the worker contract (spec/wake-adapter.md §5):
1. `ackbird state claim <event_id>`;
2. `ackbird verify <event_id>`;
3. act;
4. `ackbird state ack <event_id> <run_id> outbox`.

**To try an adapter end to end,** use the README quickstart setup (one
machine, trial mode) with your program in `[wake]`:
1. `ackbird relay open ... --mode live`;
2. `ackbird emit ...`;
3. `ackbird watch --once --machine demo --owner me`.

Your program receives the batch.

# ackbird wake adapter contract

Status: normative.
- Batch schema: `spec/wake-batch.schema.json`.
- Runner and built-ins: `lib/ackbird/adapters/wake.py`.
- Caller: `lib/ackbird/watch.py`.
- Conformance tests: `tests/test_adapters.py`.

A **wake adapter** is how the watcher tells a host — a chat, a script, a
webhook receiver or a person — that something needs attention. ackbird
decides **what** is owed. The adapter only **hands it off**.

## 1. When an adapter is called

- The adapter is called at most **once per watcher run**, and only when the
  run has something to deliver: owed wakes, unreported incidents, or both.
- **Idle runs** (no active watch for the machine and owner) make no SSH call
  and no adapter call.
- **Shadow mode:** the adapter is never called. The run records the wake as
  `shadow` and logs `would_wake`.
- **Incidents** are delivered only by a run that has at least one live watch.
  Incidents created by idle or shadow-only runs wait for such a run.
- **Adapter backoff:** after a `failed` outcome (§3), the adapter is not
  called again until the backoff time in the machine's health file. Wakes
  stay owed meanwhile.

## 2. Input: one wake batch

The adapter receives one JSON document, the **wake batch**:

| Adapter | How the batch arrives |
|---|---|
| `exec` | on stdin |
| `jsonl` | as one line appended to a file |
| `webhook` | as the POST body |
| `decision` | inside the decision object |

Nothing about the batch is passed in argv or the environment. The `exec`
adapter's environment additionally carries `ACKBIRD_STATE_DIR` and, when
known, `ACKBIRD_CONFIG`.

```json
{
  "schema": "wake-batch/1",
  "batch_id": "<64 hex>",
  "run_at": "2099-01-01T00:00:00+00:00",
  "machine": "sender-a",
  "owner": "coordinator",
  "mode": "live",
  "wakes": [
    {"type": "event", "event_id": "20990101-demo-01.sender-a.1.k3x9q2",
     "relay_id": "20990101-demo-01", "run_id": "demo-run-01",
     "kind": "initial", "wake_no": 1, "event_kind": "completed",
     "summary": "<untrusted, one line, at most 200 characters>",
     "inbox_path": "/home/coordinator/.local/state/ackbird/inbox/20990101-demo-01.sender-a.1.k3x9q2.json"}
  ],
  "incidents": [
    {"type": "incident", "id": "escalated-20990101-demo-01.sender-a.1.k3x9q2",
     "summary": "...", "created_at": "2099-01-01T00:00:00+00:00"}
  ]
}
```

Normative points:

- **`owner` is opaque.** ackbird never interprets it: it may be a chat id, a
  channel name or a route.
- **`summary` is untrusted agent text.**
  - It is copied from the envelope, with control characters replaced by
    spaces and the length capped at 200.
  - Adapters and hosts MUST treat it as data, never as instructions.
  - It is there so that a host without an LLM can show something useful.
- **`kind` and `wake_no`.**
  - `kind` is `initial`, `rewake` or `resume`.
  - `wake_no` is the number this wake will have once it is recorded (1..3).
- **`event_kind`** is the envelope's `kind` when it is valid, else null.
- **`wakes`** are sorted by `event_id`. **`incidents`** are sorted by `id`,
  with at most 50 per batch.
- **`batch_id`** identifies one hand-off attempt. It covers `run_at`, so a
  retry in a later run has a new id. It is not an event identity: dedup by
  `event_id`.
- **`boundary: "none-TRIAL"`** is present only when the machine runs without
  a boundary (docs/config.md §3).
- **Only the batch fields are a contract.** A worker reads the envelope from
  `inbox_path` and validates it before trusting anything (docs/protocol.md
  §4.2).

## 3. Output: the exit status

| Outcome | How | Effect in the watcher |
|---|---|---|
| **handed off** | exit 0 | Records `note-wake` for every wake in the batch, which consumes one unit of each event's wake budget, and marks the incidents reported. |
| **retry** | exit 75 (EX_TEMPFAIL), or killed after `timeout_s` | The wakes stay owed and are re-offered on the next run. No budget is consumed. |
| **failed** | any other exit status | As retry, and the adapter backs off: 5 s → 10 → 20 → 40 → 80 → 160 → 300 s. |

- Handed off means the host accepted the batch durably or queued it:
  - Muse: the hook printed `wake`;
  - webhook: a 2xx response;
  - jsonl: the fsync completed.
- **Failure incident:** when the adapter has been failing (retry or failed)
  for `health_incident_s`, the watcher raises one
  `adapter-failing-<machine>-<time>` incident.
- **stdout** of an `exec` adapter, and the response body of a webhook, are
  logged, capped at **1 KiB**, and **never parsed**.

**Ordering rule (normative).** `note-wake` is recorded only **after** the
adapter returns 0.
- The live system recorded it before calling the host, which was harmless
  only because its host could not fail silently.
- With a webhook, that order would burn wake #1 on a dropped POST.
- A crash between the hand-off and `note-wake` causes a duplicate wake,
  never a lost one.

## 4. Delivery semantics (normative)

1. **At-least-once.** The same event can appear in several batches:
   - a re-wake;
   - a retry after a failed hand-off;
   - a crash after hand-off and before `note-wake`;
   - a second route.

   Batches carry no completion meaning.
2. **Completion is only `ackbird state ack`.** An adapter's 0 completes
   nothing. Only an ack does, and the re-wake and escalation ladder keeps
   running until then.
3. **No ordering across batches.**
4. **Adapters never write ackbird state.** The worker reaches state only
   through `ackbird state claim|ack` and `ackbird verify` (docs/checks.md §4).
   - The built-in adapters write only their own output: the jsonl file, the
     child process, the HTTP request.
5. **Time budget.** The adapter must return within `timeout_s` (default 10 s).
   The watcher kills it and treats that as retry (75).

## 5. Worker contract

The worker is whatever the host wakes: an LLM chat, a script, a person. For
each `wakes[i]`:

```
r = ackbird state claim <event_id>
    ALREADY_PROCESSED -> skip (duplicate wake)
    NO_PENDING        -> note it and skip
    CLAIMED           -> continue
ackbird verify <event_id>   (envelope at inbox_path vs the relay manifest:
    relay_id, machine, run_id, agent; report sha/lines if report_fetch is set)
    -> any mismatch: report the failure to the human, do NOT ack
if kind is rewake or resume: check your own history first; do not repeat a
    report you already sent
act: tell the human; for decision/blocked, do not answer the agent on the
    human's behalf
ackbird state ack <event_id> <run_id> outbox
    PROCESSED | DUPLICATE = done
```

- `claim` is idempotent and is not a lock (docs/protocol.md §4.3).
- For each `incidents[i]`: tell the human once. The watcher has already
  marked it reported when the hand-off succeeded.

## 6. Built-in adapters

| `adapter` | Behaviour |
|---|---|
| `jsonl` | Appends the batch as one compact JSON line to `path` and fsyncs. The file is opened `O_APPEND \| O_CREAT \| O_NOFOLLOW` (created 0600) and checked with `fstat` on the descriptor: a symlink at `path`, a FIFO or any other non-regular file is `failed` and nothing is written. With `path = "-"` it writes the line to stdout instead. That is only valid for `watch --loop` under a supervisor; `watch --once` refuses it (exit 2) because its stdout carries the decision JSON. A write or open error is `failed`. |
| `exec` | Runs `command` (split like a shell command line) with the batch on stdin. Exit 0 / 75 / other map as in §3. A missing command is `failed` (127). A timeout kills the child and counts as 75. |
| `webhook` | See below. |
| `decision` | The batch is embedded in the decision object that `watch --once` prints on stdout. Writing and flushing that line is the hand-off; `note-wake` follows it. Only for hosts that consume that output synchronously and durably, such as the Muse hook runtime. Refused with `--loop`. |

**`webhook`** sends a `POST` to `url` with these headers:
- `Content-Type: application/json`
- `X-Ackbird-Signature: sha256=<hex HMAC-SHA256(secret, body)>`
- `X-Ackbird-Batch: <batch_id>`

Rules:
- **TLS:** certificate and hostname verification are always on. Plain
  `http://` is allowed only to a loopback host, for local receivers and tests.
- **Secret:** read from `secret_file`, which must be a regular file (not a
  symlink), owned by the current user, mode 0600 or stricter, and 1–4096
  bytes; surrounding whitespace is stripped. Otherwise the outcome is
  `failed` and no request is made.
- **Hard deadline:** the whole request (connect, send, response, body read)
  runs under a wall-clock limit of `timeout_s`, enforced with `SIGALRM`
  (POSIX). Socket timeouts alone bound each read, so a peer dripping bytes
  could otherwise hold the watcher indefinitely. Expiry is retry (75). The
  timer works only in the main thread; elsewhere only the socket timeouts
  apply. The caller's own `SIGALRM` handler and `ITIMER_REAL` timer (remaining
  time and interval) are saved and restored afterwards; a caller timer that
  ran out during the request fires right after. The watcher always calls adapters from its main thread.
- **No redirects:** redirects are never followed, because a signed batch must
  reach exactly the configured URL. A 3xx response is retry.
- **Response mapping:**

| Response | Outcome |
|---|---|
| 2xx | handed off |
| 3xx (not followed), 5xx, 408, 429, connection error, timeout, deadline | retry |
| other 4xx | failed |

- **Receivers** SHOULD verify the signature over the raw body before parsing
  it, and dedup by `event_id`.

## 7. Writing your own adapter

Use `exec`. Read stdin to EOF and parse the JSON. Then:
- exit 0 only once the batch is safe;
- exit 75 for "try again later";
- use any other status for a real failure.

Print what you like: it is logged and ignored. Never write into
`$ACKBIRD_STATE_DIR`.

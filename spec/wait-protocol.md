# ackbird wait protocol (request/response JSONL)

Status: normative. Implementation: `lib/ackbird/wait.py` (`ackbird wait`).
This is the protocol of the live `relay-wait` v2 program, with two
differences: the root directory is a command-line option, and an oversized
file is reported as `too_large` (see the change note below).

**Change note (build 2, F-D).** The live program checked the 256 KiB cap
only after comparing the bytes read with the file size. A file over the cap
is read only up to the cap + 1, so that comparison always failed and the file
was skipped silently on every poll; `too_large` appeared only for a file of
exactly 262145 bytes. ackbird checks the stable `fstat` size against the cap
first, so every oversized outbox file now produces one `too_large` bad line
per call. Callers that treat `bad` as an incident (the ackbird watcher does)
now see these files instead of never hearing about them.

## 1. Role

`ackbird wait` runs on the **sender** machine. The coordinator reaches it over
a restricted SSH key whose forced command starts it, or runs it as a local
subprocess in local mode. It is a long-poll over one or more outboxes:

- It is stateless. Nothing survives between calls.
- It is read-only. It never creates, changes or deletes a file.
- It builds every path from validated ids. A request cannot name a path.

## 2. Invocation

```
ackbird wait [--root DIR]
```

- `--root` is the relay root. The default is `~/relay`. Outbox paths are always
  `<root>/<relay_id>/outbox/<event_id>.json`.
- The root comes only from the command line, which the installer fixes in the
  forced-command wrapper. It is never read from the request, and the
  `SSH_ORIGINAL_COMMAND` of the client is ignored.
- The request is read from **stdin**. The response is written to **stdout**.
- Exit status: `0` after an `end` line, `2` on invalid arguments or input.

## 3. Request

One JSON object, at most 1 MiB, UTF-8.

| Key | Type | Range | Default | Meaning |
|---|---|---|---|---|
| `timeout_s` | integer | 1..60 | 25 | hold time if nothing arrives |
| `poll_ms` | integer | 100..5000 | 500 | interval between directory scans |
| `coalesce_ms` | integer | 0..10000 | 1000 | after the first event, keep collecting for this long |
| `max_events` | integer | 1..100 | 20 | stop after this many `event` lines |
| `watches` | array | 1..50 entries | required | the outboxes to watch |

Each watch is an object:

| Key | Type | Rule |
|---|---|---|
| `relay_id` | string | must match `^[0-9]{8}-[a-z0-9-]+$`; unique within the request |
| `exclude` | array of strings | optional, default `[]`, at most 10000 entries, each matching the event_id transport form `^[0-9]{8}-[a-z0-9-]+\.[a-z0-9-]+\.[0-9]+\.[a-z0-9]+$` |

- Booleans are not integers: `true` for `timeout_s` is invalid.
- Unknown request keys are ignored.
- `exclude` lists the event ids the caller already holds. The live watcher
  sends processed ∪ (pending that has an inbox copy). A pending event whose
  inbox copy is missing is therefore offered again, so the coordinator can heal
  it (docs/protocol.md §6).

**Invalid input** (not JSON, not an object, a value out of range, a bad id, a
duplicate relay_id, too large): one message on stderr prefixed
`ackbird wait: `, exit status 2, **nothing** on stdout. No `end` line is written.

## 4. Response

JSONL on stdout. Each line is one object serialised with sorted keys and
`ensure_ascii=false`, flushed as written. `type` is one of `dir`, `event`,
`bad`, `end`.

### 4.1 `dir` (once per watch, first, in request order)

```json
{"exists": true, "relay_id": "20990101-demo-01", "type": "dir"}
```

`exists` says whether `<root>/<relay_id>/outbox` is a directory when the call
starts.

### 4.2 `event`

```json
{"envelope": {...}, "event_id": "20990101-demo-01.sender-a.1.k3x9q2",
 "mtime": 4102444800.12, "relay_id": "20990101-demo-01",
 "sha256": "<hex of the file bytes>", "size": 812, "type": "event"}
```

- `envelope` is the file parsed as JSON. It is a JSON object whose `relay_id`
  and `event_id` equal the watch's relay_id and the file name.
- **wait does not validate the envelope against the schema.** The consumer
  must validate it (`lib/ackbird/envelope.py`) before trusting any field.
- `sha256` and `size` describe the exact bytes read. `mtime` is the file's
  modification time as float seconds since the epoch.

### 4.3 `bad`

Same metadata as `event`, without `envelope`, plus `reason`:

| reason | when |
|---|---|
| `too_large` | the file is larger than 256 KiB (262144 bytes), once its size is stable across two polls. `size` is the full size; `sha256` covers only the first 262145 bytes read |
| `unparseable` | not UTF-8 JSON, or not an object, **and** its mtime is at least 10 s old |
| `relay_id_mismatch` | the envelope's `relay_id` differs from the watch |
| `event_id_mismatch` | the envelope's `event_id` differs from the file name |

An unparseable file younger than 10 s produces no line. It may still be being
written, so it is retried on the next poll.

### 4.4 `end` (exactly once, last)

```json
{"bad": 0, "elapsed_ms": 1004, "events": 2, "reason": "events", "type": "end"}
```

| reason | when |
|---|---|
| `events` | at least one event was returned and the coalesce window closed, or the deadline passed with events returned |
| `timeout` | the deadline passed with no events (`bad` lines may have been returned) |
| `limit` | `max_events` events were returned |

**A response without an `end` line is a transport failure**, for example a
killed process, a dropped connection or invalid input. The caller must not treat
the `event` lines of such a response as a complete result. Registering them is
still safe, because registration is idempotent.

## 5. Scan rules

On each poll, for each watch, in name order:

1. A directory entry is a candidate only if its name is `<event_id>.json`,
   `<event_id>` matches the transport form, and it is not in `exclude`. Sender
   temp files must use names that cannot match. The ackbird sender (a later
   build) uses a `.tmp-` prefix.
2. The entry must be a **regular file**. It is opened with
   `O_RDONLY | O_NOFOLLOW | O_NONBLOCK` and checked with `fstat` on the open
   descriptor; the size check and the read below use that same descriptor,
   so the path cannot be swapped between check and read. A symlink (the open
   fails), a FIFO, a device or any other non-regular entry is skipped
   silently, with no line, and is never followed or read.
3. **Stability:** a file is read only when its size is nonzero and equal to the
   size seen on the previous poll in the same call. So a new file is never
   returned on the poll that first sees it, and a file that keeps growing is
   never returned.
4. The file is read from the descriptor, up to 256 KiB + 1 byte. If its
   `fstat` size is over 256 KiB, it is reported as `too_large` (§4.3) without
   further checks. Otherwise, if the number of bytes read differs from the
   `fstat` size, the file is skipped for this poll.
5. Each `(relay_id, event_id)` produces at most one `event` or `bad` line per
   call.

## 6. Timing

- The deadline is `timeout_s` after the call starts.
- The coalesce window opens at the first `event` line and lasts `coalesce_ms`.
  `bad` lines do not open it.
- After each poll the loop ends when either:
  - `max_events` is reached (`limit`), or
  - the coalesce window has closed (`events`), or
  - the deadline has passed (`events` if any event was returned, else `timeout`).
- Otherwise it sleeps `poll_ms` and scans again.
- Worst-case latency for a file written just after a scan is about
  2 × `poll_ms` + `coalesce_ms`. That is two polls for stability, then the
  window.
- `max_events` counts only `event` lines. Once it is reached, no further lines
  are written except `end`.
- Truncation at `max_events` defers events, it never drops them. wait keeps
  no state between calls and the caller builds `exclude` per request, so an
  event not returned in this response is offered again by the next call.

## 7. Security properties (what callers may rely on)

- **Reads:** only `<root>/<relay_id>/outbox/` directory listings and regular
  files named by the scan rules. It has no write access in its code path.
- **No path from the request:** relay_id and event_id are regex-checked before
  any path is built, and the regexes exclude `/`, `.` at the start, and `..`
  sequences.
- **Bounded work:** the request size, number of watches, exclude size, file
  size, hold time and event count are all capped.
- **The response carries untrusted agent text** (the envelope). Consumers treat
  it as data.

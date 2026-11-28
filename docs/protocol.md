# ackbird protocol

Status: normative for ackbird 0.x. The key words MUST, MUST NOT, SHOULD and MAY
are used as in RFC 2119.

Companion documents:
- `spec/relay-event-v2.schema.json` is the envelope as a JSON Schema
  (structural rules).
- `spec/wait-protocol.md` covers the long-poll request/response.

Implementations:
- `lib/ackbird/envelope.py`: validation, regexes, payload hash.
- `lib/ackbird/wait.py`: the long-poll.
- `lib/ackbird/state.py`: the claim/ack state machine.

## 1. Roles and places

| Term | Meaning |
|---|---|
| **sender** | the machine where an agent runs and writes completion notices |
| **coordinator** | the machine that learns about notices and wakes someone (a person, an LLM chat, a script) |
| **relay** | one unit of delegated work, named by a `relay_id`; it has one or more **runs** (one agent each, `run_id`) |
| **outbox** | `<root>/<relay_id>/outbox/` on the sender (default root `~/relay`) |
| **state dir** | the coordinator's private directory: `$ACKBIRD_STATE_DIR`, default `~/.local/state/ackbird` |
| **manifest** | the coordinator's record of a relay (machine, owner, runs, agents, expiry). It is written only by coordinator tooling and is authoritative over anything an envelope claims. |

## 2. Identifiers

### 2.1 relay_id

```
^[0-9]{8}-[a-z0-9-]+$
```

- The form is a date `YYYYMMDD`, a hyphen, and a lowercase slug, for example
  `20990101-demo-01`.
- This single pattern is used by the envelope schema, `wait`, `state`, and the
  boundary profiles the installers generate.
- The date part is a naming convention. It is not checked against a calendar.
- An earlier pilot ruling also allowed dotted ids such as `a.b`. That form is
  **not** a relay_id here, for three reasons:
  - a dot in a relay_id would make the event_id ambiguous;
  - the sandbox profile dialect on macOS has no `{n}` quantifier and only
    limited regex support, so the generated rules must stay simple;
  - all live programs already used the strict form.

### 2.2 machine label

```
^[a-z0-9-]+$
```

- The sender's machine label, as it appears in event ids and in
  `report_location.machine`.
- Labels are assigned by the coordinator's configuration, for example
  `sender-a`.

### 2.3 event_id

The envelope form (MUST, when an envelope is written or validated):

```
<relay_id>.<machine>.<seq>.<rand>
^[0-9]{8}-[a-z0-9-]+\.[a-z0-9-]+\.[1-9][0-9]*\.[a-z0-9]{6,12}$
```

- `seq` is the decimal `state_seq` of the envelope, with no leading zeros.
- `rand` is 6–12 characters of `[a-z0-9]`, chosen by the sender.
- The relay, machine and seq parts MUST equal the envelope's `relay_id`,
  `machine` and `state_seq`.
- The event_id is generated **once**, before anything is sent, and persisted in
  the outbox file name. Every route and every retry reuses it.

The transport form, accepted as a file name by `wait` and as an argument by
`state`, is looser:

```
^[0-9]{8}-[a-z0-9-]+\.[a-z0-9-]+\.[0-9]+\.[a-z0-9]+$
```

It exists so that an id which is malformed but still safe as a path reaches
validation and is reported, instead of being silently skipped. Anything that
matches the transport form is safe as a single path component.

### 2.4 Other ids

- `run_id`, `agent`, `brief_version` and `owner_chat_id` are open strings of the
  form `^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$`.
- Their values are checked against the manifest (`run_id`, `agent`,
  `machine`), not against a fixed list.
- `owner_chat_id` is an opaque owner reference assigned by the coordinator.
  Validation never relies on it.

## 3. Envelope (relay-event/v2)

### 3.1 Format

- An envelope is one JSON object in one file.
- Its structure is defined by `spec/relay-event-v2.schema.json`.
- In addition, the following hold.

**Strict JSON.** A validating reader MUST reject an envelope if:
- the file is larger than **16384 bytes**;
- it is not UTF-8;
- it contains `NaN`, `Infinity` or `-Infinity`;
- it contains a duplicate key at any depth.

**Required fields:**
`schema`, `relay_id`, `event_id`, `owner_chat_id`, `machine`, `agent`,
`run_id`, `brief_version`, `kind`, `occurred_at`, `source`, `state_seq`,
`report_location`, `summary`, `needs_user_action`.

**Optional fields** are `action` and `related_event_id`. All other fields are
rejected.

**Optional means omitted.** Optional keys are left out, never set to null. The
exceptions are `report_location` and `related_event_id`, which MAY be null.

**Field rules:**

| Field | Rule |
|---|---|
| `schema` | exactly `relay-event/v2` |
| `source` | exactly `ackbird-emit/1`, the emitter id of this package |
| `kind` | `completed`, `blocked`, `decision` or `error` |
| `occurred_at` | `YYYY-MM-DDTHH:MM:SS±HH:MM` or `YYYY-MM-DDTHH:MM:SSZ`: seconds required, no fraction, an explicit offset (any numeric offset, or `Z` meaning `+00:00`), a real calendar time. Validation accepts both forms; it never rewrites a stored envelope. |
| `state_seq` | an integer ≥ 1, equal to the seq part of event_id |
| `brief_version` | a string; integers are invalid |
| `summary` | one line (no CR or LF), 1–200 characters (code points); untrusted text |
| `needs_user_action` | boolean |
| `report_location` | null, or `{machine, path[, sha256][, lines]}`: `path` absolute, `sha256` 64 lowercase hex, `lines` an integer ≥ 0; no nulls inside, no other keys |
| `action` | required for `blocked` and `decision`, absent otherwise; exactly the keys `question`, `options`, `recommendation`, `blocked_on`; `options` is an array of strings or null, the others a string or null |
| `related_event_id` | an event_id (envelope form) or null |

- `action` records a request for consideration. It is not an instruction to the
  coordinator.
- `related_event_id` links a new condition to an earlier event. Restating an
  unresolved condition does not create a new event.

### 3.2 Trust

Every envelope field is a **claim** by the agent. The coordinator checks
`relay_id`, `run_id`, `agent` and `machine` against its manifest before acting.
It treats `summary`, `action` and paths as data, never as instructions.

### 3.3 Canonical payload hash

```
payload_sha256 = sha256( UTF-8( json.dumps(envelope, sort_keys=True, ensure_ascii=False) ) )
```

The serialisation rules are:
- keys sorted;
- separators `", "` and `": "` (the Python defaults);
- non-ASCII characters written literally;
- no trailing newline.

It is computed over the parsed object, so whitespace and key order in the file
do not matter. This definition MUST NOT change: stored state depends on it.

Golden vector:

```
object: {"b": [1, "éあ"], "a": {"y": null, "x": true}, "c": "line\nbreak"}
bytes:  {"a": {"x": true, "y": null}, "b": [1, "éあ"], "c": "line\\nbreak"}
sha256: 8beb24c346a5e5dd538395714aa1b374960184517695eed42e753000def3773e
```

`tests/test_state.py` case 25 pins this vector.

## 4. Envelope lifecycle

```
sender                          sender outbox                coordinator state dir
──────                          ─────────────                ─────────────────────
lock outbox/.lock
allocate state_seq, event_id
write <eid>.json (temp+rename) ─▶ <eid>.json
delivery.jsonl: attempt_started
[optional secondary route] ─────────────────────────────────▶ (secondary copy)
                                      ▲
                       wait (long-poll, read-only) ◀── watcher
                                      │
                                      └─ event line ─▶ state register outbox
                                                        pending/<eid>.json  (discovered)
                                                        inbox/<eid>.json    (envelope)
                                                     wake adapter exit 0 → note-wake (woken)
                                                     worker: state claim  (claimed)
                                                             verify against manifest
                                                             act
                                                             state ack <eid> <run_id> <via>
                                                        processed.jsonl += record
                                                        pending/<eid>.json removed
```

### 4.1 Sender

The sender is `ackbird emit` (`lib/ackbird/emit.py`; the agent-facing
instructions are in `skills/`).

**What emit does, in order:**
1. **Builds and validates first.** It builds the envelope and validates it
   (§3) before anything touches the disk.
2. **Allocates under a lock.** Under an exclusive `fcntl` lock on
   `<outbox>/.lock` (not `flock(1)`, which macOS lacks):
   - it takes `state_seq` = 1 + the highest seq among the outbox's envelope
     files and `<event_id>.reserved` markers;
   - it **refuses with exit 3 once the outbox already holds 6 published
     envelopes** (`--force` overrides). Published envelopes are what the cap
     counts; a reservation left by a crash only consumes a seq, never a cap
     slot;
   - it reserves the seq with a marker, then publishes.
3. **Publishes atomically.** It writes a `.tmp-` file in the outbox (a name the
   wait scan never matches), fchmods it to 0644, fsyncs it, renames it to
   `<event_id>.json` and fsyncs the directory. The published file is final.
4. **Records delivery state.** Each emit appends to one `<outbox>/delivery.jsonl`
   (mode 0600). Each line holds `event_id`, `relay_id`, `seq`, `at`, `state`
   and `route`:
   - `published` (outbox);
   - with `--secondary`: `attempt_started`, written **before** the route
     command runs, then `accepted`, `failed` or `unknown` (a timeout; never
     resent).
5. **Never fails on the secondary route.** A failed secondary route does not
   fail the emit: the outbox copy is the canonical record. A secondary route
   carries the same envelope bytes with the same event_id.

**Two rules for the installation itself:**
- **Report paths** in `report_location` are absolute. emit joins a relative
  `--report` to its working directory.
- **The relay root (every outbox) must be on a LOCAL filesystem.** The
  sequencing and the cap rely on `flock`, which network and sync filesystems
  may not honour. The installers refuse network filesystems they can
  recognise.

### 4.2 Discovery

- The watcher calls `wait` with
  `exclude` = processed ∪ (pending with an inbox copy).
- It passes every `event` line to `state register outbox`.
- A `bad` line is an incident, not an event.
- Before the coordinator acts, it MUST validate the inbox envelope (§3) and
  check it against the manifest.
- **wait does not validate envelopes.** It checks id shapes only (the
  relay_id and event_id regexes, and that the envelope's `relay_id` and
  `event_id` equal the watch and the file name). `register` checks the same
  ids and parses strict JSON, nothing more. An `event` line or a pending
  record is therefore not a valid envelope by itself: consumers MUST
  validate it (§3) at claim time, before they verify or act.
- **max_events defers, it never drops.** When a `wait` call stops at
  `max_events`, the events it did not return are simply not in that
  response. The exclude set is built per request by the caller and `wait`
  keeps no state between calls, so the next call offers them again.

### 4.3 Pending states

```
discovered ──note-wake live──▶ woken
     │      ──note-wake shadow─▶ shadow ──note-wake live──▶ woken
     └──────────── claim ──────────────────────────────────▶ claimed
set-state may also write escalated (watcher policy).
```

- `note-wake` changes the state only while the record is unclaimed and in
  `discovered`, `shadow` or `woken`. It always appends to `wakes[]`.
- `claim` sets `claimed_at` once, so a repeated claim keeps the first time, and
  sets `state` to `claimed`.
- **claim is idempotent by design; it is not a lock.** A second claim of the
  same pending event prints `CLAIMED` again. It does not tell the caller that
  someone else claimed first. Exclusivity comes from the first-come pending
  creation at `register` (an exclusive link publish: one record per
  event_id, whichever route arrives first). A worker woken again for an
  event (`rewake`, `resume`) MUST check its own history before re-reporting,
  so that a re-wake does not repeat a report already sent.

## 5. Delivery semantics

1. **At-least-once.** The same event may be offered several times: by
   re-wakes, by two routes, or after a crash before a step was recorded.
   Every consumer step MUST be idempotent.
2. **Completion is `state ack` only.** Nothing else completes an event: not a
   wake, not an adapter's success, not a copy on another route.
3. **ack preconditions:**
   - a pending record exists and has been claimed;
   - the given run_id equals the recorded run_id, or the record has none;
   - `via` is `outbox`, `secondary` or `probe`.
   If any of these fails, ack exits 1 and changes nothing.
4. **Duplicates are harmless.**
   - ack of a processed event prints `DUPLICATE`.
   - register of a processed event prints `EXISTS_PROCESSED`.
   - claim of a processed event prints `ALREADY_PROCESSED`, and the worker
     skips it.
5. **Ordering** of notices is not guaranteed.

## 6. Dedup identity

An event's identity is its **event_id plus its payload hash**
(`payload_sha256`, §3.3). Registration compares a new copy with the existing
record:

| Situation | Result |
|---|---|
| event_id already in processed.jsonl | `EXISTS_PROCESSED` (nothing changes) |
| no pending record | `CREATED`: the pending record is created first, by an exclusive link publish; then `inbox/<eid>.json` is written |
| same hash as the record, or as this route's recorded alternative | `EXISTS_PENDING` |
| different hash, **other** route, and all **cross-route identity fields** equal | `EXISTS_PENDING`; the hash is stored in `alt_hashes[<route>]` |
| different hash from the **same** route (first registrant or an already recorded alternative) | `CONFLICT` |
| different hash, other route, an identity field differs | `CONFLICT` |

- **Cross-route identity fields:** `event_id`, `relay_id`, `run_id`, `agent`,
  `machine`. A copy that arrives by another transport MAY differ in payload
  bytes, for example from line-wrapping in mail, but MUST agree on these.
- **Conflicts** are written once per distinct hash to
  `quarantine/<eid>.conflict.<hash12>.json`. The record holds the envelope and
  both hashes. The pending record and the inbox copy are not changed.
- **Inbox heal:** if a pending record exists but `inbox/<eid>.json` is missing
  (a crash between the two writes of `CREATED`), a matching re-registration
  (SAME or ALT) writes the inbox copy from the new envelope and records
  `inbox_healed`. This is why the watcher does not exclude a pending event
  that has no inbox copy.
- The record's `payload_sha256` is always the first registrant's hash. For the
  normal flow that is the outbox copy, so `processed.jsonl` records the
  canonical hash.

## 7. Claim/ack order and crash points

| Step | Writes, in order | Crash after this point leaves | Recovery |
|---|---|---|---|
| register (CREATED) | 1. `pending/<eid>.json` 2. `inbox/<eid>.json` | pending without inbox | next poll offers the event again; register heals the inbox |
| note-wake | pending replaced atomically | — | — |
| claim | pending replaced atomically | — | claim is idempotent |
| ack | 1. append the line to `processed.jsonl`, then fsync 2. unlink `pending/<eid>.json` | processed **and** pending | `state gc` removes pending whose event_id is processed; claim/register/ack already treat the event as processed |

- **Processed first, then pending.** An event can therefore never be in
  neither file once it has been registered.
- A record that is half-written in `processed.jsonl` (a crashed writer) is
  handled in two ways:
  - Readers skip an unparseable **last** line. Damage elsewhere in the file is
    an error.
  - Writers end such a line with a newline before they append, so the next
    record stays on its own line.

## 8. Locking and atomic writes

- Every state mutation (register, claim, ack, set-state, note-wake, gc) runs
  under an exclusive `flock` on `<state>/.lock`. The program creates the lock
  file and the state dir (mode 0700) if they are missing.
- Pending and inbox files are written as temp file (`.tmp-*` in the same
  directory) → fsync → `rename`.
- The two exclusive creates use `link` instead of rename, so an existing file
  is never replaced:
  - the pending record on CREATED;
  - each quarantine record.
- Only `ackbird state` writes pending records. Adapters and workers MUST NOT
  write state files.

## 9. State dir layout

```
$ACKBIRD_STATE_DIR/
├── .lock
├── processed.jsonl          {"event_id","payload_sha256","run_id","via","processed_at"} per line
├── pending/<eid>.json       {event_id, relay_id, run_id, agent, machine, owner_chat_id, source,
│                             discovered_at, payload_sha256, wakes[], claimed_at, state
│                             [, alt_hashes{route: hash}] [, inbox_healed{at, source, payload_sha256}]}
├── inbox/<eid>.json         the envelope as first registered (or as healed)
├── quarantine/<eid>.conflict.<hash12>.json   register: same id, different payload
│             <eid>.bad.<sha12>.json          watcher: wait returned a bad line
│             <eid>.rejected.<sha12>.json     watcher: register refused the envelope (exit 2)
├── relays/<rid>.json        manifest (written only by `ackbird relay`)
├── watches/<rid>.json       copy of the manifest the watcher reads (written only by `ackbird relay`)
├── incidents/<id>.json      first-come incident files (+ <id>.reported once handed off)
├── watch-health/<machine>.json   failures, backoff, disabled_reason, adapter failures
├── watch-locks/<machine>-<owner-hash>.lock   one watcher run per (machine, owner) at a time
└── logs/watch-<machine>-<YYYYMMDD>.jsonl     watcher log (UTC date)
```

Timestamps written by `state` are UTC ISO 8601 with offset
(`datetime.isoformat()`).

## 9a. Relay registration (`ackbird relay`)

- **`relay open`** writes `relays/<rid>.json` and `watches/<rid>.json`.
  - The manifest is written first, as an exclusive create, then the watch,
    by atomic replace. Both happen under the state lock and **before** the
    agent starts.
  - Re-running the same open is `EXISTS`. It recreates a missing watch,
    which heals a crash between the two writes.
  - A different open for the same relay_id is `CONFLICT`.
- **`relay close`** refuses with `PENDING <n>` while any pending record of
  the relay exists.
  - Otherwise it records `closed_at` in both files.
  - The watcher keeps polling for **10 minutes** after `closed_at`, so late
    events are still discovered, and then stops (no incident).
  - A close after the grace removes the watch file (`CLOSED`). The manifest
    stays.
- **Only manifests are trusted.** The watcher selects relays, machines and
  owners from watch files, which are manifest copies. Verification
  (`manifest.verify_envelope`) compares an envelope with the manifest, never
  the other way round. The envelope's `owner_chat_id` is never consulted.
- **Agents never write manifests or watch files.**

The watcher itself (`ackbird watch`) and the wake adapters are specified in
`spec/wake-adapter.md`. The ordering rule there (§3) refines §4: a live wake
is recorded with `note-wake` only **after** the wake adapter handed the batch
off. A wake that was not handed off stays owed and consumes no wake budget.

## 10. `ackbird state` interface

| Command | Prints (exit 0 unless noted) |
|---|---|
| `register <outbox\|secondary\|probe>` (envelope on stdin) | `CREATED`, `EXISTS_PENDING`, `EXISTS_PROCESSED`, `CONFLICT` |
| `claim <eid>` | `CLAIMED`, `ALREADY_PROCESSED`, `NO_PENDING` |
| `ack <eid> <run_id> <outbox\|secondary\|probe>` | `PROCESSED`, `DUPLICATE`; `NOT_CLAIMED`, `NO_RECORD`, `RUN_MISMATCH` exit 1; an invalid `via` exits 1 with no output |
| `set-state <eid> <discovered\|shadow\|woken\|claimed\|escalated>` | `OK`, `NO_PENDING` |
| `note-wake <eid> <initial\|rewake\|resume> <live\|shadow>` | `OK`, `NO_PENDING` |
| `gc` | `{"removed": [<eid>, ...]}` |

- Usage errors, an invalid event_id, or a relay_id that does not prefix the
  event_id exit 2 with a message on stderr.
- `register` reads strict JSON: UTF-8, at most 16384 bytes, no
  `NaN`/`Infinity`, no duplicate keys (the same rules and cap as §3.1).
  Anything else exits 2 with an `ackbird state: ` message and writes no
  state.
- Beyond that, `register` checks the ids only. It does not do schema
  validation, which is the consumer's step (§4.2).

## 11. Not part of the protocol

The following are site policy, not protocol, and are deliberately left out:
- recipient-address matching for a mail route;
- the earlier v1 message mode and its fallback inbox;
- the fixed local time-zone offset;
- the fixed agent-name list;
- the dedup-verified marker for fallback copies.

A secondary route and its rules are configured through the secondary-route
adapter in a later build.

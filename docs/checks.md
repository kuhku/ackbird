# ackbird checks: mail-classify, reconcile, watchdog, verify

These commands are the safety nets around the watcher. All of them read the
coordinator state dir (`$ACKBIRD_STATE_DIR`) and, where they need a machine,
the config (`docs/config.md`).

| Command | Run by | Writes |
|---|---|---|
| `ackbird mail-classify <envelope.json>` | the secondary-route consumer, once per arriving copy | one log line under `logs/` |
| `ackbird reconcile` | a daily scheduler | nothing |
| `ackbird watchdog --relay <rid>` | a scheduler, at or after the relay's `expires_at` | at most one incident file |
| `ackbird verify <event_id>` | the worker, before it acts on a wake | nothing |
| `ackbird incident list\|ack` | a human (or the channel that runs reconcile) | `ack` writes one `.reported` marker |
| `ackbird selftest --machine <m> [--raise-incident]` | a daily scheduler | with the flag, one incident on a regression |
| `ackbird doctor` | the operator, any time | nothing |
| `ackbird bench --machine <m> [--events N]` | the operator | nothing (scratch dirs only) |

**Test override:** `ACKBIRD_NOW` (an ISO 8601 time with an offset) freezes
"now" for all four commands.

## 1. mail-classify

The input is one envelope file as delivered by a secondary route (for
example mail). The command prints exactly one disposition and exits 0:

| Disposition | When | What the caller does |
|---|---|---|
| `NOT_RELAY` | unreadable, not JSON, over 16 KiB, wrong `schema`, or invalid or inconsistent ids | ignore it as a relay event |
| `ABSORB_PROCESSED` | the event_id is in `processed.jsonl` | nothing (record only) |
| `ABSORB_PENDING` | a pending record exists that is claimed, or was discovered less than 10 min ago | nothing |
| `PASS_STALE` | a pending record exists, unclaimed, older than 10 min | process it (the outbox path looks stuck) |
| `CANARY_PASS` | neither processed nor pending; a watch for the relay **is or was** active (now, or at the event's `occurred_at`); the copy is **60 s or more** ahead of any watcher discovery | process it, and raise a "watcher missed it" incident |
| `PASS_NEW` | anything else | `ackbird state register secondary` |

Parsing details:
- The envelope is parsed as strict JSON first.
- If that fails, one lenient re-parse is tried. It tolerates only raw
  control characters inside strings, because a transport that line-wraps
  long bodies can put a raw newline inside a JSON string.
- NaN, duplicate keys and the size cap stay enforced either way.

"Was active" uses the watch file or, failing that, the manifest. The active
window runs from `opened_at` to the earlier of `expires_at` and
`closed_at` + 10 min.

The command never mutates state. It appends one JSON line per call to
`logs/mail-classify-<UTC YYYYMMDD>.jsonl`.

## 2. reconcile

`ackbird reconcile` takes no arguments. It is **read-only**:
- no writes;
- no lock;
- no `.reported` markers.

The only side effect is the C1 probes, which are read-only on the sender.

| Check | Finding | Wake-worthy |
|---|---|---|
| W1 | A watch file whose `expires_at` has passed, never closed. Also an unreadable watch file. | yes |
| W1 | A watch closed and past the grace, whose file is still present (run `relay close` again). | log-only |
| P1 | A pending record unclaimed for more than 60 min, or claimed and unacked for more than 40 min after the claim. | yes |
| M1 | Only when a secondary route is configured: processed events of the last 7 days whose secondary copy never arrived. Events processed less than 30 min ago are not judged. Two or more missing give **one** aggregated finding; exactly one missing gives an INFO line; a listing failure is inconclusive, never "0 missing". | yes |
| L1 | A manifest not closed and opened more than 14 days ago (falls back to the relay-id date). | log-only |
| H1 | **Current bad health:** a machine with `disabled_reason` set, or a wake adapter failing for longer than the machine's `health_incident_s`. Reported on **every run** while the condition lasts. | yes |
| I1 | An incident with no `.reported` marker, older than 15 min. Reported on every run while it stays unreported. | yes for `adapter-failing-*`, `watch-health-*` and `boundary-regression-*`; listed (log-only) otherwise |
| C1 | A relay closed within the last 24 h: one one-shot wait probe through the machine's ssh alias. Events that are neither processed nor pending are a "late event after close". A probe failure makes C1 inconclusive for that relay only. | yes |

**Output:**
- one line per finding: `FINDING <check>: ...` (log-only findings say
  `(log-only)`);
- `INFO <check>: ...` and `INCONCLUSIVE <check>: ...` lines;
- a summary line:
  `reconcile <UTC date> result=clean|findings|inconclusive counts=W1:n,P1:n,M1:n,L1:n,H1:n,I1:n,C1:n inconclusive=<checks> m1=<detail>`;
- a final JSON summary line, with the same content machine-readable.

A count of `-` means the check did not run (not configured, or
inconclusive).

**Exit codes:**

| Exit | Meaning |
|---|---|
| 0 | clean (log-only findings included) |
| 1 | at least one wake-worthy finding |
| 2 | inconclusive: a check could not run and nothing is wake-worthy |

### I1 and H1: the second incident route

The watcher delivers incidents in its wake batch, through the wake adapter.
If that adapter is what is broken, those batches never arrive. Reconcile is
the **independent** route:
- it reads health files and incident files directly;
- it reports through whatever runs reconcile, not through the wake adapter.

**Acknowledgement belongs to the human channel that runs reconcile.**
Reconcile never writes `.reported` markers. An unreported incident, or a
bad health state, is reported again on every run until a human acts:
- For H1: fix the cause, then clear `disabled_reason` in
  `watch-health/<machine>.json`, or let the adapter recover.
- For I1: once the incident is handled, run `ackbird incident ack <id>`
  (§5).

A duplicate between the two routes is expected and harmless: the watcher's
batch and reconcile's finding name the same incident id.

The example daily hook `adapters/wake-muse-hooks/reconcile-daily.sh.template`
behaves like this:
- runs reconcile once per local day;
- stays silent when clean;
- wakes a chat on exit 1;
- wakes on inconclusive only on the third consecutive day.

### M1: the secondary listing interface

M1 uses the config's `[secondary]` table:

```toml
[secondary]
list_command = "/home/coordinator/bin/list-relay-copies"   # one program path, no arguments
timeout_s = 30
```

Reconcile runs `<list_command> list --since <ISO 8601>`. The command must
print JSON: a list of objects with `event_id` (other keys are ignored), or
`{"data": [...]}`.

The output is read incrementally. The command (and its process group) is
killed the moment stdout passes 4 MiB, so a runaway command cannot grow
reconcile's memory. stderr is kept only up to its first 4 KiB.

Any of these is inconclusive:
- a non-zero exit;
- a timeout;
- output over 4 MiB;
- more than 100000 entries;
- unparseable output.

For tests, `ACKBIRD_SECONDARY_FIXTURE` names a JSON file to use instead of
the command.

## 3. watchdog

`ackbird watchdog --relay <rid>` looks at one relay. It prints one line
`<RESULT> <rid>: <text>`:

| Situation | Result | Exit |
|---|---|---|
| before `expires_at`, or the relay is closed | `SILENT` | 0 |
| (1) every run in the manifest has a terminal event (`completed` or `error`) in `processed.jsonl` | `SILENT` | 0 |
| (2) a pending record exists and no incident for this relay exists yet | `FINDING delayed`, plus incident `watchdog-delayed-<rid>` | 1 |
| (2) a pending record exists and an incident for the relay already exists (an escalation, or an earlier `delayed`) | `SILENT` | 0 |
| (3) neither: a one-shot wait probe finds an event not yet processed | `FINDING found-unprocessed` | 1 |
| (3) the probe finds nothing (first time) | `FINDING no-completion-notice`, plus incident `watchdog-no-completion-<rid>` | 1 |
| (3) the probe finds nothing, already reported | `SILENT` | 0 |
| (3) the probe fails, or the machine is not configured | `FINDING probe-failed` | 1 |

- In the found-unprocessed case, the watchdog neither registers the event
  nor wakes anyone; the normal wake path owns it from there.
- Incident creation is first-come, so each notice happens once per relay.
- The incidents carry the manifest's machine and owner, so the watcher's
  batch delivery and reconcile's I1 both pick them up.
- Exit 2 means a usage error, no readable manifest, or a config error.

## 4. verify

`ackbird verify <event_id>` reads `inbox/<event_id>.json` and
`relays/<relay_id>.json`, and prints one JSON object:

```json
{"ok": true, "event_id": "...", "report": "verified|unverified|mismatch",
 "checks": [{"name": "envelope", "ok": true, "detail": ""}, ...]}
```

**Checks:**
- `inbox`, if the copy is missing or unreadable;
- `envelope`: strict JSON and a valid relay-event/v2 (docs/protocol.md §3);
- `manifest`;
- `relay_id`, `machine`, `run_id`, `agent` against the manifest. Only
  manifest values are trusted; the envelope's `owner_chat_id` is ignored.
- `report`.

**Report check:**
- It runs **only** when the config gives the report's machine a
  `report_fetch` command (one program path).
- That command is run as `<report_fetch> <machine> <absolute path>` and must
  print `{"sha256": "<64 hex>", "lines": <int>}`.
- It is compared with the values the envelope claims.
- It is "unverified" (check `ok: null`, does not affect `ok`) when any of
  these holds:
  - no `report_fetch` is configured;
  - the envelope has no `report_location`;
  - the envelope claims no sha256 or lines;
  - the fetch fails.
- Only `"mismatch"` makes `ok` false.

**Exit codes:**

| Exit | Meaning |
|---|---|
| 0 | `ok` |
| 1 | not `ok` |
| 2 | usage or config error |

## 5. incident

**`ackbird incident list [--all]`** prints the unreported incidents, oldest
first, one per line:

```
<id>  age=<N>m  <first line of the summary>
```

- `--all` also lists reported ones, marked `[reported]`.
- The age comes from `created_at`, or the file's mtime if that is
  unreadable.

**`ackbird incident ack <id>`** creates `incidents/<id>.reported`. The marker
contains one line: `reported_at <ISO time> ackbird incident ack`.

| Result | Output | Exit |
|---|---|---|
| acknowledged | `ACKED` | 0 |
| already reported (by an earlier ack, or by the watcher's batch delivery) | `ALREADY_REPORTED`; the marker is not touched | 0 |
| no `incidents/<id>.json` | error | 2 |
| invalid id | error | 2 |

- A valid id matches `[A-Za-z0-9][A-Za-z0-9._-]*`: no slashes, no leading
  dot, no `..`.
- The marker is created exclusively and never through a symlink.

Acknowledging stops reconcile's I1 from repeating the incident. It does
not fix anything: for H1 the health condition itself must clear.

## 6. selftest --raise-incident

`ackbird selftest --machine <m> --raise-incident` is the recommended daily
form.

- **On exit 1 (regression)**, and only then, it writes one incident
  `boundary-regression-<m>`, which names the failed checks.
- **While that incident is unreported**, later regressions raise nothing new.
- **Once it is acknowledged** (`ackbird incident ack`), the next regression
  is a new episode with a timestamp-suffixed id.
- **Never on exit 0 or 2.** It never sets `disabled_reason` in the
  watcher's health file.
- The incident has no owner, so the watcher's per-owner batch delivery does
  not carry it. Reconcile I1 reports it as wake-worthy every day until it is
  acknowledged.

## 7. doctor

`ackbird doctor` is a read-only check of the coordinator side. It prints one
`OK|WARN|FAIL <check>: <text>` line per check, then a summary. It exits 0
when there is no FAIL.

| Check | What it looks at |
|---|---|
| config | the config parses |
| state-dir | the state dir exists with mode 0700 |
| watcher | the watcher core and the wake adapters import |
| wake | the wake adapter: exec command exists, jsonl directory exists, webhook secret is a 0600 regular file owned by you |
| per machine | the trial label (WARN); `ssh -G` against the self-test's expectations, including pinned values; the host key against the pin (WARN when not pinned) |
| state | oldest pending, processed count, unreported incidents |

Its only external calls are `ssh -G` (no connection) and `ssh-keygen -lf`.

## 8. bench

`ackbird bench --machine <m> [--events N]` measures the **local** wait path,
discover → pending, and labels its output `LOCAL`.

**How:** in scratch directories it writes N events one at a time into an
outbox, then runs the watcher core's own poll and register steps. The
transport is a shim that runs `ackbird wait` directly: no ssh, no network,
no boundary, no wake adapter.

**What the numbers mean:** they are the floor set by the wait protocol (two
equal-size polls, then coalescing) plus registration. They are not an
end-to-end latency. It prints p50, p95 and max.

## 9. The macOS self-test's N7: what is Seatbelt evidence

`ackbird selftest` on a `platform = "macos"` machine reports N7 in two
parts (docs/security-model.md §5):

| Leg | What it shows |
|---|---|
| symlinked-outbox canary (relay `-02`) never returned; outside report marker never seen | **Seatbelt evidence.** The wait program follows the outbox symlink, and only the sandbox stops the read. |
| sftp subsystem request starts no session | **sshd behaviour, NOT Seatbelt evidence.** The forced command and `restrict` refuse it before the sandbox is involved. It is kept as a regression check on the key line. |

The authorized_keys block invariant, as checked by the installer's gate M6
and by `install/macos/ak_block.py`: nothing outside the block changes,
except a single terminating newline added when the file lacks one.

# Operating ackbird

Day-to-day work on the coordinator: what each incident means, the health
checks, key rotation, updates and backup. All names are placeholders
(`sender-a`, `20990101-demo-01`).

## 1. Incidents

An incident is one JSON file in `<state>/incidents/`, created first-come, so
each problem exists once. The two routes that report incidents:
- **The watcher** delivers unreported incidents of a machine and owner in
  its next live wake batch. A successful hand-off marks them reported.
- **The daily `ackbird reconcile`** lists the unreported ones (check I1)
  every day, through whatever channel runs it. Some kinds are wake-worthy
  there (see the table).

List and acknowledge:

```sh
ackbird incident list            # unreported, oldest first
ackbird incident list --all      # including reported ones
ackbird incident ack <id>        # handled: reconcile stops repeating it
```

| Incident id | Raised by | Meaning | What to do | Wake-worthy in reconcile |
|---|---|---|---|---|
| `escalated-<event_id>` | watcher | An event was woken 3 times without a claim, or was claimed and never acked after the resume wake. | Find out why the worker did not act. Then claim/verify/ack it, or investigate the event. | listed |
| `bad-<event_id>-<hash>` | watcher | The sender's wait program returned a `bad` line for a file (too large, not JSON, invalid). It is quarantined and excluded from later polls. | Look at the quarantined copy and the sender's outbox. | listed |
| `rejected-<event_id>-<hash>` | watcher | The envelope failed registration (invalid relay-event/v2). It is quarantined. | Fix the sender side (its skill, or `ackbird emit` usage). | listed |
| `conflict-<event_id>` | watcher | The same event id arrived with a different payload. The second copy is quarantined, never merged. | Compare the two copies in `quarantine/`. Someone rewrote an envelope. | listed |
| `watch-disabled-<machine>-hostkey\|auth` | watcher | SSH failed with a host-key or authentication error. The machine is **disabled** until a human clears `disabled_reason`. | Check the host key against your pin (never accept a new key blindly) and the polling key. Then clear `disabled_reason` in `watch-health/<machine>.json`. | listed (H1 reports the disabled state itself, wake-worthy, every day) |
| `watch-health-<machine>-<time>` | watcher | The machine has failed for at least `health_incident_s` with active watches (network, a sleeping sender, a broken boundary). | Check the route and the sender. `ackbird doctor`. | **yes** |
| `adapter-failing-<machine>-<time>` | watcher | The wake adapter has failed or retried for at least `health_incident_s`. Wakes stay owed meanwhile. | Fix the adapter (docs/adapters.md). The owed wakes go out on the next run. | **yes** |
| `watch-expired-<relay_id>`, `watch-invalid-…`, `watch-unreadable-…` | watcher | A watch file is past its expiry and was never closed, or cannot be read. | `ackbird relay close <relay_id>`, or re-open the relay. | listed |
| `watchdog-delayed-<relay_id>`, `watchdog-no-completion-<relay_id>` | `ackbird watchdog` | At the relay's expiry, an event is still pending, or no run sent a completion. | Check on the agent. The notice may never have been written. | listed |
| `boundary-regression-<machine>[-<time>]` | `ackbird selftest --raise-incident` | The daily self-test found the boundary weaker than pinned. | Stop and look: docs/security-model.md. Re-run the installer, investigate, and re-pin only once you understand the change. | **yes** |

The watcher never re-enables a disabled machine by itself, and the self-test
never disables one: those decisions are yours.

## 2. doctor

`ackbird doctor` is a read-only check of the coordinator side:
- the config;
- the state dir mode;
- whether the watcher core imports;
- the wake adapter's prerequisites;
- per machine: `ssh -G` against the hardening options and pins, and the
  pinned host key;
- pending age, processed count and unreported incidents.

It prints one `OK|WARN|FAIL` line per check and exits 1 on any FAIL. Run it
after every config change and whenever something looks off. Details:
docs/checks.md §7.

## 3. reconcile and the other checks

`ackbird reconcile` is the daily backstop. Its checks are:

| Check | Covers |
|---|---|
| W1 | expired watches |
| P1 | stuck pending events |
| M1 | missing secondary copies |
| L1 | long-open relays |
| H1 | bad health |
| I1 | unreported incidents |
| C1 | late events after a close |

The full table, the exit codes and the output format are in
docs/checks.md §2. Related tools:

| Command | Use |
|---|---|
| `ackbird watchdog --relay <relay_id>` | at a relay's expiry: did every run complete? (docs/checks.md §3) |
| `ackbird verify <event_id>` | the worker's check before acting (docs/checks.md §4) |
| `ackbird mail-classify <envelope.json>` | for a secondary-route copy (docs/checks.md §1) |
| `ackbird selftest --machine <label>` | the boundary, daily (docs/checks.md §6, docs/security-model.md) |
| `ackbird bench --machine <label>` | the local wait-path timing (docs/checks.md §8) |

## 4. Key rotation

**The polling key (coordinator → sender):**
1. On the coordinator, create a new key (`ssh-keygen -t ed25519 ...`).
2. On the sender, re-run the boundary installer with the new `--pubkey` and
   `--fingerprint`, keeping the other arguments:
   - **Linux:** the installer converges and replaces the single authorized
     key.
   - **macOS:** it reports `REPLACED` for the marked block.
3. Point `IdentityFile` in the coordinator's Host block at the new key, then
   delete the old one.
4. Re-pin and check:
   ```sh
   ackbird selftest --machine sender-a --pin --fingerprint SHA256:<boundary host key>
   ackbird selftest --machine sender-a
   ```

**The boundary host key:**
- **Linux:** the key under `/etc/ackbird` is kept across re-runs. To rotate
  it, uninstall and install again. Then compare the new `FINGERPRINT` over
  an independent channel, replace the pinned known_hosts entry, and re-pin
  the self-test.
- **macOS:** the boundary uses the Mac's own sshd host key, so rotate it as
  you would for any ssh login, then re-pin.

Until you re-pin, the watcher refuses the changed key: the machine is
disabled with `watch-disabled-<machine>-hostkey`. That is intended.

## 5. Updating the boundary programs

The boundary runs **copies** of the wait program, not your clone.

**Linux:** `install/linux/update-boundary.sh` takes sha256 pins of the
clone's `lib/ackbird/wait.py`, `lib/ackbird/envelope.py` and
`bin/relay-wait-serve`. Record the pins after that clone's tests pass, and
carry them over an independent channel:

```sh
sudo bash install/linux/update-boundary.sh --from <clone> \
  --sha-wait <hex> --sha-envelope <hex> --sha-wrapper <hex>
```

It keeps `.prev` copies, re-runs gates G2, G3, G5 and G6, and rolls back by
itself if one fails. `--rollback` restores the `.prev` copies by hand.

**macOS:** re-run `install/macos/install-boundary.sh` with the same
arguments. Unchanged files are left alone and the gates run again. Do the
same after every macOS or developer-tools update: the Python interpreter
path and its provider tree are resolved at install time.

**After any update, re-pin:** `ackbird selftest --machine <label> --pin`.
Until then, the daily self-test reports the changed hashes as a regression.

## 6. Backup of the state dir

The state dir (`$ACKBIRD_STATE_DIR`, default `~/.local/state/ackbird`) is the
coordinator's whole memory:
- `relays/` and `watches/`: the manifests;
- `pending/`, `inbox/` and `processed.jsonl`: event state;
- `incidents/`, `quarantine/` and `watch-health/`;
- `boundary/expected-<label>.json`: the self-test pins;
- `logs/`.

Layout: docs/protocol.md §9.

- **Back it up as a whole,** with the watcher stopped or between runs: a
  copy taken mid-write can hold a pending record without its inbox copy.
  A plain `tar` of the directory is enough. Keep the archive private (0600),
  because envelopes and logs hold agent text.
- **Restoring is safe because delivery is at-least-once.** An event already
  acknowledged after the backup was taken may wake once more, and the worker
  sees `ALREADY_PROCESSED` or `DUPLICATE`. Events published after the backup
  are still in the senders' outboxes and are found by the next poll, because
  the outbox is the record.
- **Logs and `processed.jsonl` grow.** Rotate or trim old `logs/` files
  freely.
- **Never edit `processed.jsonl` while a watcher runs.** Without an entry
  there, an event can be woken again.

## 7. The noticing bound

- **While a watcher runs,** a new notice is found within one poll (seconds,
  plus SSH setup).
- **When no live watcher runs** (stopped, crashed, the coordinator was off),
  nothing wakes in real time. Notices stay in the outboxes and are found
  when the watcher runs again.
- **The worst case is about a day.** The daily `ackbird reconcile` reports:
  - the watches that expired unclosed (W1);
  - the pending events that went stale (P1);
  - the bad health that a stopped machine leaves behind (H1).

  So with only reconcile running, a problem is noticed **up to a day** late:
  at the next daily run after the relay's expiry.
- **To tighten this:**
  - supervise the watcher;
  - run `ackbird watchdog --relay <relay_id>` at each relay's expiry;
  - alert on your supervisor's restart loops.

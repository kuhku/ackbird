# Changelog

## 0.1.0 (pre-release)

The first public version. No package: clone the repository and run the role
scripts. POSIX sh and the Python 3.9+ standard library only.

**Protocol and core**
- `relay-event/v2` envelopes with a JSON Schema, and a write-ahead outbox
  per relay on the sender (`ackbird emit`, a per-relay cap, flock-serialised
  sequence numbers, an optional secondary route).
- The stateless, read-only long-poll `ackbird wait` (spec/wait-protocol.md).
- The coordinator's claim/ack state machine (`ackbird state`):
  - dedup by event id plus payload hash;
  - quarantine of conflicts and bad envelopes;
  - first-come incident files.
- Coordinator-owned relay manifests and watches (`ackbird relay`).
- The host-independent watcher, `ackbird watch --once|--loop`:
  - shadow and live modes;
  - re-wake at +3 and +10 min, a resume wake, then escalation;
  - health and backoff, and machines disabled on host-key or auth failures;
  - a wake is recorded only after the adapter's hand-off.
- Trial mode (`boundary = "none-TRIAL"`), labelled in every log line, health
  file, incident and wake batch, with live watches refused unless
  `ack_trial = true`.

**Wake adapters** (spec/wake-adapter.md)
- Built in: `jsonl`, `exec`, `webhook` (HMAC-signed, TLS-verified, no
  redirects, a hard deadline) and `decision`.
- A reference adapter for one hook runtime, with a daily reconcile hook.

**Checks**
- `ackbird reconcile`: the daily read-only backstop (W1 P1 M1 L1 H1 I1 C1),
  and the second route for incidents.
- `ackbird watchdog`, `ackbird verify` (with an optional report-fetch
  command), `ackbird mail-classify` and `ackbird incident list|ack`.
- `ackbird doctor`: a read-only health check of the coordinator side.
- `ackbird bench`: local wait-path timing, labelled LOCAL.

**Security boundary** (docs/security-model.md)
- **Linux:**
  - a second, dedicated sshd for one system user;
  - a forced command, a read-only systemd mount namespace and IP BPF
    allow/deny;
  - install gates G1–G7, hash-pinned updates with rollback, and an exact
    uninstall.
- **macOS (experimental until verified on a fresh machine):**
  - a forced command on one marked authorized_keys block;
  - a generated Seatbelt profile, with the Python provider resolved at
    install time;
  - install gates M1–M6 and an exact uninstall.
- `ackbird selftest`: the daily boundary self-test through the restricted
  path:
  - integrity pins collected over the operator's normal route;
  - exit 0/1/2;
  - `--raise-incident` for the scheduled run.

**Sender tooling**
- Skills for Claude Code and Codex that teach the `ackbird emit` command
  form.
- `install/sender.sh` and `install/coordinator.sh`.

**Project**
- The documentation set (README in English and Japanese, docs/), a docs lint
  that checks every command shown against the CLI, and `tools/leak-check.py`:
  - a public pattern pack plus a private denylist;
  - tree, tarball and git history scans;
  - path names and symlink targets are scanned, binary files are hits, and
    a denylist term is never echoed.
- CI: Python 3.9 and 3.12 on Ubuntu, the Command Line Tools Python on macOS,
  and shellcheck.

**Known limits:** docs/security-model.md §2 and §4–§5. In short: the read
scope is the whole relay root, metadata stays visible on macOS, delivery is
at-least-once, and the macOS boundary has not yet been verified on a fresh
machine.

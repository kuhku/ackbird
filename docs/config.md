# ackbird configuration

The coordinator side reads one configuration file:

- `$ACKBIRD_CONFIG` when set;
- otherwise `~/.config/ackbird/config.toml`.

`ackbird watch` needs it. `ackbird relay open` uses it only to look up a
machine's `ssh_alias` when `--ssh-alias` is not given. `ackbird wait` and
`ackbird state` do not read it.

The state directory is not configured here. It comes from
`$ACKBIRD_STATE_DIR` (default `~/.local/state/ackbird`).

## 1. Format: a small TOML subset

The file is written by hand for now and parsed by ackbird's own reader
(`lib/ackbird/config.py`). Python 3.9 has no TOML parser and ackbird has no
dependencies, so only a deliberately small subset of TOML is accepted.

Anything outside the subset is an error with a line number, never silently
ignored. A file that ackbird accepts is also valid TOML.

| Accepted | Example |
|---|---|
| comments, from `#` to the end of the line (outside strings) | `# note` |
| table headers with bare dotted names | `[wake]`, `[secondary]`, `[machine.sender-a]` |
| `key = value` with a bare key (`A-Z a-z 0-9 _ -`) | `timeout_s = 10` |
| basic strings with the escapes `\"` `\\` `\uXXXX` (no escape may produce a control character) | `path = "/var/x"` |
| literal strings, with no escapes | `ssh_config = '~/.ssh/ackbird_config'` |
| decimal integers, optional sign, no leading zeros | `health_incident_s = 600` |
| booleans | `true`, `false` |

**Rejected:**
- control characters (U+0000–U+001F and U+007F) anywhere in a string,
  whether raw or written as an escape such as `\u0000`; this also rules out
  the `\n`, `\t` and `\r` escapes;
- a config file larger than 256 KiB;
- arrays and arrays of tables;
- inline tables;
- multi-line strings;
- floats;
- dates and times;
- quoted or dotted keys;
- top-level keys;
- duplicate keys or tables;
- unknown tables;
- unknown keys (so a typo is an error, not a default).

## 2. Tables and keys

### `[machine.<label>]`: one table per sender machine

`<label>` is the machine label that appears in event ids. It must match
`^[a-z0-9-]+$`.

| Key | Type | Required | Default | Meaning |
|---|---|---|---|---|
| `ssh_alias` | string | yes | — | Host alias in your ssh config that reaches the sender's restricted wait key (`^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`). |
| `boundary` | string | yes | — | `enforced` when the sender has the ackbird boundary installed; `none-TRIAL` when it does not (§3). There is no default, on purpose. |
| `ssh_config` | string | no | none | Passed as `ssh -F <path>`; `~` is expanded. |
| `ssh_command` | string | no | `ssh` | The ssh client: **a single program path or name, with no arguments and no whitespace**. Anything else is a config error. Tests point it at a fake. |
| `wait_timeout_s` | integer | no | 25 | `timeout_s` sent in the wait request, 1..60. Keep it below any proxy idle cut on the path. |
| `ssh_cap_s` | integer | no | 40 | Hard kill for one long-poll, more than `wait_timeout_s` and at most 600. |
| `ack_trial` | boolean | no | `false` | Only meaningful with `boundary = "none-TRIAL"`: `true` lets `ackbird watch` run **live** watches for this machine. Without it, a run with any live watch is refused (exit 2, a `trial_refused` log line, a `note` in the health file). Shadow watches are never affected. |
| `report_fetch` | string | no | none | Program path (one token, no arguments) that `ackbird verify` runs as `<report_fetch> <machine> <path>` to measure a report; it must print `{"sha256": ..., "lines": ...}` (docs/checks.md §4). Without it, reports are "unverified". |
| `admin_alias` | string | no | none | Host alias of the operator's **normal** ssh route to the machine. It is used only by `ackbird selftest --pin` and the daily N12 integrity check, to run the read-only collector. Never point it at the restricted wait key. |
| `platform` | string | no | `linux` | `linux` or `macos`; selects the boundary self-test. On macOS the alias logs in as the operator's own user, so `ssh -G` pins that user instead of `ackbird-wait`. |
| `profile_name` | string | no | `ackbird-wait` | macOS only: the `--profile-name` given to `install/macos/install-boundary.sh`. The self-test's collector uses it to find the payload and the authorized_keys block. |
| `health_incident_s` | integer | no | 300 | Failing for this long with active watches raises one incident. The same threshold applies to a failing wake adapter. |

**The watcher builds argv itself:**
`[ssh_command, -o BatchMode=yes, -o StrictHostKeyChecking=yes, (-F ssh_config), ssh_alias]`.
- `ssh_command` cannot carry arguments, and OpenSSH keeps the first value it
  sees for an option. So neither the command, nor the `-F` file, nor
  `~/.ssh/config` can override the hardening options.
- Whatever your ssh config says, the watcher never prompts and never accepts
  an unknown host key.
- A host-key or authentication failure disables the machine's watch until a
  human clears `disabled_reason` in `watch-health/<label>.json`.
- No remote command is sent. The forced command on the sender runs
  `ackbird wait`.

### `[secondary]`: the secondary route's listing (optional)

Only `ackbird reconcile`'s M1 check uses it (docs/checks.md §2). Without this
table, M1 reports "not-configured".

| Key | Type | Required | Default | Meaning |
|---|---|---|---|---|
| `list_command` | string | yes | — | Program path (one token, no arguments). It is run as `<list_command> list --since <ISO 8601>` and prints a JSON list of `{event_id, ...}`. |
| `timeout_s` | integer | no | 30 | 1..300 |

### `[wake]`: the wake adapter (spec/wake-adapter.md)

| Key | Type | Required | Default | Meaning |
|---|---|---|---|---|
| `adapter` | string | yes | — | `jsonl`, `exec`, `webhook` or `decision` |
| `timeout_s` | integer | no | 10 | 1..300. A slower adapter is killed, and that counts as a retry (75). |
| `path` | string | for `jsonl` | — | File that each batch is appended to as one line (fsynced, created 0600, never through a symlink); `-` means stdout and is valid only with `watch --loop`. |
| `command` | string | for `exec` | — | Command, split like a shell command line, that gets the batch on stdin. |
| `url` | string | for `webhook` | — | `https://…` (certificates verified). Plain `http://` is allowed only to a loopback host. |
| `secret_file` | string | for `webhook` | — | File with the HMAC secret: a regular file owned by you, mode 0600. It is never put on the command line. |

- **`decision`** puts the batch inside the decision JSON that
  `ackbird watch --once` prints. It is for host runtimes that consume that
  output directly, such as the Muse reference adapter in
  `adapters/wake-muse-hooks/`. It is refused with `--loop`.
- **Without a `[wake]` table**, shadow watches still work. A live run then
  records an adapter failure, and its wakes stay owed.

## 3. Trial mode (`boundary = "none-TRIAL"`)

`none-TRIAL` declares that the sender has **no** boundary: the polling key is
not confined. The label is mechanical, not advisory. Every watcher log line,
the machine's health file, every incident, the decision JSON and every wake
batch carry `"boundary": "none-TRIAL"`.

Use it to try ackbird out, never for real work.

**Trial guard:** `ackbird watch` refuses any run with a live watch on a
`none-TRIAL` machine unless that machine sets `ack_trial = true`. The
refusal exits 2, logs `trial_refused`, and puts a `note` in the health file.
Shadow watches run as usual.

## 4. Fully synthetic example

All names, paths and addresses below are placeholders. The two sender
machines would be reached through ssh aliases defined in `ssh_config`, for
example `HostName 192.0.2.10`.

<!-- example:begin -->
```toml
# ~/.config/ackbird/config.toml (example; every value is a placeholder)

[machine.sender-a]
ssh_alias = "ackbird-sender-a"          # Host block in the file below
ssh_config = "~/.ssh/ackbird_config"    # strict options + dedicated known_hosts
boundary = "enforced"
wait_timeout_s = 25
ssh_cap_s = 40

[machine.sender-b]
ssh_alias = "ackbird-sender-b"
ssh_config = "~/.ssh/ackbird_config"
boundary = "none-TRIAL"                 # trying it out: no boundary installed yet
health_incident_s = 600                 # this one sleeps a lot; allow 10 min

[wake]
adapter = "exec"
command = "/home/coordinator/bin/notify-me --channel relay"
timeout_s = 10
```
<!-- example:end -->

The tests parse this block (`tests/test_config.py`), so it stays valid.

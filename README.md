# ackbird

**Completion notices from coding agents on other machines, polled through a read-only SSH boundary.**

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![CI](https://github.com/kuhku/ackbird/actions/workflows/ci.yml/badge.svg)](https://github.com/kuhku/ackbird/actions/workflows/ci.yml)

[日本語版](README.ja.md) · **Status:** v0.1 (pre-release) · **License:** MIT

ackbird tells you when a coding agent on another machine has finished,
blocked, needs a decision or failed. You hand an agent a task on a "sender"
machine and walk away; when it is done, the agent writes one small notice
(an *envelope*) into an outbox next to its work. A *coordinator* machine
holds one long-poll open into that outbox over SSH, through a key that can
run nothing but a read-only wait program. When a notice appears, the
coordinator wakes whoever should act, through a *wake adapter*: a chat, a
script, a webhook or a file. It keeps re-waking and finally escalates until
someone acknowledges the notice.

## How it works

```mermaid
flowchart TB
  subgraph sender["Sender host"]
    agent["Agent"] -->|"ackbird emit"| outbox[("Outbox<br/>~/relay/#lt;relay#gt;/outbox/")]
    subgraph boundary["Boundary<br/>Linux: second sshd + systemd namespace<br/>macOS: forced command + Seatbelt"]
      wait["ackbird wait<br/>read-only long-poll"]
    end
    outbox --> wait
  end
  subgraph coordinator["Coordinator"]
    watch["ackbird watch"] --> state[("State dir<br/>claim / ack, dedup, incidents")]
    watch --> adapter["Wake adapter<br/>jsonl, exec, webhook, ..."]
  end
  wait -->|"restricted SSH key, forced command"| watch
  adapter --> human["You, a chat, a script or a webhook"]
```

## What it is, in one line each

- **Wake is an adapter.** ackbird decides what is owed. An adapter only hands
  it off, and an adapter's success never completes anything.
- **Mail is a fallback, never the wake channel.** An optional secondary route
  (for example a mail copy of each notice) is a second path for the record.
  It is classified and reconciled against the outbox, so a gap on either side
  is noticed, but waking always goes through the wake adapter.
- **At-least-once.** You may be woken twice for the same notice. You will not
  silently miss one: an event is done only when `ackbird state ack` records
  it, and until then the watcher re-wakes and escalates.
- **The polling key is worth little.** On a sender with the boundary
  installed, the coordinator's key can run one read-only long-poll and
  nothing else (docs/security-model.md).
- **No dependencies.** POSIX sh plus the Python 3.9+ standard library. There
  is no package to install in v0.1 (no pip, no pyproject): you clone the
  repository and run the role scripts.

## Quickstart: one machine, trial mode (about 10 minutes)

This runs sender and coordinator on the **same** machine, without the
security boundary. *Trial mode* is labelled mechanically: every log line,
health file, incident and wake batch says `"boundary": "none-TRIAL"`. Use it
to see the flow, never for real work. You need `git`, `python3` (3.9 or
newer), `ssh` and a running sshd that accepts your own key logins.

**1. Get the code and install both roles.**

```sh
git clone <repository-url> ackbird && cd ackbird
sh install/sender.sh --machine demo --no-skills --yes
sh install/coordinator.sh --wake jsonl --wake-path "$HOME/ackbird-wakes.jsonl"
export PATH="$HOME/.local/bin:$PATH"
```

`install/sender.sh` copies the CLI to `~/.local/lib/ackbird`, links
`~/.local/bin/ackbird` and creates the relay root `~/relay`.
`install/coordinator.sh` creates the state dir and a starter
`~/.config/ackbird/config.toml` whose wake adapter appends one JSON line per
wake to `~/ackbird-wakes.jsonl`.

**2. Create a polling key that can only run `ackbird wait`.**

```sh
mkdir -p ~/.ssh && chmod 700 ~/.ssh
ssh-keygen -t ed25519 -N '' -C ackbird-trial -f ~/.ssh/id_ackbird_trial
printf 'restrict,command="%s wait" %s\n' "$HOME/.local/bin/ackbird" \
  "$(cat ~/.ssh/id_ackbird_trial.pub)" >> ~/.ssh/authorized_keys
```

`command=` forces every session of this key into `ackbird wait`; `restrict`
turns off forwarding and terminals. It is still your own account without a
sandbox: that is what "trial" means.

**3. Give the coordinator an SSH alias for it.** Pin this machine's host key
in a dedicated known_hosts file; compare the fingerprint with
`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` (or the host key file of
the sshd you run, if it is not the system one) instead of accepting it
blindly. If your sshd listens on a port other than 22, add
`-p <port>` to `ssh-keyscan` and a `Port <port>` line to the Host block.
ssh expands `~` in the Host block from the account's passwd home, which is
where a normal account's `$HOME` points; if yours differs, use absolute paths
in the Host block.

```sh
ssh-keyscan -t ed25519 127.0.0.1 > ~/.ssh/ackbird_known_hosts
cat >> ~/.ssh/ackbird_config <<EOF
Host ackbird-demo
  HostName 127.0.0.1
  User $(id -un)
  IdentityFile ~/.ssh/id_ackbird_trial
  IdentitiesOnly yes
  BatchMode yes
  StrictHostKeyChecking yes
  UserKnownHostsFile ~/.ssh/ackbird_known_hosts
  GlobalKnownHostsFile /dev/null
  ControlMaster no
  ControlPath none
  ForwardAgent no
  ClearAllForwardings yes
EOF
cat >> ~/.config/ackbird/config.toml <<'EOF'

[machine.demo]
ssh_alias = "ackbird-demo"
ssh_config = "~/.ssh/ackbird_config"
boundary = "none-TRIAL"
ack_trial = true
EOF
ackbird doctor
```

`doctor` prints a WARN for the trial machine and should print no FAIL.

**4. Open a relay, let an "agent" finish, and watch.**

```sh
ackbird relay open 20990101-demo-01 --machine demo --owner me \
  --run run-01:agent-a --mode live --expires +1h
ackbird emit --relay 20990101-demo-01 --run run-01 --agent agent-a \
  --machine demo --owner me --kind completed --summary "hello from agent-a"
ackbird watch --once --machine demo --owner me
tail -n 1 ~/ackbird-wakes.jsonl
```

`ackbird emit` printed the event id, and the wake line names the same event.
Acknowledge it as a worker would (`verify` says `"ok": true`; the report is
`unverified` because this event has none):

```sh
ackbird state claim <event_id>
ackbird verify <event_id>
ackbird state ack <event_id> run-01 outbox
```

Run `ackbird watch --once --machine demo --owner me` again: it is silent,
after holding the long-poll open for up to 25 seconds (`wait_timeout_s`).
Without the ack, later runs re-wake at +3 min and +10 min, then escalate.

**Clean up** by removing the `ackbird-trial` line from
`~/.ssh/authorized_keys`, the `ackbird-demo` block from
`~/.ssh/ackbird_config`, and the `[machine.demo]` table from the config.

For real use, follow docs/setup.md: a separate sender, the security boundary,
and a scheduler for the watcher and the daily checks.

## Platform support

| Platform | Sender CLI and outbox | Coordinator | Security boundary |
|---|---|---|---|
| Linux (systemd ≥ 240, cgroup v2) | supported | supported | supported: `install/linux/install-boundary.sh` |
| macOS | supported | supported | **experimental** until it is verified on a fresh machine (V3): `install/macos/install-boundary.sh` |

Python 3.9 or newer everywhere; macOS's Command Line Tools Python 3.9 is
enough.

## Documentation

| Document | Contents |
|---|---|
| [docs/concept.md](docs/concept.md) | the problem, the design, what ackbird is not |
| [docs/setup.md](docs/setup.md) | the full walkthrough: coordinator, senders, both boundaries, scheduling, uninstall |
| [docs/operations.md](docs/operations.md) | incidents, doctor, reconcile, key rotation, updates, backup |
| [docs/adapters.md](docs/adapters.md) | the wake adapter contract, the bundled adapters, writing your own |
| [docs/config.md](docs/config.md) | the configuration file |
| [docs/checks.md](docs/checks.md) | mail-classify, reconcile, watchdog, verify, incident, selftest, doctor, bench |
| [docs/security-model.md](docs/security-model.md) | what the boundary protects, how, and its stated limits |
| [docs/protocol.md](docs/protocol.md) | the envelope, identifiers, delivery and state semantics (normative) |
| [spec/](spec/) | JSON Schemas, the wait protocol and the wake adapter contract (normative) |

## License

MIT. See [LICENSE](LICENSE).

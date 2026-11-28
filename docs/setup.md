# Setting up ackbird

This is the full walkthrough. For a ten-minute look at the flow on one
machine, see the README quickstart (trial mode).

Every name below is a placeholder:

| Placeholder | Meaning |
|---|---|
| `sender-a` | a sender's machine label |
| `coordinator` | the coordinator host |
| `192.0.2.10` | the sender's address |
| `192.0.2.50` | the coordinator's address |
| `<owner>` | whatever your wake adapter uses to route a wake (a chat id, a channel name, a person) |

## 1. Roles

| Role | Runs | Needs |
|---|---|---|
| **sender** | agents, `ackbird emit`, the outboxes under the relay root | Python ≥ 3.9, a local filesystem for the relay root, sshd |
| **coordinator** | `ackbird watch`, the state dir, the wake adapter, the daily checks | Python ≥ 3.9, ssh |

A coordinator can watch many senders. One machine can play both roles, as
in the quickstart.

No sshd on the sender yet? Install your OS's openssh-server package. ackbird
needs only your own key login on it.

Get the code on every machine:

```sh
git clone <repository-url> ackbird && cd ackbird
```

There is no package to install: the role scripts copy what they need.

## 2. The coordinator

```sh
sh install/coordinator.sh --wake jsonl --wake-path ~/ackbird-wakes.jsonl
sh install/sender.sh --cli-only          # puts the ackbird CLI on PATH here too
```

This writes:
- the state dir (`~/.local/state/ackbird`, 0700, or `$ACKBIRD_STATE_DIR`);
- a starter `~/.config/ackbird/config.toml` (or `$ACKBIRD_CONFIG`).

It never overwrites an existing config without `--force`.

**Choosing the wake adapter** (docs/adapters.md):

| Option | Effect |
|---|---|
| `--wake jsonl --wake-path <file>` | appends one JSON line per batch |
| `--wake exec --wake-command '<command>'` | runs your program with the batch on stdin |
| `--wake webhook --wake-url https://... --wake-secret-file <file>` | a signed POST; the secret file must be 0600 |
| `--wake decision` | for host runtimes that read `watch --once` output directly |

Check the result:

```sh
ackbird doctor
```

## 3. A sender

On the sender, as the user who runs the agents:

```sh
sh install/sender.sh --machine sender-a
```

This:
- copies the CLI to `~/.local/lib/ackbird` and links `~/.local/bin/ackbird`;
- creates the relay root `~/relay` (`--relay-root <dir>` for another one;
  it must be on a **local** filesystem, because `emit` relies on `flock`);
- places the boundary canary event that the self-test reads back;
- offers to install the sender skill for Claude Code and Codex, where
  `~/.claude` or `~/.codex` exists.

The skill teaches an agent the `ackbird emit` command form. Agents publish
with:

```sh
ackbird emit --relay <relay-id> --run <run-id> --agent <agent> \
  --machine sender-a --owner <owner> --kind completed \
  --summary "what was done" --report <path-to-report>
```

`--kind` is `completed`, `blocked`, `decision` or `error`.

## 4. The boundary

The boundary confines the coordinator's polling key on the sender. Read
docs/security-model.md first: it states what is and is not protected.

### 4.1 Linux (systemd ≥ 240, cgroup v2)

**Coordinator: make the polling key.**

```sh
mkdir -p ~/.ssh && chmod 700 ~/.ssh
ssh-keygen -t ed25519 -N '' -C ackbird-sender-a -f ~/.ssh/id_ackbird_sender-a
ssh-keygen -lf ~/.ssh/id_ackbird_sender-a.pub     # the key's fingerprint
```

**Sender: copy the `.pub` file over, then install as root.**

```sh
sudo bash install/linux/install-boundary.sh \
  --pubkey ./id_ackbird_sender-a.pub --fingerprint SHA256:<key fingerprint> \
  --listen 192.0.2.10:2222 --allow-src 192.0.2.50/32 \
  --sender-user <user who runs the agents> --relay-root /home/sender-a/relay
```

What the installer does:
- refuses to change anything unless the key's fingerprint matches;
- builds a second sshd (unit `ssh-ackbird-wait.service`) for the system user
  `ackbird-wait`;
- runs gates G1–G7, and on any failure stops the unit again;
- prints a RESULT block with the boundary's host key `FINGERPRINT`.

The main sshd is never touched.

**Coordinator: an ssh alias with the hardening options.** The self-test and
doctor check these options daily. Put this block in `~/.ssh/ackbird_config`:

```
Host ackbird-sender-a
  HostName 192.0.2.10
  Port 2222
  User ackbird-wait
  IdentityFile ~/.ssh/id_ackbird_sender-a
  IdentitiesOnly yes
  BatchMode yes
  StrictHostKeyChecking yes
  UserKnownHostsFile ~/.ssh/ackbird_known_hosts_sender-a
  GlobalKnownHostsFile /dev/null
  ControlMaster no
  ControlPath none
  ForwardAgent no
  ClearAllForwardings yes
```

**Coordinator: pin the boundary's host key.**
- Put it in that known_hosts file only after comparing it with the
  installer's `FINGERPRINT` over an independent channel (read it off the
  sender's console, for example).
- Nothing in ackbird ever accepts an unknown host key.

**Coordinator: configure the machine** in `config.toml` (docs/config.md):

```toml
[machine.sender-a]
ssh_alias = "ackbird-sender-a"
ssh_config = "~/.ssh/ackbird_config"
admin_alias = "sender-a-admin"     # your normal ssh route, used only by the self-test's collector
boundary = "enforced"
platform = "linux"
```

**Coordinator: pin the self-test, then run it once.**

```sh
ackbird selftest --machine sender-a --pin --fingerprint SHA256:<FINGERPRINT>
ackbird selftest --machine sender-a          # must end with result=intact
```

### 4.2 macOS (experimental)

macOS has one sshd, so the boundary is:
- a forced command on one marked `authorized_keys` block;
- a Seatbelt profile around the wait program.

No sudo is needed.

On the Mac, as the user who runs the agents:

```sh
sh install/macos/install-boundary.sh \
  --pubkey ./id_ackbird_sender-b.pub --fingerprint SHA256:<key fingerprint> \
  --relay-root /Users/example/relay --profile-name ackbird-wait --allow-src 192.0.2.50
```

What the installer does:
- resolves the real Python interpreter and its provider tree
  (docs/security-model.md §5);
- generates the profile;
- runs gates M1–M5;
- only then adds the key block, and gate M6 checks that nothing else in
  `authorized_keys` changed.

Its `FINGERPRINT` is the Mac's own sshd host key.

**On the coordinator:**
- The Host block is as in §4.1, but with `Port 22` and `User` set to the
  Mac's own user name.
- In `config.toml`, set `platform = "macos"`. Set `profile_name` only if you
  chose a name other than `ackbird-wait`.
- Then pin and run the self-test as in §4.1.

**A sleeping Mac** cannot answer:
- The watcher's polls time out, and the self-test reports INCONCLUSIVE, not
  a regression.
- Set `health_incident_s` higher for laptops.

### 4.3 Trial mode: no boundary

`boundary = "none-TRIAL"` declares that the sender has no boundary. The
polling key is then a plain forced-command line, as in the README
quickstart:

```
restrict,command="/home/sender-a/.local/bin/ackbird wait" ssh-ed25519 AAAA... ackbird-trial
```

The label is mechanical, not advisory:
- every log line, health file, incident and wake batch carries
  `"boundary": "none-TRIAL"`;
- doctor WARNs about it;
- the self-test reports trial machines INCONCLUSIVE;
- `ackbird watch` refuses live watches on such a machine unless its config
  sets `ack_trial = true`.

Use it to evaluate ackbird, never for real work.

## 5. Adding a machine

For each new sender:
1. §3 on the sender (`--machine <label>`; labels match `^[a-z0-9-]+$`).
2. §4.1 or §4.2: a new key, the boundary, the Host block, the
   `[machine.<label>]` table, the pin.
3. `ackbird doctor`, and `ackbird selftest --machine <label>` must say
   `result=intact`.
4. Add the machine to the scheduled jobs (§6).

## 6. Using it, and scheduling

**Per piece of delegated work, open a relay** on the coordinator before the
agent starts:

```sh
ackbird relay open 20990101-demo-01 --machine sender-a --owner <owner> \
  --run run-01:agent-a --mode live --expires +4h
```

When the work is done and acknowledged, close it:

```sh
ackbird relay close 20990101-demo-01
```

The watcher keeps polling for 10 minutes after the close, so a late event is
still found. `--mode` defaults to `shadow`: the watcher then only logs
`would_wake` and calls no adapter. Pass `--mode live` for real wakes.

**The watcher, one per (machine, owner), kept running by your supervisor.**
A systemd user unit, for example:

```
# ~/.config/systemd/user/ackbird-watch-sender-a.service
[Service]
ExecStart=%h/.local/bin/ackbird watch --loop --machine sender-a --owner <owner>
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
```

```sh
systemctl --user enable --now ackbird-watch-sender-a.service
```

On macOS, use a launchd agent with the same command. Alternatively, run
`ackbird watch --once --machine sender-a --owner <owner>` from cron every
minute. Each run is one long-poll of up to `wait_timeout_s` seconds.

**The daily jobs** run once a day on the coordinator. Run the self-test
before reconcile, so that a regression found today is reported today:

```
# crontab -e   (coordinator)
15 6 * * *  $HOME/.local/bin/ackbird selftest --machine sender-a --raise-incident
30 6 * * *  $HOME/.local/bin/ackbird reconcile
```

- **`selftest --raise-incident`** turns a boundary regression into a
  `boundary-regression-<label>` incident. Exit 2 (inconclusive) raises
  nothing, so alert on several inconclusive days in a row yourself.
- **`reconcile`** is the backstop. It finds:
  - expired watches;
  - stuck pending events;
  - missing secondary copies;
  - bad health;
  - unreported incidents;
  - late events after a close.

  It exits 1 when something should wake a human. Send its output somewhere
  other than the wake adapter, so it still works when the adapter is the
  broken part. `adapters/wake-muse-hooks/reconcile-daily.sh.template` is
  one example.
- **Optionally, `ackbird watchdog --relay <relay_id>`** at a relay's expiry
  reports a relay that never completed.

## 7. Uninstalling

| What | How |
|---|---|
| Linux boundary | `sudo bash install/linux/install-boundary.sh --uninstall` removes the unit, `/etc/ackbird`, the program copies, the read-only bind and the `ackbird-wait` user, and proves the main sshd unchanged. The canary is removed only when its recorded path checks out. |
| macOS boundary | `sh install/macos/install-boundary.sh --profile-name ackbird-wait --uninstall` removes exactly the marked `authorized_keys` block, the payload and the profile. It checks the file against the pre-install snapshot outside the block. |
| sender CLI and skills | delete `~/.local/lib/ackbird`, the `~/.local/bin/ackbird` link and `~/.claude/skills/ackbird-emit` / `~/.codex/skills/ackbird-emit`. The relay root holds your agents' notices: keep or delete it as you like. |
| coordinator | stop the watcher units and cron lines, then delete the state dir and `~/.config/ackbird/` (back them up first if you want the history: docs/operations.md §6). Remove the polling keys, Host blocks and pinned known_hosts files. |
| trial key | remove its `command="... ackbird wait"` line from `~/.ssh/authorized_keys`. |

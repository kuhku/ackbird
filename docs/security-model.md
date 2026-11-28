# ackbird security model

Status: the Linux boundary (build 5) and the macOS boundary (build 6). The
coordinator hardening notes follow in a later build.

## 1. What is being protected, and from what

The coordinator must poll every sender machine all day long. So it holds an
SSH key for each sender, and that key works without a human present. The
boundary exists so that **holding that key is worth as little as possible**.

**What the key must be able to do:** run one read-only long-poll
(`ackbird wait`) over that machine's relay outboxes.

**What it must not be able to do:**
- get a shell or run other programs;
- read or write anything else;
- forward connections;
- reach the network from the sender.

**The threats this addresses:**
- the polling key leaking off the coordinator (backups, logs, a copied
  config);
- a coordinator-side bug or misconfiguration sending odd requests;
- a later move of the watcher to another host or another operator.

## 2. Honest scope: what the boundary does NOT claim

- **A compromise of the coordinator itself is out of scope as long as other
  routes from the coordinator to the sender exist.**
  - If the coordinator also has an ordinary login to the sender (an admin
    key, a mesh-VPN SSH grant, a shared account), whoever controls the
    coordinator uses that route, not the polling key.
  - The boundary confines the **polling key's** sessions. It does not turn the
    coordinator into an untrusted host.
  - To make that claim, the operator must also remove or narrow the other
    routes. ackbird cannot do that for them.
- **The read scope is the whole relay root, not one outbox.**
  - The wait program itself only opens `<root>/<relay_id>/outbox/<event_id>.json`
    for regex-validated ids.
  - But the mount namespace binds the whole relay root read-only.
  - So if the wait program were subverted, everything under the relay root
    would be readable: briefs, reports, other relays' outboxes. Keep secrets
    out of the relay root.
- **Envelope content is untrusted agent text.** The boundary limits what the
  coordinator's key can do on the sender. It says nothing about what an agent
  writes into its envelopes. Consumers treat summaries and actions as data
  (`docs/protocol.md` §3.2).
- **The boundary is verified, not assumed.**
  - The installer's gates check the boundary once, at install time.
  - `ackbird selftest` checks it daily from the coordinator.
  - A system update can silently weaken parts of it (§4). That is what the
    daily test is for.

## 3. The Linux boundary (install/linux/install-boundary.sh)

Layers, from the network inwards. Each one alone would be weaker; together
they confine the polling key.

| Layer | Mechanism |
|---|---|
| Separate listener | A second sshd (unit `ssh-ackbird-wait.service`) with its own config, host key and authorized_keys under `/etc/ackbird`. It listens on a dedicated address and port. The main sshd (port 22, `/etc/ssh`, `ssh.service`/`ssh.socket`) is never edited, reloaded or restarted; gates G1 and G7 prove it. |
| One user, one key | `AllowUsers ackbird-wait`. A system user with no home (`/nonexistent`) and a shadow hash of `*`: no password can match it, but it is not a `!` lock, which `UsePAM no` would treat as "refuse public keys too". Exactly one key, verified against the operator's fingerprint before installation, with `restrict,from="<allow-src>",command="<wrapper>"`. |
| One program | `ForceCommand` and the user's login shell are both the root-owned wrapper `relay-wait-serve`. It ignores its arguments, the client's command and the client's environment (`env -i`), takes one of N flock slots, and execs the root-owned `wait.py` with the relay root from a root-owned config file. No shell, no sftp subsystem, no PTY (`PermitTTY no`), no forwarding (`DisableForwarding yes`), no user environment or rc files. |
| Read-only view | A systemd mount namespace for the unit (inherited by every session). `ProtectHome=tmpfs` hides `/home`. The relay root is bind-mounted read-only at `/srv/ackbird/relay`, the path the wrapper's config names. `ProtectSystem=strict`, `PrivateTmp`, `PrivateDevices`, and a private `/run` whose `/run/sshd` is a bind of an empty root-owned directory, so the main sshd's runtime dir is never shared. |
| No privilege gain | `NoNewPrivileges=yes`, `RestrictSUIDSGID`, `LockPersonality`, `ProtectKernel*`, `ProtectControlGroups`. |
| Network | `IPAddressAllow=<allow-src>` + `IPAddressDeny=any` (cgroup-BPF, systemd ≥ 240, cgroup v2). Only the coordinator's address reaches the port, and nothing started inside the unit can connect anywhere. This also blocks connections from the sender to itself, which is why the local positive control runs inside the namespace. |

**Install-time gates.** Each gate fails closed: the unit is stopped and the
installer exits 1 with an evidence directory.

| Gate | What it proves |
|---|---|
| G1 | The main sshd's listeners, socket unit, generator drop-ins and config hashes are byte-identical before and after. |
| G2 | The unit loads, verifies and runs, and its MainPID alone owns the port. |
| G3 | A wait request answers, with the wrapper run exactly as sshd runs it. |
| G4 | No egress probe connects. |
| G5 | Nothing outside the relay root is readable: a canary in the sender's home, `/etc/shadow`, the sender's `authorized_keys`. |
| G6 | Nothing in the relay root, nor the program directory, is writable. |
| G7 | The main `sshd -t` passes and `ssh.service` was never restarted. |

**Daily self-test.** `ackbird selftest --machine <label>` runs on the
coordinator. It checks:

| Check | What it checks |
|---|---|
| C0 | the client config |
| P1 | the pinned host key |
| POS | a positive control |
| N1 | a client command is ignored |
| N2 | a wrong key is refused |
| N4 | forwarding is refused |
| N5 | the canary event is readable |
| N8 | the dedicated user is refused on the main sshd |
| N12 | integrity: the hashes of every installed file, collected read-only over the operator's normal route and compared with pinned values |

It exits 0 (intact), 1 (regression) or 2 (inconclusive). Inconclusive is
never treated as intact.

**Operational requirements:**
- **The relay root must be on a local filesystem.** `ackbird emit`
  serialises sequence numbers with `flock`, which network and sync
  filesystems may not honour. The installers refuse the network filesystems
  they can recognise.
- **The coordinator pins the boundary's host key** in a dedicated known_hosts
  file, after comparing it with the installer's `FINGERPRINT` line over an
  independent channel. Nothing in ackbird ever accepts an unknown host key.
- **Trial mode** (`boundary = "none-TRIAL"`) means none of the above exists.
  It is labelled everywhere. `ackbird watch` refuses live watches on such a
  machine unless `ack_trial = true`.

## 4. Known limits of the Linux boundary

- **systemd and kernel features carry the namespace and network layers.**
  An old systemd, cgroup v1, or a distribution that disables IP BPF weakens
  them. The installer checks for systemd ≥ 240 and cgroup v2; the gates and
  the daily test check the effect.
- **The ssh client config on the coordinator is part of the boundary's
  correctness.** C0 checks it daily, because a drifted alias (for example,
  user or port changed) would send the probes to a real shell.
- **Updates of the program copies are an operator action.**
  `install/linux/update-boundary.sh` takes hash pins, keeps `.prev` copies,
  reruns gates G2, G3, G5 and G6, and rolls back on failure. After an
  update, re-pin the self-test (`--pin`).

## 5. The macOS boundary (install/macos/install-boundary.sh)

**macOS has one sshd.** There is no second listener and no dedicated user.
The restricted key logs in as the operator's own account, and the boundary
is entirely:
- the forced command on that one key line;
- a Seatbelt profile around the wait program.

The main sshd's configuration is never touched.

| Layer | Mechanism |
|---|---|
| One key, one program | ONE marked block in `~/.ssh/authorized_keys`: `restrict[,from="<allow-src>"],command="<payload>/relay-wait-serve" <key>`, delimited by `# >>> ackbird-wait <name>` / `# <<< ackbird-wait <name>`. `restrict` disables forwarding, PTY, agent and X11. The installer verifies the key's fingerprint before any change and adds the block only after the sandbox gates pass. It then proves the invariant: nothing outside the block changes, except a single terminating newline added when the file lacks one. Edits hold a lock and re-check the file just before committing, so a concurrent change is never overwritten. A re-run converges the block in place. |
| Clean launch | The launcher ignores its arguments, `SSH_ORIGINAL_COMMAND` and the client's environment (sshd may pass `LANG`/`LC_*`): it starts the sandbox under `env -i` with three fixed values. |
| Seatbelt | `sandbox-exec -f <payload>/<name>.sb`, generated from `install/macos/ackbird-wait.sb.template`: `deny default`; reads of the Python runtime, the payload and **the outbox contents only**; no writes, no network, no `fork`. Two lessons from the live build are built in: no `{n}` regex quantifiers (they silently never match), and an explicit deny of core-file creation under `/cores/`. |
| Python provider | The launcher execs the interpreter the installer resolved (`xcrun -f python3`, then its real path), never the `/usr/bin/python3` xcrun shim. The profile allows reading that interpreter's **provider tree**, read-only (see below). |
| Concurrency and root | `relay-wait-serve.py` takes one of N `fcntl` slots (exit 75 busy, 70 broken), like Linux. It reads the relay root from its own `serve.conf`, never from the request. |

**Why the profile allows reading the Python provider tree.**
- On macOS, `/usr/bin/python3` is a shim. It loads `libxcrun` and runs the
  python3 of the active developer directory: the Command Line Tools, or an
  Xcode, which may sit on an external volume.
- Under `deny default` that chain cannot load. On a real Mac the
  positive-control gate M1 failed closed exactly there.
- So the installer:
  - resolves the real interpreter once (`DEVELOPER_DIR` is honoured when
    set);
  - records it in `serve.conf`;
  - makes the launcher exec it directly;
  - allows `file-read*` on the narrowest tree it loads from:
    - the Xcode `Contents/Developer` directory;
    - or `/Library/Developer/CommandLineTools`;
    - or the framework or prefix of a python.org/Homebrew install.
- The allow is read-only, and exec stays limited to the interpreter itself
  and its own framework.
- The installer refuses a provider tree that is a whole volume, a top-level
  system directory, or a tree that contains the home, the relay root or the
  payload.
- The resolved path and the provider are pinned by the self-test (N12). A
  developer-tools update that moves them is therefore reported until you
  re-run the installer and re-pin.

**Stated limits:**
- **Metadata stays visible.** `bsd.sb` lets every process `stat` any path,
  so names, sizes and times of files (including in the relay root and the
  home directory) are visible to a subverted wait program. Contents are not.
- **No uid separation.** The wait program runs as the operator's own user.
  The profile is the only thing between it and the rest of that account.
  The operator can also edit the payload and the profile; the daily
  self-test's S1/N12 checks catch such changes, they do not prevent them.
- **`sandbox-exec` is deprecated by Apple.** It still works on current
  macOS, but a future release may change or remove it.
  - After every macOS update, re-run the installer (its gates M1–M6 re-test
    the sandbox), then re-pin: `ackbird selftest --machine <label> --pin`.
  - The daily N12 check flags a changed `bsd.sb`/`system.sb`, Python or
    `sandbox-exec` as a regression until that is done.
- **Shell startup files run before the forced command:** `/etc/zshenv`,
  `~/.zshenv`, `~/.ssh/rc`. They are pinned by the self-test (N12), but they
  are part of the trusted base.
- **A sleeping Mac cannot answer.**
  - With the lid closed or the machine asleep, the watcher's long-polls time
    out and the self-test's positive control is INCONCLUSIVE (exit 2), not a
    regression.
  - The per-machine `health_incident_s` threshold decides when a long outage
    becomes an incident. Set it higher for laptops.

**Install-time gates** (the first failure stops the run, and the key is never
added):

| Gate | What it proves |
|---|---|
| M1 | The real chain (launcher → sandbox → serve → wait) returns the positive canaries. |
| M2 | A client command, arguments and a hostile environment are ignored. |
| M3 | From inside the sandbox, these reads are denied: a report outside the outbox, `~/.ssh/authorized_keys`, the canary behind a symlinked outbox, and the install state. |
| M4 | Writes are denied: outbox, payload, `/cores`, `~/.ssh`. |
| M5 | The installed payload equals the staged and generated copies. |
| M6 | authorized_keys changed by exactly our block: nothing outside the block changes, except a single terminating newline added when the file lacks one. |

**Uninstall** removes exactly the block, the payload and the profile, and
compares authorized_keys with the pre-install snapshot.

**Daily self-test** (`ackbird selftest --machine <label>` with
`platform = "macos"`):

| Check | What it checks |
|---|---|
| S0 | ssh -G |
| P1 | the host key pin |
| POS | positive control |
| S1 | payload hashes over the normal route |
| N1 | a command is ignored |
| N2 | a wrong key is refused |
| N5 | the positive canary is readable |
| N7 | Seatbelt: the symlinked-outbox canary never returns and the outside report marker never appears. Separately, an sshd-behaviour leg that is not Seatbelt evidence: no sftp session starts. |
| N12 | runtime, startup files, sshd config, authorized_keys fingerprints and our block |

## 6. Scheduling the daily self-test

Run `ackbird selftest --machine <label> --raise-incident` once a day per
sender:
- On a regression (exit 1) it writes one `boundary-regression-<label>`
  incident. Reconcile I1 treats that incident as wake-worthy.
- It never touches the watcher's `disabled_reason`. Disabling a machine
  after a regression is the operator's decision.
- An INCONCLUSIVE result (exit 2) raises nothing. Have the scheduler treat
  several consecutive exit-2 days as a health problem of its own.
- The reconcile daily run then reports the incident every day until a human
  runs `ackbird incident ack`. Schedule the self-test before reconcile.

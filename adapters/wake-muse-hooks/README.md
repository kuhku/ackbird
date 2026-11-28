# wake-muse-hooks: reference adapter (EXAMPLE, Muse only)

**This directory is an example for one specific host: the Muse hook
runtime.** It is not needed anywhere else. On other hosts, use the `jsonl`,
`exec` or `webhook` adapters (`spec/wake-adapter.md`).

Every value here is a `{{PLACEHOLDER}}`. Nothing in this directory refers to
a real chat, machine, account or path.

## How it fits

A Muse hook is a script that the runtime runs every few seconds. The script
ends by calling one of two runtime functions:
- `wake "<reason>" "<payload>"` starts a turn in one fixed chat;
- `silent "<reason>" "<payload>"` does nothing.

Because a hook always delivers to **one fixed chat**, you install one hook
per (machine, owner) pair.

- The rendered `relay-watch-hook.sh` runs
  `ackbird watch --once --machine M --owner O` with the config's
  `[wake] adapter = "decision"`.
- The watcher prints one decision JSON line. For a wake, that line carries
  the wake batch.
- The script passes `decision: wake` to the runtime's `wake`, with the batch
  as the payload. Anything else becomes `silent`.
- **Printing the decision is the hand-off.** The watcher records the wakes
  (`note-wake`) right after printing.
  - This is correct only because this runtime turns the printed decision
    into a queued chat turn synchronously.
  - If the script dies after the print, the wake is lost **for this round
    only**. The event stays pending, and the re-wake ladder (+180 s, +600 s)
    and escalation still fire, because only `ackbird state ack` completes an
    event.

## Files

| File | What it is |
|---|---|
| `relay-watch-hook.sh.template` | The hook script, with placeholders. It has no dependencies beyond `sh` and `python3`; no jq. |
| `hook-definition.json.template` | The hook definition: id, script path, prompt, poll interval, delivery to the owner's chat. |
| `worker-prompt.md` | The worker prompt: claim → verify → act → ack, following `spec/wake-adapter.md` §5. |
| `reconcile-daily.sh.template` | A daily hook that runs `ackbird reconcile` once per local day and wakes a chat with its findings. This is the **second incident route** (reconcile I1/H1, `docs/checks.md` §2): it does not use the wake adapter. Placeholders: `{{HOOK_RUNTIME_LIB}}`, `{{ACKBIRD_BIN}}`, `{{ACKBIRD_STATE_DIR}}`, `{{ACKBIRD_CONFIG}}`, `{{RECONCILE_STATE_FILE}}`, `{{TZ}}`. Map your runtime's dry-run flag to `ACKBIRD_DRY_RUN=1`. Deliver it to a chat a human reads daily. |

## Rendering (by hand, for now)

1. Copy the script template. Replace these placeholders:
   - `{{HOOK_RUNTIME_LIB}}`
   - `{{ACKBIRD_BIN}}`
   - `{{ACKBIRD_STATE_DIR}}`
   - `{{ACKBIRD_CONFIG}}`
   - `{{MACHINE}}`
   - `{{OWNER}}`

   Then make it executable.
2. Render `worker-prompt.md` (the text below its `---` line). Translate it
   if your chat is not in English. JSON-escape it into the definition's
   `"prompt"`.
3. Fill in the rest of the definition:
   - `{{OWNER_SHORT}}`: a short, file-name-safe form of the owner;
   - `{{HOOK_SCRIPT_PATH}}`;
   - `{{LOCALE}}`.
4. Keep `script_timeout_secs` (60) above the machine's `ssh_cap_s` (default
   40) plus a few seconds of state work.
5. Open relays with `ackbird relay open ... --owner <the same OWNER>`.
   Watches for other owners are ignored by this hook.

Incidents for this (machine, owner) arrive in the same batches. A separate
incidents hook is not needed for them.

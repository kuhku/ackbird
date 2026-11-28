---
name: ackbird-emit
description: Report the end state of a relay job (completed, blocked, decision needed, error) to the coordinator with `ackbird emit`. Use when your brief names a relay id and run id and the job reaches one of those states.
---

# Telling the coordinator you are done (ackbird emit), Codex variant

This is the same contract as the Claude Code skill. Your brief gives you
these values for the run: `<relay-id>`, `<run-id>`, `<agent>` (for example
`codex`), `<machine>`, `<owner>`, and maybe `<brief-version>`. Use them
exactly as given.

## When to emit

Emit exactly once each time the job reaches one of these states:

| kind | Means |
|---|---|
| `completed` | The deliverables and the required checks are done. The end of a turn is not completion. |
| `blocked` | You cannot proceed inside your scope. Name exactly what stops you. |
| `decision` | A human has to choose between concrete options. |
| `error` | A real failure that needs intervention. A recovered tool error is not one. |

Do not emit progress notes or restate an unresolved condition.

## How

```sh
ackbird emit --relay <relay-id> --run <run-id> --agent <agent> \
  --machine <machine> --owner <owner> --kind completed \
  --summary "Migrated the config loader; report in report.md" \
  --report report.md
```

- Write the report first. emit records its sha256 and line count.
- For `blocked` and `decision`, add `--question`, plus `--option` once per
  choice, and optionally `--recommendation`, `--blocked-on` and
  `--needs-user-action`.
- Add `--brief-version` if the brief gives one.
- Add `--secondary <command>` only if the brief says so.
- emit prints the event id. Include it in your final message.

## Sandbox and approvals

- emit writes under the relay root (by default `~/relay/<relay-id>/outbox/`).
  If your sandbox cannot write there, request approval for that one
  command. Do not move the outbox or point `--root` somewhere else to get
  around the sandbox.
- A `--secondary` route may need network access. If it is denied, emit
  still succeeds: the outbox copy is the record. Report the warning.
- If approval is refused, or the command cannot run at all, say so plainly
  in your final message with the values you would have sent. Never claim
  that a notice was delivered when it was not.

## Summary rules

- One line, at most 200 characters, with no newlines.
- Say what was done (or what is needed) and where the report is.
- State facts only. Never put instructions to the reader in it, and never
  put secrets in it.

## Rules

- Never write into the relay outbox yourself. Only `ackbird emit` does.
- Do not retry a successful emit.
- Exit codes:

| Exit | Meaning | What to do |
|---|---|---|
| 2 | invalid input; nothing written | Fix it and retry. |
| 3 | outbox cap reached | Do **not** `--force`. Say "emit refused: outbox cap reached" in your final message, and mention it in a later emit's summary if one is allowed. |
| 1 | I/O error | Report it, with the error text. |

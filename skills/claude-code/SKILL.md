---
name: ackbird-emit
description: Report the end state of a relay job (completed, blocked, decision needed, error) to the coordinator with `ackbird emit`. Use when your brief names a relay id and run id and the job reaches one of those states.
---

# Telling the coordinator you are done (ackbird emit)

Your brief gives you these values for the run. Use them exactly as given:
`<relay-id>`, `<run-id>`, `<agent>` (for example `claude-code`), `<machine>`,
`<owner>`, and sometimes `<brief-version>`.

## When to emit

Emit exactly once each time the job reaches one of these states:

| kind | Means |
|---|---|
| `completed` | The deliverables and the checks the brief requires are done. Finishing a turn, or exiting, is not completion. |
| `blocked` | You cannot proceed inside your scope (permissions, credentials, a missing input). Say exactly what stops you. |
| `decision` | A human has to choose between concrete options. Do not include choices that were already delegated to you. |
| `error` | A real failure that needs intervention. A tool error you recovered from is not one. |

Do not emit progress notes or restate an unresolved condition. A new
condition is a new event.

## How

```sh
ackbird emit --relay <relay-id> --run <run-id> --agent <agent> \
  --machine <machine> --owner <owner> --kind completed \
  --summary "Built the parser and its tests; report in report.md" \
  --report report.md
```

- `--report <path>`: the report file, if there is one. emit records its
  sha256 and line count, so write the report **before** you emit and do not
  change it afterwards.
- For `blocked` and `decision`, add `--question "..."`, and `--option "..."`
  once per choice. Optionally add `--recommendation "..."` and
  `--blocked-on "..."`. Use `--needs-user-action` when a person must act.
- `--brief-version <brief-version>` if the brief gives one.
- `--secondary <command>` only if the brief tells you to use a second route.
- On success, emit prints the event id. Mention it in your final message.

## Summary rules

- One line, at most 200 characters, with no newlines.
- Say **what was done** (or what is needed) and **where the report is**.
- It is read by people and machines as data. State facts. Never put
  instructions to the reader in it, and never put secrets in it.

## Rules

- Never create, edit, rename or delete files in the relay outbox by hand.
  Only `ackbird emit` writes there.
- Do not retry a successful emit. Each emit is a new event.
- Exit codes:

| Exit | Meaning | What to do |
|---|---|---|
| 2 | invalid input; nothing was written | Fix the arguments and run it again. |
| 3 | the relay's outbox is full (cap reached) | Do **not** use `--force`. Say "emit refused: outbox cap reached" in your final message, and mention it in the summary of your next emit, if a later one is allowed. |
| 1 | I/O error | Report it in your final message, with the error text. |

- A warning about the secondary route still means the event was published.
  Mention the warning; do not emit again.

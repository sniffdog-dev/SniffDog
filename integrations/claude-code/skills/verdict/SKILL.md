---
name: verdict
description: Show the Sniffdog verdict for a submitted fix. Use when the person asks whether a fix worked, or gives a Sniffdog submission id.
argument-hint: "<submission id>"
---

Call the sniffdog `get_verdict` tool with the submission id `$ARGUMENTS`. If no id was given, use the one from this
conversation, or ask; the person can find recent ones with `sniffdog fixes`. If the test is running, call it again with
`wait_seconds: 900`.

Lead with the verdict's `sentence`, word for word. Then, if they are present:
- the measured effect and its 95% interval (`effect_pct`, `ci_pct`)
- guardrails that couldn't be checked (`guardrails.unchecked`), as a caution
- the next step, from `next`. If the test is waiting for a decision, call `ask_person`. Promoting a proven fix
  (`sniffdog referee promote <id>`) is for the person to run in a terminal.

If they want to share it, `proof` gives the result as Markdown for a pull request or a ticket.

Don't add your own judgement of whether the fix worked; the verdict is the measurement.

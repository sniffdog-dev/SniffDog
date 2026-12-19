---
name: prove-fix
description: Use when you are about to fix a problem in a running Kubernetes workload (a crash loop, OOM kills, high error rate or latency, a bad image or env var, wrong resource limits). Sends the fix to the Sniffdog referee, which tests it on a copy of the workload against an unchanged copy where that is possible, instead of changing the live cluster with kubectl or helm.
argument-hint: "[what's wrong, e.g. checkout is OOMKilled in shop]"
---

# Prove the fix before it ships

A fix that looks right can still do nothing, or make things worse. Sniffdog tests it on a copy of the
workload, next to an unchanged copy, and reports what it actually did. Both copies take live traffic. The
deployment itself changes only after a person approves a proven fix.

$ARGUMENTS

## 1. Find the cause (read-only)

Call `what_died` and `what_changed`, then `check_workload` for the deployment: its settings and metrics, what was already
tried on it, and whether a fix can be tested here. Use `kubectl get`, `describe`, `logs` and `top` for what is still
missing. Do not change anything yet. Name the deployment, its namespace, the container, and the one change you believe
fixes it.

- `already_tried` shows this change was not proven, or made things worse: don't submit it again. Look elsewhere.
- `on_it_now` shows a teammate on this workload: tell the person before going further, and read the room if there is one.
- `team_notes` are facts teammates shared. Follow the ones that limit what may be done here; ask if one looks out of date.
- `fix_can_be_tested_on_a_copy` is false: tell the person why (`why_not`) before going further.

## 2. Write the fix

Sniffdog tests these on a copy of the deployment first:

- `change`, per container: `image`, `env` (`null` unsets), `resources` (`limits` and `requests`), `command`, `args`, `probes`
- `rollback`: `{}` for the previous revision, or `{"revision": 4}`
- `scheduling`: where the pods may run

These can't be tried on a copy: `strategy`, `service`, `configmap` (read only by this workload), `network_policy` (selecting
only this workload) and `quota` (which covers the whole namespace). Approving one applies it to the cluster itself. Sniffdog
checks it before and after and undoes it if it does not help. Tell the person this before asking them.

For anything else (scaling, Helm values beyond these), say Sniffdog can't test it, and offer the undo timer instead:
`sniffdog try --detach -- <command>` makes the change after the person allows it, and what it changes in Deployments,
StatefulSets, DaemonSets, ConfigMaps, Services and autoscalers reverts by itself unless they keep it. That is a way back,
not a proof: don't call it one. Don't force a fix into the wrong shape.

If it changes a **memory limit**, call `backtest` first. `buys_time` means a leak: say so, and don't offer the higher limit as
the fix. If the result of `submit_fix` has `scars` or a `backtest` warning, tell the person before asking them anything.

Pass `sure_pct` to `submit_fix`: how sure you are that the test will prove it. If `your_record` comes back, tell the person how often
you were right when you were this sure, in one sentence.

## 3. Predict what it changes

Pick the one metric the fix should move, which way, and by at least how much. It must be one `check_workload` lists under
`can_claim`. This is fixed at submission and the verdict is judged against it, so be honest rather than generous:

| Problem | metric | direction |
|---|---|---|
| OOM kills, memory pressure | `memory_usage` or `restart_count` | `down` |
| crash loop | `restart_count` | `down` |
| 5xx errors | `error_rate` | `down` |
| slow requests | `p99_latency` | `down` |
| CPU throttling | `cpu_throttled_pct` | `down` |
| failing readiness | `readiness_failures` | `down` |

`memory_usage` is memory in use as a percentage of the limit, so it falls when the limit is raised;
`memory_working_set` is the raw amount, for fixes that should make the app itself use less.
`min_effect_pct` is the smallest effect you'd call a fix (15 is a sensible default).

## 4. Submit it

Call the `submit_fix` tool from the sniffdog MCP server:

```json
{
  "workload": {"namespace": "shop", "deployment": "checkout"},
  "change": [{"container": "app", "resources": {"limits": {"memory": "512Mi"}}}],
  "claim": {"metric": "memory_usage", "direction": "down", "min_effect_pct": 15},
  "incident": {"summary": "checkout OOMKilled 14 times in the last hour"}
}
```

If the result is `blocked`, read the reason to the person. It means Sniffdog can't test this fix safely
on a copy (for example, there is no metric data for the claim). Don't work around it by applying the
change directly.

## 5. Put it to the person

Say what you found and the change you submitted, in one or two sentences. Then call `ask_person` with the submission id.
For a test on a copy they see the exact change in a dialog and decide whether to run it: the copies take live traffic and
the deployment itself isn't changed. A change that can't be tried on a copy is never approved in a chat: give them the
command for their own terminal.

- They choose **Run the test**: go on to step 6.
- **Not now** or a closed dialog: stop there. Don't ask again.
- **Reject**: take the reason seriously; ask what they would rather do.
- The result says a **teammate must sign off first** (a team rule): call `request_signoff` with the submission id and one
  sentence on why this fix, with `wait_seconds: 900` if the person wants to wait. Once it is signed, call `ask_person` again.
- The result says they could not be asked here (or the tool doesn't exist): give them the command for their own terminal,
  `sniffdog referee approve <id>`.

Never run `approve` or `promote` yourself. Those are the person's decisions: the commands refuse to run from an agent's
shell.

## 6. Report the verdict

Call `get_verdict` with the id and `wait_seconds: 900`; a test needs at least three one-minute readings once its copies
are up. Quote its `sentence` first. Then the effect and its 95% interval, and any guardrail it couldn't check.

- **proven**: the fix worked. Promoting it is the person's call, in a terminal: `sniffdog referee promote <id>`. If the
  workload's manifests live in this repository, offer to make the same change there and put the output of `proof` in the
  pull request.
- **not proven**: the fix didn't move the metric enough. Go back to step 1; the cause may be elsewhere.
- **made things worse**: say so plainly, and whether it was undone or is still applied.
- **improved** or **not improved**: a change checked before and after, not on a copy. Never call it proven.
- **resolved**: the original trouble is gone.
- **couldn't tell**: not enough data. Say what's missing.

Don't say a fix is proven unless the verdict says so, or that the trouble is fixed unless it says resolved.

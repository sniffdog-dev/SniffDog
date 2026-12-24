---
name: triage
description: Use when the person asks what is wrong in a Kubernetes cluster, what broke or restarted overnight, why a workload keeps crashing or got slow, or what is about to break. Finds the cause from what died, what changed before it and the workload's metrics, without changing anything.
argument-hint: "[a workload or symptom, e.g. checkout is slow; blank for the whole cluster]"
---

# Find out what is wrong

Read-only: nothing in this skill changes the cluster.

$ARGUMENTS

1. Call `what_died` (add the namespace if you were given one). It already has the cause, what changed before it, the
   last log line and whether it happened before. Nothing died? Say so, then look at `heading_for_trouble`.
   Pods that stay Pending, names that don't resolve, traffic that doesn't arrive, or several workloads failing at once:
   call `check_cluster` too. What it lists as `not_checked` is not fine, only unknown.
2. Call `what_changed` for the hours before the first failure. A change shortly before it is the first suspect. Was it a
   rollout? `was_it_me` answers that from the metrics.
3. For the workload that matters most, call `check_workload`: settings, metrics now and an hour ago, and what was
   already tried on it.
4. Only if the cause is still open, read logs, events and the previous container's output with `kubectl`, or hand that
   to the `sniffdog:investigator` agent so the logs stay out of this conversation.

Then tell the person:
- **What is wrong**, in one sentence, worst first.
- **Why you think so**: the evidence, quoted (a log line, a number, a change and its time).
- **What you are not sure of**, and what would settle it.
- **What to do next.** If a change to the workload or a rollback would fix it, offer `/sniffdog:prove-fix`.

A cause you could not back with evidence is a guess: call it one. If a tool says there is no cluster or no metrics, pass
on its sentence; it says what to fix.

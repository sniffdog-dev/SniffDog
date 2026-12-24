---
name: practice
description: Use when the person wants to try Sniffdog, see how Claude's Kubernetes fixes get tested, or learn the loop, and nothing is broken right now. Sets up a real practice incident in its own namespace, then walks the whole loop with them - investigate, propose a fix, test it on a copy on live traffic, read the verdict - and removes it at the end.
argument-hint: "[optional: stop, to remove the practice incident]"
---

# A practice incident, start to verdict

The person wants to see Sniffdog work and nothing is broken. Give them a real incident to fix, in its own namespace,
and go through the same loop as a real one. It takes about ten minutes, most of it the live-traffic test.

$ARGUMENTS

If the person asked to stop or remove it, call `practice` with action "stop" and say what was removed. Stop there.

## 1. Set it up

Tell the person in one sentence what will happen: a namespace called `sniffdog-practice` gets a small checkout
service with a problem in it, and a caller sending it traffic; nothing else in the cluster is touched. Then call
`practice` with action "start".

- If it returns an error (often: no permission to create a namespace), tell them what it says and stop.
- Wait about a minute for the pods to start and for memory readings to appear. Use the time to say what comes next.

## 2. Investigate it for real

Treat it like an incident you have not seen. Don't guess the answer from this skill. Call `check_workload` for
`sniffdog-practice/checkout`, read the pod logs and describe the deployment with kubectl (read-only), and look at
memory. Say what you find with the evidence (the log line, the number).

## 3. Propose the fix, and say what it should do

Write the fix as a container change and submit it with `submit_fix`, the same way as `prove-fix`:

- the change you believe fixes the cause, not the symptom. Raising the memory limit moves a "% of the limit" metric
  by itself, and the verdict will say so. Fix the cause if you can see it.
- a claim on the one metric it should move, which way, and by how much, from what you measured
- `sure_pct`: how sure you are

## 4. The person tests it

Call `ask_person` with the submission id. They see the exact change in a dialog and decide there; if the result says it could
not be shown, give them the command it names for their terminal. The test runs on a copy next to an unchanged copy, both
taking live traffic. The checkout deployment itself does not change. Tell them it takes a few minutes.

## 5. Read the verdict together

Call `get_verdict` (and `proof` if they want the details). Explain it in plain words: proven, not proven, or made
things worse; the effect and its interval; and what "the deployment was not changed" means. If it was proven, say that
in a real incident this is where they would ship it (`sniffdog referee promote <id>`), and offer to do that here.

## 6. Clean up

Offer to remove the practice incident (`practice` with action "stop"). Then, in one sentence, say what they can do next
on their own services: describe a symptom, or paste an alert.

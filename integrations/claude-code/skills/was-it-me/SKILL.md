---
name: was-it-me
description: Find out whether a deploy caused an incident. Use when someone asks "was it my deploy?", "did my change break this?", "what caused this spike?", or is about to roll back on a hunch. Gives an alibi or a case, with the evidence. Read-only.
argument-hint: "<namespace/deployment> [what is suffering, if it is another workload]"
---

Someone wants to know whether a deploy did it: $ARGUMENTS

1. If you don't know the namespace and deployment, get them from the conversation, the repository's manifests or
   `kubectl get deploy -A`. Ask only if several fit.
2. Call `was_it_me`. If something else is suffering, pass it as `symptom`.
3. Lead with its `sentence`, word for word. Then the evidence, shortest first. Then `other_suspects`, if any.
4. Say what it can't see (`limits`), in one sentence.

What each verdict allows you to say:
- **alibi**: the deploy did not start it. This is the only one that clears anyone.
- **suspect**: a case, not a conviction. With a side-by-side comparison it is strong; on timing alone it is a coincidence until
  shown otherwise. Offer `/sniffdog:prove-fix` with the previous image: that test settles it.
- **points_away**: look at what old and new pods share first. Never call it an alibi.
- **cant_tell**, **nothing_wrong**: say exactly that.

This is about a change, not a person. Don't name who to blame.

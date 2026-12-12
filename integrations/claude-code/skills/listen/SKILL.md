---
name: listen
description: Play production as sound. Twenty seconds for a workload's last hours, or a fix's test in stereo with one copy in each ear. Use when the person wants to hear a service, or asks what their night sounded like.
argument-hint: "<namespace/deployment> [hours] | <submission id>"
---

The person wants to hear: $ARGUMENTS

1. Call `listen`: with `namespace`, `deployment` and `hours` for a workload, or with `test` for a fix's test.
2. Before they ask, tell them in two lines how to hear it:
   - a workload: the beat is traffic, the note is latency (higher is slower), sourness is errors, a thud is a death
   - a test: left ear without the fix, right ear with it. Headphones.
3. Then say what to listen for, from `listen_for`: the second in the sound, and the real time it stands for.
4. If `playing` is false, this machine has no player: give them the `file`.

A sound is a way to notice, not a finding. If they hear something, look it up (`check_workload`, `was_it_me`) before calling it a
problem. For a running test, what they hear is not the verdict.

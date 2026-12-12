---
name: handoff
description: Hand the incident or fix being worked on in this session to a teammate, with everything learned so far, so they and their Claude go on from here. Use when the person says to hand this to someone, is going off shift, or asks a colleague to take over. Needs the Sniffdog Team plan.
argument-hint: "<@teammate> [what to stress]"
---

Hand this session's work to a teammate: $ARGUMENTS

1. Write the summary from what this session actually saw. A reader who was not here must be able to continue:
   - **What is wrong**: the workload, the symptom, since when.
   - **Evidence**: the log lines, numbers and times that matter, quoted.
   - **Ruled out**, and what ruled it out. This saves them the most time.
   - **Tried**: fixes by id, with their verdicts. A fix without a verdict is "not proven yet", never "fixed".
   - **Next step**: one, concrete.
   - **Careful with**: anything that must not be touched, and why.

   Mark guesses as guesses. No secrets, no environment values. Keep it under 250 words.
2. Call `hand_over` with the teammate, a short title, the namespace and deployment, and the summary. The person sees it in a
   dialog and decides. If they want changes, change it and call it again.
3. Say who has it now and the room's id. If a lasting fact came out of the work ("never restart checkout before 18:00"),
   offer to share it with the whole team too (`share_with_team`).

If the tool says nobody is logged in to a team here, give the person the command it names.

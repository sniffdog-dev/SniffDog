---
name: team
description: Show what the Sniffdog Team's tests did lately (fixes proven, bad fixes kept out of production), who is working on what right now, and what waits for this person. Use when the person asks how the team is doing with Sniffdog, what it was worth, or what is waiting for them.
argument-hint: "[days, default 7]"
---

Call `team_report` (days: `$ARGUMENTS`, or 7), then `my_work` and `rooms`.

Say it in this order, short:
1. **What waits for the person**: sign-offs asked of them, questions to answer, rooms handed to them. One line each, with
   who asks. Offer to open the first (`sign_off`, `answer_team`, `rooms`). Nothing waiting: say so in a few words.
2. **What the tests did**: fixes tested and proven, and how many were **kept out of production** because they did not work or
   made things worse on the copy, next to the same numbers for the days before. Name the one or two that mattered most.
3. **Open rooms**, if any: the problem, the owner, the last finding.

Use the numbers as they are: they count real tests only. Don't turn them into money or hours saved; nobody measured that.
If nothing was tested, say so, and that `/sniffdog:prove-fix` tests one.

If the tools say this needs the Team plan, pass that on in one sentence and stop.

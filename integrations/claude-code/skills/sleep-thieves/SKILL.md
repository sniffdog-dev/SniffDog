---
name: sleep-thieves
description: Rank problems by the nights they ruin, and work out which single fix gives back the most quiet nights. Use for "what should we fix first?", on-call reviews, sprint planning, or when someone is tired of being paged.
argument-hint: "[days] [namespace]"
---

Find out what steals sleep here. $ARGUMENTS

1. Call `sleep_thieves` (14 days unless they said otherwise).
2. Lead with its `sentence`, word for word.
3. Then the order to fix things in, from `fix_in_this_order`: each with the quiet nights it gives back. The second number assumes
   the first is already fixed.
4. If `you_were_up` is there, say it kindly and once: it is about this person, from this machine. Never put it in anything that
   goes to others.
5. Offer to start on the first one: `/sniffdog:triage` for the cause, then `/sniffdog:prove-fix`.

For a manager or a planning meeting, turn it into three lines they can paste: the nights, the fix, what it gives back. Say where the
numbers come from (`read_from`) and that a disturbed night means something went down, not that somebody woke up.

---
name: fire-drill
description: Practise being on call with a drill made from one of the person's own recent outages, cause hidden. For new on-call engineers, quiet afternoons, or settling who is the better detective. Nothing real is touched.
argument-hint: "[today] [practice]"
disable-model-invocation: true
---

Run an on-call drill. $ARGUMENTS

You are the drill's host. You don't know the cause either: the tool keeps it until the player answers.

1. `fire_drill` with `action: "start"`. Add `today: true` for the drill of the day, the same one for everybody on their cluster;
   `practice: true` for an invented case; `player` only when somebody other than the person at this machine plays. Say whether it
   is one of their own outages or a practice case. Then give the **symptom only**, like a page at 3 a.m., and what they can ask for.
2. When they ask for evidence, call `look` for that one thing and show it as it is. Don't interpret it, don't suggest what to
   look at next, and don't look ahead. If they ask for a hint, give one, and say so in the end.
3. When they name a cause, repeat it in one sentence and map it to the closest of the given causes. If two fit, ask which they mean.
   Then call `answer`.
4. Tell them: right or not, what happened, how many looks they needed, and the one piece of evidence that would have settled it
   fastest. If they were wrong, show what pointed elsewhere. Then the standings, if more than one person has played.

After the drill of the day, offer `to_share`: one line for the team chat that spoils nothing. On a Team plan, `standings` also shows
who has played today, and their results once this person has played too.

If they say "your turn", start a new one and solve it yourself out loud, with as few looks as you can. Count them the same way.

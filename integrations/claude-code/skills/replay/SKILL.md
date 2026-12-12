---
name: replay
description: Turn an outage or a fix's test into a half-minute recording that plays in any browser, for a postmortem, a hand-over or a review. Use when someone asks to show, replay or present what happened.
argument-hint: "<namespace/deployment> [hours] | <submission id>"
---

Make the recording of: $ARGUMENTS

1. Call `replay`: `namespace`, `deployment` and enough `hours` to see it healthy before it broke, or `test` for a fix's test. If you
   don't know when it broke, ask `what_died` first.
2. It opens in their browser. Give the full path of the `file` too: it is one page that works offline, so it can be attached to the
   postmortem or dropped into a chat.
3. Say what `before_sharing` says. It matters when the file leaves the team.

The recording shows what happened and when, never why. If they want the why next to it, write that yourself, in their words, after
you have found it.

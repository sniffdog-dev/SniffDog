# Sniffdog for Claude Code

Know whether a fix worked. When Claude fixes something in your Kubernetes cluster, Sniffdog tests the
fix on a copy of the workload, next to an unchanged copy taking the same traffic, and tells you what it
actually did. The original Deployment changes only when you approve a proven fix. The test copies carry the
workload's pod labels, so the Service sends them a share of live traffic: the copy with the fix serves real
requests until the test ends or a guardrail stops it.

## What you get

- **`/sniffdog:practice`**: nothing broken? A real practice incident in its own namespace (`sniffdog-practice`),
  and the whole loop with Claude: investigate, propose a fix, test it on a copy on live traffic, read the verdict,
  clean up. About ten minutes. Nothing else in the cluster is touched.
- **`/sniffdog:triage`**: what is wrong in the cluster and why: what died, what changed before it, the workload's metrics
  and the evidence. Read-only. For long log reading, Claude can hand the work to the plugin's `investigator` agent.
- **`/sniffdog:prove-fix`**: Claude finds the cause, writes the fix as a container change (image, env or resources),
  predicts which metric it should move, and submits it to the referee. Claude also uses this on its own whenever it's
  about to fix a live workload.
- **You decide in the chat.** When a fix is ready, Claude Code shows you the exact change in a dialog: run the test, not
  now, or reject it. The question is written by Sniffdog from what was submitted, not by Claude, and your answer does not
  pass through the model. The test runs in a process of its own. Claude says so if closing the session could stop it.
- **A cluster guard, on both roads to a cluster.** It inspects the shell commands Claude Code runs (`kubectl`, `helm` and
  similar, including wrapped in `timeout`, `xargs`, `watch`, a subshell or `sh -c`) and the calls it makes to Kubernetes MCP
  servers: kubernetes-mcp-server, mcp-server-kubernetes, the AKS, EKS and GKE servers, Argo CD, Flux, and others whose tool
  names say what they do. Reads and dry runs pass. A change goes one of three ways:
  - Sniffdog can test it: it goes to the referee, with the submission already written for Claude.
  - It can't be tested but can be undone: Claude is pointed to `sniffdog try`, and you are asked. What it changes in
    Deployments, StatefulSets, DaemonSets, ConfigMaps, Services and autoscalers reverts by itself unless you keep it.
  - Neither: you are asked.

  It also catches Claude approving its own fix. The guard is a safety net, not a security boundary. It cannot see changes
  made through scripts, MCP servers it doesn't recognise, or direct API calls. The boundary is a read-only kubeconfig for
  the agent: see [Using Claude Code with Kubernetes safely](https://sniffdog.dev/guides/claude-code-kubernetes).
- **Memory of what was tried.** The first time Claude reads a workload in a session, it is told which fixes were already
  tried there and how they went, so it doesn't propose a refuted one again. A session starts knowing what is open: fixes
  waiting for you, new verdicts, changes on an undo timer, and the notes you asked it to keep. All of it is read from files
  on this machine. Like anything in the conversation, what Claude is told goes to your model provider; environment values
  that could be secrets are left out.
- **Watch the race.** When a fix's test starts, a pane opens beside the chat: the copy with the fix and the copy without it, drawn as
  they run. Say whether you think it will work before the readings do; the verdict settles it, and Claude's own guess too. Go and get
  a coffee: you are called back when there is a verdict. Open it any time with `/sniffdog-live`.
- **Since you last looked.** Come back after an hour or a weekend, and the session opens with what happened to production while you were
  away, worst first.
- **Night mode.** Start working on a cluster at 3 a.m. and Claude gets short and calm: one step at a time, and first of all whether it can
  wait until morning. The next day it tells you what you did and what is still open.
- **`/sniffdog:sleep-thieves`**: "9 of the last 14 nights were disturbed. Fix shop/checkout and 6 of them would have been quiet."
- **`/sniffdog:replay`**: an outage as a half-minute recording. One HTML file with the metrics on a chart recorder, every death stamped
  where it happened, and sound. Made for the postmortem.
- **`/sniffdog:listen`**: a day of production in twenty seconds of sound. A test plays in stereo: without the fix in your left ear, with it
  in your right.
- **`/sniffdog:was-it-me`**: "was it my deploy?", answered from the metrics. An alibi if the trouble began before your rollout. A
  case if, on the same traffic while it rolled out, the new pods did worse than the old ones. And "can't tell" when it can't.
- **Backtests.** Before a memory limit changes, the last days are replayed against the new one. On a leak it says so: "this buys
  time, it is not a fix: each kill would have come about 14 hours later".
- **Scars.** If a change was tested and made things worse, Claude is told before it writes the same image, setting or limit into a
  manifest again, even weeks later in another session. It informs; it doesn't block.
- **No "it's fixed" without proof.** If Claude ends its answer saying that a workload it changed is fixed, and no test showed it,
  it is sent back once to say what is really known.
- **`/sniffdog:seance`**: a crashed pod tells its own story, from what was recorded and nothing else. What it doesn't know, it says it
  doesn't remember.
- **`/sniffdog:fire-drill`**: practise on one of your own outages with the cause hidden, from Claude too. Needs a cluster with
  something to remember; without one there are practice cases.
- **`/sniffdog:verdict <id>`**: the result in one sentence, then the measured effect, its 95% interval,
  and any check it couldn't run. Ask for the proof and Claude puts it in your pull request as Markdown.
- **`/sniffdog:scorecard`**: how each AI agent's fixes have done when tested.
- **`/sniffdog:setup`**: checks that everything is installed and connected.

Claude can submit fixes, ask you, and read verdicts. The plugin's MCP tools have no approve or promote operation: only your
answer in the dialog starts a test, and sending a proven fix to production is always done in a terminal. The commands
need a person at a terminal (they refuse to run without one, unless `SNIFFDOG_UNATTENDED_APPROVE=1` is set
deliberately), and the guard blocks Claude from running them:

```
sniffdog referee approve <id>    # run the test on a copy, if you'd rather not use the dialog
sniffdog referee promote <id>    # ship a proven fix (or open its pull request)
sniffdog try keep <id>           # keep a change that is on an undo timer
sniffdog tune ...                # put copies of a workload on live traffic to compare settings
```

Under `block`, a command wrapped in `sniffdog try -- ...` is stopped like the command it wraps. Claude may always run
`sniffdog try undo` and `sniffdog tune cleanup`: putting things back needs no approval.

## On a team

With the [Team plan](https://sniffdog.dev/pricing), what one person's Claude learns, every teammate's Claude knows.

- **Shared memory.** The first time Claude reads a workload, it is told what the *whole team* already tried there and how it
  went, and the facts teammates shared about it. Say "tell the team checkout must not restart before 18:00" and every
  teammate's Claude knows it.
- **Watch it together.** When a teammate runs a fix's test, you see the race live in your own pane, reading by reading. Call it before
  they do: what others called stays hidden until you have. The team's standings show whose instinct to trust.
- **The drill of the day.** `/sniffdog:fire-drill today` gives everyone on the same cluster the same past outage, with the cause hidden.
  Results show once you have played, with a line for the team chat that spoils nothing.
- **Someone's on it.** If a teammate's Claude is looking at the same workload right now, yours says so before you both fix it.
- **A second pair of eyes.** An admin can require one per namespace
  (`sniffdog team policy set "prod-*" block --signoff`). A teammate then reads the exact change in a dialog in *their* Claude
  Code and signs it. The signature covers that change only: if a value changes afterwards, Sniffdog will not run it. Our
  service stores the signature, but environment values reach it encrypted and it cannot make a signature itself.
- **`/sniffdog:handoff @sam`**: pass on what you're working on, with the evidence and what was ruled out. It is waiting in
  Sam's next session.
- **News in the chat.** Answers, hand-offs and sign-offs arrive with your next prompt. You can answer a teammate's question
  without leaving Claude Code.
- **`/sniffdog:team`**: what the team's tests did: fixes proven, and bad fixes kept out of production.

Anything said or signed in your name is shown to you first, and only your answer in the dialog sends it. Claude's own key can't
sign, share notes or answer for anyone.

What the service gets while a session is open: the namespace and name of the workloads Claude looks at (kept in memory for ten
minutes, never stored; turn it off in the options), and what you choose to share. `sniffdog team sent` lists every request
this machine made. The sign-off rule binds Sniffdog, not the cluster: who may change the cluster directly is up to its own
permissions (RBAC). If someone runs a fix around the rule, the record is kept and the team's admins are told.

To use it: `sniffdog team install`, join with your invite (`sniffdog login sdi_...`), and set the team address and agent key in
the plugin's options. Dialogs need you to be logged in, because they act as you.

## Install

1. Install Sniffdog:

   ```
   curl -fsSL https://sniffdog.dev/install.sh | sh     # macOS, Linux
   irm https://sniffdog.dev/install.ps1 | iex         # Windows (PowerShell)
   ```

   It's a compiled build from a signed release: the installer checks the signature and the SHA-256 before it installs. Check with `sniffdog --version`.
2. In Claude Code:

   ```
   /plugin marketplace add sniffdog-dev/sniffdog_plugin
   /plugin install sniffdog@sniffdog
   ```

3. Run `/sniffdog:setup`. It checks the cluster connection, what your account may do there, and the
   metrics, and says the one thing to do for anything missing. The same check from a terminal is
   `sniffdog doctor --plugin`.

Sniffdog uses your current kubeconfig context and finds the cluster's Prometheus by itself: there is no
URL to set and nothing to port-forward. Claude does the investigating, so the plugin needs no model key of
its own.

Sniffdog never sends cluster data, logs or code to us. It reports usage statistics (version, operating
system, and counts of sessions, fixes and verdicts), and the CLI's first interactive run offers to
register your email, which is optional (press Enter to skip). Set `SNIFFDOG_TELEMETRY=off` to stop the
statistics; registration is then not offered. `sniffdog unregister` deletes your email and this install's
usage records from our server. Details: [sniffdog.dev/privacy](https://sniffdog.dev/privacy).

## Options

Change them with `/plugin`, then sniffdog, then configure.

| Option | Default | |
|---|---|---|
| Cluster guard | `auto` | `auto`: testable fixes go to the referee, other changes are pointed to the undo timer and ask you. `block`: stop every change. `ask`: always ask. `off`: no guard. |
| Decide in the chat | `on` | `on`: you decide on a fix's test in a dialog. `off`: in a terminal. |
| Agent name | `claude` | The name Claude's fixes are recorded under on the scorecard. |
| Night mode | `on` | `on`: between midnight and 6:00, Claude is short and calm once you touch a cluster, and tells you the next day what you did. `off`: the same at any hour. |
| Work in sight of your team (Team plan) | `on` | `on`: teammates see which workloads yours is looking at now and can watch the tests you run: the metric's readings, never the change itself. `off`: neither is sent. |
| Team address (Team plan) | blank | Blank works on this machine only. On the [Team plan](https://sniffdog.dev/pricing): your team's address (`https://team.sniffdog.dev/t/...`), with Sniffdog Team installed (`sniffdog team install`). |
| Team agent key (Team plan) | blank | The key from `sniffdog referee connect claude` (agent keys are free). It can submit fixes and read verdicts, never approve them. Stored in your OS keychain. |

## What it can test

Changes to one Deployment's containers that a Service routes traffic to: a new image, environment
variables, and resource limits and requests. Only Deployments are supported. For anything else
(ConfigMaps, Services, scaling, Helm values beyond those), or for a workload that fails the clone-safety
check, Sniffdog says it can't test the change on a copy, and you decide how to roll it out. The clone-safety
check is a heuristic: it refuses workloads with no Service, or that look like queue workers or use
PersistentVolumeClaims or host ports. Annotate a Deployment `sniffdog.io/clone-safe=false` to forbid
copying it.

## Other MCP clients

Cursor, VS Code, Windsurf and other clients can use the same tools without the plugin: `sniffdog referee connect <name>`
prints the settings to paste. The guard and the memory are Claude Code hooks, so they come with the plugin only. Sniffdog
uses dialogs only in Claude Code unless `SNIFFDOG_CHAT_APPROVE=on` is set, because some clients answer them without asking
anyone.

## License

[Apache-2.0](LICENSE). The source is at [github.com/sniffdog-dev/SniffDog](https://github.com/sniffdog-dev/SniffDog).

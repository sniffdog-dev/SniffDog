# Sniffdog for Claude Code

Know whether a fix worked. When Claude fixes something in your Kubernetes cluster, Sniffdog tests the fix on a copy of
the workload, next to an unchanged copy taking the same traffic, and tells you what it actually did. Both test copies
take a share of live traffic while the test runs, so the copy with the fix serves real requests until the test ends or
a guardrail stops it. A test on a copy leaves the original Deployment unchanged until you approve a proven fix. A
change that can't be tried on a copy, such as to a Service or a ConfigMap, is applied when you approve it at a
terminal, checked, and undone if it doesn't help.

## Get started free

1. Install Sniffdog:

   ```
   curl -fsSL https://sniffdog.dev/install.sh | sh     # macOS, Linux
   irm https://sniffdog.dev/install.ps1 | iex         # Windows (PowerShell)
   ```

   The installer checks the release signature and the SHA-256 checksum. Check with `sniffdog --version`.
2. In Claude Code:

   ```
   /plugin marketplace add sniffdog-dev/sniffdog_plugin
   /plugin install sniffdog@sniffdog
   ```

3. Run `/sniffdog:setup`. It checks the cluster connection, what your account may do there, and the metrics, and says
   the one thing to do for anything missing. The same check from a terminal is `sniffdog doctor --plugin`.

Sniffdog uses your current kubeconfig context and finds the cluster's Prometheus by itself, with nothing to set and
nothing to port-forward. Claude does the investigating, so the plugin needs no model key of its own. Start on staging,
and give the agent a read-only kubeconfig where you can.

Nothing broken? Run `/sniffdog:practice` for a real practice incident in its own namespace (`sniffdog-practice`) and the
whole loop with Claude: investigate, propose a fix, test it on a copy, read the verdict, clean up. About ten minutes.

## What you get

- **Know a fix worked.** `/sniffdog:prove-fix`: Claude finds the cause, writes the fix as a container change (image,
  environment variables or resources), predicts which metric it should move, and submits it for testing. Claude also
  does this on its own whenever it is about to fix a live workload.
- **You decide in the chat.** When a fix is ready, Claude Code shows you the exact change in a dialog: run the test, not
  now, or reject it. Claude can't answer for you. Sending a proven fix to production, and approving a change that
  can't be tried on a copy, are done in a terminal.
- **A cluster guard.** It reads the shell commands Claude Code runs, in bash and in PowerShell: `kubectl`, `helm` and
  similar, and what the command lines of Argo CD, Flux, Istio, Terraform and the clouds change in a cluster. It follows them
  over several lines, into loops, pipes, `xargs`, `sh -c` and `ssh`. It also reads the calls Claude makes to Kubernetes MCP
  servers. Reads and dry runs pass. A change goes one of three ways:
  - Sniffdog can test it: it goes to testing, with the submission already written for Claude.
  - It can't be tested but can be undone: Claude is pointed to `sniffdog try`, and you are asked. What it changes in
    Deployments, StatefulSets, DaemonSets, ConfigMaps, Services and autoscalers reverts by itself unless you keep it.
    What someone edits afterwards is left as it is, and you are told.
  - Neither: you are asked.

  It also catches Claude approving its own fix. The guard is a safety net, not a security boundary. It can't see changes
  made through scripts, MCP servers it doesn't recognise, or direct API calls. The boundary is a read-only kubeconfig for
  the agent: see [Using Claude Code with Kubernetes safely](https://sniffdog.dev/guides/claude-code-kubernetes).
- **Memory of what was tried.** When Claude reads a workload in a session, it is told which fixes were already tried
  there and how they went, so it doesn't propose a refuted one again. A session starts knowing what is open: fixes
  waiting for you, new verdicts, changes on an undo timer, and the notes you asked it to keep. This is read from files
  on this machine. Like anything in the conversation, what Claude is told goes to your model provider; environment values
  that could be secrets are left out.
- **Watch the race.** When a test starts, a pane opens beside the chat showing the copy with the fix and the copy
  without it, as they run. Call it before the readings do. You are called back when there is a verdict. Open it any time
  with `/sniffdog-live`.
- **Since you last looked.** Come back after an hour or a weekend and the session opens with what happened to production
  while you were away, worst first.
- **Night mode.** Work on a cluster at 3 a.m. and Claude gets short and calm: one step at a time, starting with whether
  it can wait until morning. The next day it tells you what you did and what is still open.
- **Scars.** If a change was tested and made things worse, Claude is told before it writes the same image, setting or
  limit into a manifest again, even weeks later. It informs; it doesn't block.
- **No "it's fixed" without proof.** If Claude ends its answer saying a workload it changed is fixed, and no test showed
  it, it is sent back once to say what is really known.
- **Backtests.** Before a memory limit changes, the last days are replayed against the new one. On a leak it says so:
  "this buys time, it is not a fix".

Commands in Claude Code:

| Command | What it does |
|---|---|
| `/sniffdog:triage` | what is wrong in the cluster and why: what died, what changed before it, the metrics and the evidence. Read-only |
| `/sniffdog:prove-fix` | write a fix, predict its effect and submit it for testing |
| `/sniffdog:verdict <id>` | the result in one sentence, the measured effect, its 95% interval, and any check that couldn't run. Ask for the proof and Claude puts it in your pull request as Markdown |
| `/sniffdog:scorecard` | how each AI agent's fixes have done when tested |
| `/sniffdog:practice` | a practice incident in its own namespace |
| `/sniffdog:was-it-me` | "was it my deploy?", answered from the metrics: an alibi, a case, or "can't tell" |
| `/sniffdog:sleep-thieves` | which problems ruin the most nights, and what to fix first |
| `/sniffdog:replay` | an outage as a half-minute recording, as one HTML file, made for the postmortem |
| `/sniffdog:listen` | a day of production in twenty seconds of sound; a test plays with the fix in one ear and without it in the other |
| `/sniffdog:seance` | a crashed pod tells its own story, from what was recorded and nothing else |
| `/sniffdog:fire-drill` | practise on one of your own outages with the cause hidden |
| `/sniffdog:setup` | checks that everything is installed and connected |

Claude can submit fixes, ask you, and read verdicts. The plugin's tools have no approve or promote operation. You decide on
a test in the dialog, or at a terminal with the first command below; a change to production is decided at a terminal only.
These commands refuse to run without a person at a terminal (unless `SNIFFDOG_UNATTENDED_APPROVE=1` is set deliberately),
and the guard blocks Claude from running them:

```
sniffdog referee approve <id>    # test a fix; asks first if it has to change the deployment itself
sniffdog referee promote <id>    # ship a proven fix after showing it (or open its pull request)
sniffdog try keep <id>           # keep a change that is on an undo timer
sniffdog tune ...                # put copies of a workload on live traffic to compare settings
```

Under `block`, a command wrapped in `sniffdog try -- ...` is stopped like the command it wraps. Claude may always run
`sniffdog try undo` and `sniffdog tune cleanup`: putting things back needs no approval.

## What it can test

- A Deployment that a Service routes traffic to is tested on a copy. A StatefulSet, a DaemonSet or a queue worker has no safe
  copy: some of its own pods get the change first, once you have agreed to that in a terminal.
- Image, environment, resources, command, arguments, probe, scheduling, restart and rollback changes can be tested.
- Changes to a Service, ConfigMap, network policy, resource quota or rollout strategy can't be tried on a copy: they are
  applied when you approve them at a terminal, checked, and undone if they don't help. Scaling and Helm values beyond
  these are left to you.
- Sniffdog won't copy a workload that isn't safe to copy: one with no Service, a queue worker, or one with persistent
  volumes or host ports. It tells you why. Annotate a Deployment `sniffdog.io/clone-safe=false` to forbid copying it.
- Two pods of one service never behave quite the same, so Sniffdog looks at how much yours differ and starts as many copies
  as it takes to tell the fix from that. On recordings of real pods, between identical pods of 23 services, about 1 in 100
  tests called a change that did nothing "proven". That is not yet checked on a large set of production incidents.

## On a team

With the [Team plan](https://sniffdog.dev/pricing), what one person's Claude learns, every teammate's Claude knows.

- **Shared memory.** When Claude reads a workload, it is told what the whole team already tried there and how it went,
  and the facts teammates shared about it. Say "tell the team checkout must not restart before 18:00" and every
  teammate's Claude knows it.
- **Watch it together.** When a teammate runs a test, you see the race live in your own pane. Call it before they do:
  what others called stays hidden until you have.
- **The drill of the day.** `/sniffdog:fire-drill today` gives everyone on the same cluster the same past outage, with
  the cause hidden.
- **Someone's on it.** If a teammate's Claude is looking at the same workload right now, yours says so before you both
  fix it.
- **A second pair of eyes.** An admin can require one per namespace
  (`sniffdog team policy set "prod-*" block --signoff`). A teammate then reads the exact change in a dialog in their
  Claude Code and signs it. The signature covers that change: if a value changes afterwards, Sniffdog won't run it. The
  environment values, commands and ConfigMap entries a fix sets are encrypted with a key only your team holds.
- **`/sniffdog:handoff @sam`**: pass on what you're working on, with the evidence and what was ruled out. It is waiting
  in Sam's next session.
- **News in the chat.** Answers, hand-offs and sign-offs arrive with your next prompt, and you can answer a teammate's
  question without leaving Claude Code.
- **`/sniffdog:team`**: what the team's tests did: fixes proven, and bad fixes kept out of production.

Anything said or signed in your name is shown to you first, and your answer in the dialog is what sends it. Claude's own
key can't sign, share notes or answer for anyone.

While a session is open, our service gets the namespace and name of the workloads Claude looks at (kept in memory for
ten minutes, not stored; turn it off in the options) and what you choose to share. `sniffdog team sent` lists every
request this machine made. The sign-off rule binds Sniffdog, not the cluster: who may change the cluster directly is up to
its own permissions (RBAC). If someone runs a fix around the rule, the record is kept and the team's admins are told.

To use it: `sniffdog team install`, join with your invite (`sniffdog login sdi_...`), and set the team address and agent
key in the plugin's options. Dialogs need you to be logged in, because they act as you.

## Options

Change them with `/plugin`, then sniffdog, then configure.

| Option | Default | |
|---|---|---|
| Cluster guard | `auto` | `auto`: testable fixes go to testing, other changes are pointed to the undo timer and ask you. `block`: stop every change. `ask`: always ask. `off`: no guard. In `auto`, changes to a cluster that kind, k3d, minikube or Docker Desktop runs on your own machine pass when the command names it (`--context kind-dev`), and Claude is told to do so. |
| Decide in the chat | `on` | `on`: you decide on a test in a dialog. `off`: in a terminal. |
| Agent name | `claude` | The name Claude's fixes are recorded under on the scorecard. |
| Night mode | `on` | `on`: between midnight and 6:00, Claude is short and calm once you touch a cluster, and tells you the next day what you did. `off`: the same at any hour. |
| Work in sight of your team (Team plan) | `on` | `on`: teammates see which workloads yours is looking at now and can watch the tests you run: the metric's readings, never the change itself. `off`: neither is sent. |
| Team address (Team plan) | blank | Blank works on this machine alone. On the [Team plan](https://sniffdog.dev/pricing): your team's address (`https://team.sniffdog.dev/t/...`), with Sniffdog Team installed (`sniffdog team install`). |
| Team agent key (Team plan) | blank | The key from `sniffdog referee connect claude` (agent keys are free). It can submit fixes and read verdicts, never approve them. Stored in your OS keychain. |

## Privacy

Without the Team plan, no names, logs or code from your cluster are sent to us. Claude Code's model provider receives the
conversation, as with anything you do in Claude Code. Sniffdog receives usage statistics (version, operating system, and counts of sessions, fixes and
verdicts) and, for a tested fix, what was wrong, why, the kind of change and the verdict, in fixed words such as "out of memory". The CLI's first interactive run offers to register your email, which is optional (press Enter to skip).
Set `SNIFFDOG_TELEMETRY=off` to stop all of it; registration is then not offered. `sniffdog unregister` deletes your
email and this install's usage records. With the Team plan, your team's fix records are stored on the Team service.
Details: [sniffdog.dev/privacy](https://sniffdog.dev/privacy).

## Other MCP clients

Cursor, VS Code, Windsurf, Codex, Gemini CLI and other clients can use the same tools without the plugin:
`sniffdog referee connect cursor` (or `vscode`, `windsurf`, `codex`, `gemini`) prints the settings for that client on your
machine. The guard and the memory come with the plugin. In other clients you approve a test at a terminal, with the command
the agent gives you: Sniffdog uses dialogs only in Claude Code unless `SNIFFDOG_CHAT_APPROVE=on` is set, because some
clients answer them without asking anyone. Many clients end a call after a minute, so there the agent asks for the verdict
again until it is in; the test goes on by itself.

## Plans and license

Free and open source under [Apache-2.0](LICENSE), with the source at
[github.com/sniffdog-dev/SniffDog](https://github.com/sniffdog-dev/SniffDog). The Team plan is $199 a month or $1,990 a
year for 10 people, $15 a month per extra person, with a 14-day free trial and no card. Subscriptions open 4 January
2027. https://sniffdog.dev/pricing

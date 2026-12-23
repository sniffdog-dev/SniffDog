# Sniffdog: know a Kubernetes fix worked before you ship it

Sniffdog is an AI SRE agent for Kubernetes. It investigates an incident, proposes a fix, and tests the fix on a copy of
your workload next to an unchanged copy under the same live traffic. Where a change can be tried on a copy, you get a
verdict before the original Deployment is changed. It also tests fixes from Claude Code, Cursor and other AI agents. You bring your own model key
(Anthropic, OpenAI, Groq, Google, OpenRouter or your own endpoint).

Free and open source under Apache-2.0. Teams can add the paid [Team plan](#plans).

## Get started free

```bash
curl -fsSL https://sniffdog.dev/install.sh | sh   # macOS, Linux
irm https://sniffdog.dev/install.ps1 | iex       # Windows (PowerShell)

sniffdog                                         # looks at your cluster and says what matters most
sniffdog demo                                    # a recorded incident; needs no cluster and no model
sniffdog doctor                                  # checks the model, the cluster, your permissions and the metrics
```

You need access to a Kubernetes cluster through `kubectl`, and an API key from a model provider for the agent. The installer checks the
release signature and the build's SHA-256 checksum, and sets up everything else Sniffdog needs, so there is no Python
to install. Sniffdog uses your current kubeconfig context and finds the cluster's Prometheus by itself, with nothing to
port-forward and nothing to deploy in the cluster. Nothing broken? In the chat, say "let's practice" for a real practice
incident in its own namespace.

Start on staging, and give Sniffdog a read-only kubeconfig where you can. Running a test also needs permission to create
and delete Deployments, and applying a fix needs write access to what it changes (see [Permissions](#permissions)).

## What you get

- **Find the cause fast.** Describe a symptom or paste an alert. Sniffdog reads pods, Deployments, events, logs
  (including a crashed container's) and Prometheus metrics read-only, and quotes the evidence behind each conclusion.
- **Know a fix worked before you ship it.** A fix is tested on a copy next to an unchanged copy on the same traffic. A
  statistical test decides whether the difference is real, and stops early if things get worse. You get a verdict (proven,
  not proven, made things worse, couldn't tell, blocked) with the measured effect and its 95% interval. False "proven"
  verdicts are kept under 5% in our tests, which include live traffic. That is not yet checked on a large set of production
  incidents. A change that can't be tried on a copy is checked before and after instead, and reported as improved or
  not improved.
- **Fix proposals you can check.** Each proposal states the change, the metric it should move, by how much and by when,
  and when to stop. Sniffdog proposes fixes itself (settings, images, limits, probes, rollbacks and more), holds a
  change it can't measure, and rolls a fix back if it misses its target or a guardrail trips. An undo leaves alone what
  was edited since, and says so.
- **A record of every fix.** A fix tracker, and a tamper-evident receipt for each fix (HTML, Markdown or JSON) that you
  can attach to a change review and check offline.
- **Memory that shortens the next incident.** Every fix and its verdict is recalled when a similar incident happens.
  Fixes that failed repeatedly on similar incidents stop being suggested. Notes hold facts you mention once, such as
  owners, production namespaces and maintenance windows.
- **Ship AI-agent fixes with proof.** Claude Code, Cursor and your own agents submit the fixes they want to make;
  Sniffdog tests each one and keeps a scorecard. See [Claude Code and other agents](#claude-code-and-other-agents).
- **Proven fixes become pull requests.** In clusters managed from Git, a proven change to an image, environment
  variables or resources arrives as a pull request instead of a change Argo CD would revert.
- **Your model, your key, your budget.** Keys live in your operating system keychain. Add fallback providers, see the
  token usage and cost of every answer, and cap a session with a budget.
- **Quiet by default.** The home screen and the morning brief open with what needs you: approvals waiting, a change
  about to be undone, unread messages. When nothing needs you, nothing is shown.
- **Learns from its mistakes.** When you reject a change or a test refutes a fix, Sniffdog can write itself a lesson,
  adopts it only if it checks out, and tells you. You can undo any lesson. `SNIFFDOG_LEARN=off` turns it off.
- **Checks the model's tool calls.** A broken tool call is caught before it runs and sent back to the model to retry.
  `sniffdog doctor` and `sniffdog connect` measure how well a model calls Sniffdog's tools.

## A recorded run

![A recorded run: Sniffdog finds a service that keeps running out of memory, tests a smaller cache on a copy, shows both copies while the test runs, and ships the change after approval](sniffdog-landing/public/demo/sniffdog.gif)

This is the released program on a fresh test cluster, recorded by the [`first-run` workflow](.github/workflows/first-run.yml).
The incident is planted: a service whose cache is too large for its pod. Sniffdog finds that its pods keep running out of
memory, the agent finds the cause in the logs and proposes a smaller cache, and the test on a copy proves it: memory use fell 67.7% (95% interval 65.9% to 69.5%)
against an unchanged copy, before the Deployment changed. Then it ships, after a second approval. A script presses the keys,
and long waits are sped up. Run it yourself from the Actions tab with your own model key (choose `show`).

Runs differ, because the agent doesn't always start with the right fix. In another run of 0.2.11 it raised the memory limit
first. The test said "not proven", Sniffdog wouldn't ship it, and the smaller cache was tested next and proven.

## What it can test, and what it can't

- Only Deployments that a Service routes traffic to can be tested on a copy.
- If the problem sits in something both copies share, such as a database, one copy can affect the other and the verdict
  can mislead. Check that kind of fix on the shared system too.
- A verdict needs enough traffic. Quiet services often get "couldn't tell", which is not a pass.
- Comparing with an unchanged copy is an established idea for releases (Kayenta, Flagger, Argo Rollouts). Sniffdog applies
  it to incident fixes.
- Image, environment, resources, command, arguments, probe, scheduling, restart and rollback changes can be tested on a
  copy. Changes to a Service, ConfigMap, network policy, resource quota or rollout strategy can't be: they are applied
  when you approve them, checked, and undone if they don't help. Scaling is not tested on a copy.
- Both test copies take a share of live traffic while the test runs. The copy with the fix serves real requests until
  the test ends or a guardrail stops it, and the copies add pods (quota and cost) for the duration. A test on a copy
  leaves the original Deployment unchanged until you approve a proven fix.
- Sniffdog won't copy a workload that isn't safe to copy, such as a queue consumer or job runner, or one with persistent
  volumes or host networking, and it tells you why. Annotate a Deployment `sniffdog.io/clone-safe: "false"` to forbid
  copies, or `"true"` to vouch for one. `SNIFFDOG_CLONE=annotated` copies only annotated Deployments. A workload with
  side effects can look like an ordinary web service, so check the workload named in the approval prompt.
- When a workload can't be copied, or has neither per-workload metrics nor a health problem that the copies can show, a
  fix from another agent is blocked. Sniffdog's own
  fix falls back to a before/after test that changes the Deployment after your approval, and the verdict says so.
- A person approves every test and every fix at a terminal. Automatic remediation is off by default.
- Metrics come from Prometheus. Without metrics, some broken workloads, such as one whose containers keep crashing, can
  still be judged on their health in Kubernetes. Where nothing can judge a fix, it is held rather than applied
  unverified.

## Privacy

Without the Team plan, nothing about your cluster is sent to us. The model provider you configure receives your
questions and what the agent reads to answer them: pod logs (secrets redacted, output truncated), events, metric query results, workload settings (values that look like
credentials hidden) and saved notes.
Sniffdog receives usage statistics (a random install ID, the version, operating system and processor, and counts of
sessions, fixes and verdicts) and, if you register, your email. Registration is optional. `SNIFFDOG_TELEMETRY=off` (or
`DO_NOT_TRACK=1`) stops the statistics, and `sniffdog unregister` deletes your email and this install's usage records.
With the Team plan, your team's fix records are stored on the Team service. Details: https://sniffdog.dev/privacy.

---

## Reference

### The first screen and the home screen

`sniffdog` looks at your cluster (read-only), shows how each part of it is, and puts the most urgent problem first, with
its cause and the next step. That needs no API key. Press Enter and the agent explains it and plans a fix, or type any
question. The next time it starts with what changed since you last looked. `h`, or `sniffdog home`, opens the home screen.

The home screen holds what an on-call person looks at, with the next step one key away. Every command also works on its
own for scripts, and a bare `sniffdog` without a terminal (or with `SNIFFDOG_HOME_SCREEN=off`) opens the
chat.

| key | tab | what you see |
|---|---|---|
| `1` | Now | the brief: what died and why, what is heading for trouble, changes on an undo timer. `enter` runs the suggested next step |
| `2` | Changes | every `sniffdog try` change, the team's too: `k` keep, `u` undo |
| `3` | Fixes | the tracker: `enter` opens a fix, `a` approves it (the test runs), `x` rejects it with a reason |
| `4` | Inbox | shares, mentions, assignments and verdicts |
| `5` | Timeline | what happened, in order, and who did it |
| `6` | Team | who is on the team: `i` invite, `x` remove, `j` join with an invite |
| `7` | Settings | features to switch on and off: suggestions, memory, thinking, usage counts. `enter` switches one. The same page opens with `/settings` in the chat or `sniffdog settings` |

Anywhere: `c` chat, `t` try a change, `a` ask one question, `r` refresh, `ctrl+p` every action, `q` quit.
`sniffdog connect` (also on a first run without a cluster, and `o` on the home screen) finds the clusters, Prometheus, models, Alertmanager
and team this machine can reach and connects them (`--yes` takes the suggested answers, `--json` only reports). A variable
you set yourself (`SNIFFDOG_KUBE_CONTEXT`, `KUBECONFIG`, `SNIFFDOG_PROMETHEUS_URL`) always wins. `sniffdog --install-completion`
turns on Tab in your shell: commands, fix ids, namespaces and services, and after `sniffdog try --` whatever kubectl completes.

### Chat and ask

While you type, the chat lists services, fixes, notes and `/` commands that fit, typos included, and shows the likely rest of
the line in grey. `Tab` or `→` takes it; on an empty line it offers the next step. An approval is never suggested or completed:
there, only what you type counts.

```bash
sniffdog chat [--resume ID] [--model provider:model]   # the on-call agent; sessions are saved
sniffdog ask "why is checkout restarting?" --json      # headless: every change is rejected and reported for `sniffdog review`
sniffdog setup                                         # add a model key; run again to add a fallback
sniffdog setup --check                                 # test every key
sniffdog setup --budget 5                              # stop a session after 5 USD
sniffdog setup --thinking adaptive --effort high       # how hard the model thinks, for every provider
sniffdog memory                                        # the notes the agent keeps; `memory add "..."`, `memory forget <id>`
```

The chat investigates read-only, reads like the commands you would type (`kubectl get pods -n shop`), and asks you
before anything changes, showing the real change, the prediction and the abort condition. Team conventions go in
`.sniffdog/AGENTS.md`. Keys are stored in your OS keychain, or in `~/.sniffdog/llm.json` (readable by your user alone)
where there is none. A key already exported (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, ...) is used as it is.

### What happened and what to do: brief, try, tune, sandbox

These need no incident and no model.

```bash
sniffdog brief                  # what died and why, what is on an undo timer, what was changed
sniffdog brief --all            #   everything found wrong in the cluster itself, with the evidence
sniffdog brief --timeline       #   everything in order
sniffdog brief --live           #   stay open and record each death as it happens (its logs are kept for 14 days)

sniffdog try -- kubectl -n shop set env deploy/checkout POOL_SIZE=40   # reverts unless you keep it
sniffdog try                    # recent changes; `try keep <id>`, `try undo <id>`

sniffdog tune shop/checkout --env POOL_SIZE=10,20,40 --goal p99_latency
sniffdog tune shop/checkout --memory 256Mi,384Mi,512Mi --goal smallest

sniffdog sandbox shop/checkout  # an isolated practice copy of a workload
```

**`brief`** reads what the cluster still remembers and what this machine recorded. For each thing that died it says
how and how often, what changed before it, memory before the death, its last log lines (redacted), whether it has
happened before, and one next step. It also warns what is heading for trouble (memory that will reach its limit, volumes
that will fill, when Prometheus history is available) and what could be saved: Deployments with far more memory or CPU
than they use, priced per month (set `SNIFFDOG_PRICE_VCPU_HOUR` and `SNIFFDOG_PRICE_GIB_HOUR` for your own rates), each
with the `tune` command that tests a smaller size. Options: `--since 24h`, `-n NAMESPACE`, `--json`, `--html FILE`,
`--slack app|URL` (`--slack-logs` to include log lines), `--schedule 08:30` (prints the cron or Task Scheduler line),
`--handover` and `--postmortem ns/workload` (Markdown, `--out FILE`).

**`bye`** answers one question at the end of the day: can I log off? It says go, wait or not yet, with what will not hold
until you are back (`--until 07:30`, `14h` or `3d`; the next working morning if you don't say), what changed too recently to
trust, and what will happen while you are away. It is a forecast, and it says how far it could see. When you are back,
`sniffdog` tells you whether it was right, and keeps count; that part needs Prometheus.

It also checks the cluster itself, read-only and without a model: DNS, nodes, scheduling, networking, the control plane,
storage, certificates and access, rollouts, jobs and autoscaling. Each finding has its likely cause and one next step, and
what follows from it is listed under it. What could not be read is shown as not checked, never as fine. Some checks need
Prometheus. It needs a reachable API server, and never reads Secrets. The chat agent and MCP clients can ask for the same
checks (`check_cluster`).

**`try`** runs any command, compares the namespace's Deployments, StatefulSets, DaemonSets, ConfigMaps, Services and
autoscalers before and after, and arms an undo for what changed. The undo is armed in the cluster, so it fires even if
your laptop closes. What someone edits after your command is left as it is, and you are told (`sniffdog try undo --force`
puts it back anyway). While you watch, it undoes at once when new pods crash-loop, can't start within 45 seconds or are
OOMKilled, or when error rate or p99 latency gets more than 20% worse. `k` keeps, `u` undoes, `+` adds five minutes.
Options include `--for DURATION`, `--detach` and `--no-auto`. Limits: Secrets are not undone, and a Helm release's own
record is not rolled back (`helm rollback` is). Arming the in-cluster undo needs permission to create a ServiceAccount,
Role, RoleBinding and scheduled job in the namespace; without it the timer runs in your terminal and the output says so.
`SNIFFDOG_KUBECTL_IMAGE` sets the image the undo runs.

**`tune`** runs one copy of the workload per value, plus one unchanged copy, behind its Service, and a statistical test
judges each against the unchanged copy. A copy that hurts a guard (error rate, p99 latency, restarts, OOM kills) is
removed at once. `--goal smallest` names the smallest size whose guards rule out harm beyond `--margin` (default 5%);
not enough data is reported as "couldn't tell", never as safe. It needs a person at a terminal and per-workload metrics,
refuses workloads that aren't safe to copy, always removes its copies (`sniffdog tune cleanup` removes any left by a
killed process), and ends with the `sniffdog try` command that rolls out the winner. Each copy sees a share of live
traffic, and a short run can't see slow effects such as leaks.

**`sandbox`** gives an agent (or you) a copy of one workload to experiment on, away from the real cluster:

```bash
sniffdog sandbox shop/checkout
kubectl --kubeconfig ~/.sniffdog/sandboxes/sbx-k3m9.kubeconfig -n shop set env deploy/checkout POOL_SIZE=40
sniffdog sandbox sbx-k3m9            # how the copy is doing, and what changed against the original
sniffdog sandbox submit sbx-k3m9     # sends the change for testing; a person approves its live-traffic test
sniffdog sandbox down sbx-k3m9
```

Sniffdog checks the isolation before it copies anything in, and doesn't create a sandbox where it can't enforce it; the
output says why. Secrets are copied as placeholders. `--with-secrets`, `--allow CIDR:PORT` and `--no-walls` need a
person at a terminal. `sniffdog sandbox` tells you if a tool it needs is missing. Limits: Deployments only, persistent
volumes become empty storage, and dependencies outside the sandbox are unreachable.

**Slack.** `sniffdog setup --slack` connects a Slack app (no public URL needed). `brief --slack app` posts the brief with
buttons: Keep / Undo on changes, Approve test / Reject on fixes waiting for a person, Close on open sandboxes. Keep and
Approve work only for the approvers you name, if you name any. The buttons work while `sniffdog brief --live` runs.

### Fixes, receipts and review

Each fix has a lifecycle: proposed, awaiting approval, running, confirmed, refuted, aborted, inconclusive or rejected.

```bash
sniffdog fixes --status running            # what's live right now (also --by @rahul, --since 7d, --service shop/*)
sniffdog fix fc_9a1c                       # hypothesis, change, proof, discussion
sniffdog review fc_9a1c --approve          # runs the test on a copy; --reject --reason "..." declines
sniffdog report fc_9a1c -o fix.html        # receipt: html | md | json
sniffdog verify fix.html                   # check a receipt someone sent you, offline
sniffdog share fc_9a1c @priya --note "same leak hit payments last week"
sniffdog inbox                             # shares, @mentions, assignments, verdicts on watched services
sniffdog comment fc_9a1c "@priya can you check the heap dump?"
sniffdog watch shop/checkout-api           # or shop/* or checkout-api
```

A receipt has the story (incident, hypothesis, change, approver), the proof (the measured effect with its confidence
bounds, a timeline chart, caveats), the outcome and how this kind of fix has done before. Secrets are redacted, and
editing a receipt is detectable by `sniffdog verify`. Set `SNIFFDOG_RECEIPT_KEY` to also sign receipts. Short forms:
`approve|reject <id>`, `keep|undo [id]`, `timeline`, `handover`, `bye`, `postmortem <ns/workload>`, `invite <handle>`,
`join sdi_...`.

### Proactive investigation

`SNIFFDOG_PROACTIVE` sets how Sniffdog works on its own on a prediction: `off`, `observe` (the default: records "would
have investigated X, under rule Y" and nothing else) or `auto`. Read what it would have done, then switch to `auto`. A
person asking is never gated. The same incident isn't announced twice within 30 minutes unless a person must act.

### Proven fixes as pull requests (GitOps)

A `kubectl` hotfix in an Argo CD-managed cluster is reverted by self-heal. With `.sniffdog/gitops.yaml`, Sniffdog keeps
Git the source of truth:

```yaml
repo: https://github.com/acme/deploy.git
base_branch: main
workloads:
  shop/checkout-api: {file: apps/checkout/values-prod.yaml, format: helm-values}
  shop/*:            {file: k8s/shop/{deployment}.yaml, format: manifest}
```

Before a proven fix is promoted, Sniffdog pauses self-heal on that one Argo CD Application; if it can't be paused, the
promotion is blocked. The verified values are written into the file in place, comments and formatting kept, and a pull
request is opened with the Git-versus-live table and the receipt (`SNIFFDOG_GITHUB_TOKEN`; without a token the branch is
pushed for you to open). Self-heal is restored when the fix is refuted, merged or closed (`sniffdog gitops sync` checks
open pull requests now). Restarts are not declarative and need no pull request. Changes to an image, environment
variables, resources and the replica count can be written into Git; other kinds are yours to make in the repository. It needs `get` and `patch` on
`applications.argoproj.io` in the Argo CD namespace (`SNIFFDOG_ARGOCD_NAMESPACE`, default `argocd`);
`SNIFFDOG_ARGOCD=off` disables it.

### Claude Code and other agents

**Claude Code plugin.** [`integrations/claude-code/`](integrations/claude-code) is a plugin and its own marketplace (also
published at [sniffdog-dev/sniffdog_plugin](https://github.com/sniffdog-dev/sniffdog_plugin)):

```
/plugin marketplace add sniffdog-dev/sniffdog_plugin
/plugin install sniffdog@sniffdog
```

It adds `/sniffdog:triage`, `/sniffdog:prove-fix`, `/sniffdog:verdict`, `/sniffdog:scorecard` and `/sniffdog:setup`, and a
guard that catches changes to the cluster made from Claude's shell or through Kubernetes MCP servers: fixes Sniffdog can
test are sent for testing, other changes are put to you. The guard is a safety net, not a security boundary: it can't
see changes made through scripts, MCP servers it doesn't recognise or API calls. Give the agent a read-only kubeconfig
for the real limit. See the [plugin README](integrations/claude-code/README.md).

**MCP.** Cursor, VS Code, Windsurf, Codex and other MCP clients add `sniffdog mcp` as a server (for Claude Code,
`claude mcp add sniffdog -- sniffdog mcp`; `sniffdog referee connect <name>` prints the settings to paste). Custom agents
and scripts submit fixes with `sniffdog referee submit fix.json --agent <name>`.

| Tool | What it does |
|---|---|
| `what_died`, `what_changed`, `check_workload` | what broke, what was done before it, and one workload's settings, metrics and past fixes, with whether a fix can be tested |
| `can_i_leave` | whether you can log off: what will not wait until you are back, and what happens while you are away |
| `was_it_me`, `backtest`, `sleep_thieves` | whether a rollout caused the trouble; the last days replayed against another memory limit; which problems ruin the most nights |
| `listen`, `replay`, `dead_pod`, `fire_drill`, `practice` | production as sound, an outage as a recording, a crash told from the records, drills on your own outages |
| `submit_fix`, `history` | propose a fix with a prediction; what was tried before |
| `ask_person` | shows the person the exact change in a dialog; their yes starts the test |
| `get_verdict`, `proof`, `scorecard` | the verdict; the result as Markdown for a pull request; how each agent's fixes have done |
| `remember` | keep a fact the person stated for later sessions |
| `sandbox_up`, `sandbox_status`, `sandbox_submit`, `sandbox_down` | a practice copy to experiment in |

The tools have no approve or promote operation. The approval commands (`sniffdog review --approve`,
`sniffdog referee approve`, `sniffdog referee promote`) need a person at a terminal, and the Claude Code plugin blocks
Claude from running them. Dialogs are used with Claude Code; `SNIFFDOG_CHAT_APPROVE=on` allows them in another client
(some clients answer dialogs without asking anyone), `off` turns them off.

### Sniffdog on Glama

[![Sniffdog MCP server](https://glama.ai/mcp/servers/sniffdog-dev/SniffDog/badges/score.svg)](https://glama.ai/mcp/servers/sniffdog-dev/SniffDog)

Browse Sniffdog's MCP tools and check its quality score on [Glama](https://glama.ai/mcp/servers/sniffdog-dev/SniffDog), or connect to it with the [MCP Inspector](https://glama.ai/mcp/inspector). Investigating and testing fixes needs access to a Kubernetes cluster.

### Teams

Team work (a shared fix record, teammates' approvals, shared history) is the paid Team plan. The add-on and its service
aren't in this repository; the CLI works solo without them.

```bash
sniffdog login sdi_...                   # the invite you were sent; it installs the add-on, signed, from the same release
sniffdog team plan                       # the plan, the days left, and where to subscribe, change the card or cancel
sniffdog team add priya -n shop          # prints the line priya pastes: sniffdog login sdi_...
sniffdog team list                       # who is on the team and what they see
sniffdog team remove priya               # her access stops at once
sniffdog team sent                       # everything your machine sent to the team service
```

Approvals through the team record the authenticated user as approver, and people limited to some namespaces never see
fixes, receipts or inbox items for others. Send invites privately. `sniffdog whoami` and `sniffdog doctor` say whether
you are on a team and in sync.

### Permissions

| Task | Access |
|---|---|
| Investigate | get and list on pods, deployments, replicasets, events, services, endpointslices, configmaps, networkpolicies and resourcequotas; get on pods/log |
| Test a fix on a copy | create and delete on deployments; get on deployments/status |
| Apply an approved fix | patch on deployments and deployments/scale, and on the service, configmap, networkpolicy or resourcequota it changes; list on statefulsets, daemonsets and cronjobs |
| Pause Argo CD self-heal | get and patch on applications.argoproj.io in the Argo CD namespace |

### Configuration

| Variable | Default | Purpose |
|---|---|---|
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GROQ_API_KEY`, `GOOGLE_API_KEY`, `OPENROUTER_API_KEY` | | used without setup when present |
| `SNIFFDOG_AGENT_MODEL` | the model you connected | `provider:model`, comma-separated for a fallback chain |
| `SNIFFDOG_KUBE_CONTEXT` | current context | the kubeconfig context to use |
| `SNIFFDOG_PROMETHEUS_URL`, `SNIFFDOG_PROMETHEUS_TOKEN` | found in the cluster | Prometheus outside the cluster, and a bearer token |
| `SNIFFDOG_PROMETHEUS` | | `off`: `try`, `brief` and `tune` do not look for Prometheus |
| `SNIFFDOG_PROM_QUERIES` | | a JSON file that overrides or adds metric queries |
| `SNIFFDOG_HOME` | `~/.sniffdog` | where Sniffdog keeps its data |
| `SNIFFDOG_TELEMETRY` | on | `off`: no usage statistics and no registration prompt (`DO_NOT_TRACK=1` works too) |
| `SNIFFDOG_EMAIL` | | registers this install without the prompt, for CI |
| `SNIFFDOG_CLONE` | `auto` | `annotated`: copy only Deployments annotated `sniffdog.io/clone-safe: "true"` |
| `SNIFFDOG_CAUSAL_CANARY` | `on` | `off`: turn off tests on copies |
| `SNIFFDOG_CAUSAL_REPLICAS` | `1` | pods per test copy |
| `SNIFFDOG_UNATTENDED_APPROVE` | off | `1`: let the approval commands run without a person at a terminal; set it deliberately |
| `SNIFFDOG_CHAT_APPROVE` | | `on` or `off`: dialogs for approvals outside Claude Code |
| `SNIFFDOG_HOME_SCREEN` | on | `off`: a bare `sniffdog` opens the chat, without looking at the cluster first |
| `SNIFFDOG_KUBECTL_IMAGE` | `registry.k8s.io/kubectl:<cluster version>` | image the `try` undo runs |
| `SNIFFDOG_SLACK_WEBHOOK` | | incoming webhook for `sniffdog brief --slack env` |
| `SNIFFDOG_PRICE_VCPU_HOUR`, `SNIFFDOG_PRICE_GIB_HOUR` | on-demand defaults | your rates for the savings in `brief` |
| `SNIFFDOG_PROACTIVE` | `observe` | `off`, `observe` or `auto` (`SNIFFDOG_AUTO_FIX=true` still means `auto`) |
| `SNIFFDOG_LEARN` | `on` | `off`: keep no cases and learn nothing in the background |
| `SNIFFDOG_RECEIPT_KEY` | | also sign receipts |
| `SNIFFDOG_GITHUB_TOKEN`, `SNIFFDOG_ARGOCD`, `SNIFFDOG_ARGOCD_NAMESPACE` | | see GitOps above |
| `SNIFFDOG_SERVER_URL`, `SNIFFDOG_TOKEN`, `SNIFFDOG_AGENT_KEY` | | your team's address, and a person's token or an agent's key (Team plan) |

## Development

```bash
pip install -e ".[dev]"     # Python 3.11 or newer
pytest                      # unit tests; cluster tests in tests/integration skip when no cluster is reachable
```

| Folder | What it is |
| --- | --- |
| `sniffdog/` | the CLI, agent, guard, MCP server and learning |
| `backend/harness/` | fix tests, policy, receipts and GitOps |
| `integrations/claude-code/` | the Claude Code plugin |
| `sniffdog-landing/` | sniffdog.dev and the installers |
| `release/` | builds the signed release |
| `tests/` | the test suite |

## Plans

Everything in this repository is open source: investigation, fix testing, the guard, the MCP server and plugin, local
memory and receipts, GitOps, Slack from your own machine, and the team commands. You pay your model provider directly
for the tokens you use.

The Team plan is a hosted service that shares fix history, verdicts, receipts and approvals across a team: $199 a month
or $1,990 a year for 10 people, $15 a month per extra person, with a 14-day free trial and no card. A trial never turns into
a charge on its own. Subscriptions open 4 January 2027. https://sniffdog.dev/pricing

## Contributing

Issues and pull requests are welcome. Contributions are accepted under the Apache-2.0 license (section 5 of the
license). Report security problems to hello@sniffdog.dev before telling anyone else.

## License

[Apache-2.0](LICENSE). Third-party components keep their own licenses: see `THIRD_PARTY_NOTICES`. The Sniffdog name and
logo are not covered by the license (section 6): a modified version needs its own name.

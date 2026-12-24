/** Copy shared by the pages and the pre-render step (which turns the FAQ into structured data). */

export const SITE = 'https://sniffdog.dev';
export const VERSION = '0.5.0';
export const PLUGIN_REPO = 'https://github.com/sniffdog-dev/sniffdog_plugin';
export const SOURCE_REPO = 'https://github.com/sniffdog-dev/SniffDog';

/** The Team plan. The terms promise the price is on the pricing page at least 30 days before any charge. */
export const TEAM_PRICE = { monthly: 199, yearly: 1990, people: 10, extraPerson: 15, trialDays: 14 };
// The day subscriptions open: the site's deploy date plus 30 days. Set it before deploying a price change.
// The founding offer: the FOUNDING code in Paddle (flat $100 off the monthly Team price for 12 months, 10 teams).
export const FOUNDING = { code: 'FOUNDING', monthly: 99, months: 12, teams: 10 };
export const CHECKOUT_FROM = '2027-01-04';
// Paddle (the seller of record), live account. The client token is public by design. The pricing page shows the
// checkout only from CHECKOUT_FROM (checked in the visitor's browser); before that it offers a free trial.
export const PADDLE = {
  clientToken: 'live_0b922b9964c61c3b6b8034332e9',
  monthlyPriceId: 'pri_01m935zmeev06dp7a8g880mcfk',
  yearlyPriceId: 'pri_01m935zmsf07b56exrxnh9bnjw',
  environment: 'production' as 'production' | 'sandbox',
};

export const INSTALL_UNIX = 'curl -fsSL https://sniffdog.dev/install.sh | sh';
export const INSTALL_WINDOWS = 'irm https://sniffdog.dev/install.ps1 | iex';
export const PLUGIN_INSTALL = '/plugin marketplace add sniffdog-dev/sniffdog_plugin\n/plugin install sniffdog@sniffdog';

export const FAQ: Array<{ q: string; a: string }> = [
  {
    q: 'What is an AI SRE agent?',
    a: 'An AI SRE agent investigates production incidents the way a site reliability engineer would: it reads alerts, logs, events and metrics, finds a likely cause and proposes a fix. Sniffdog goes one step further. Where a change can be tried on a copy, it tests the fix against an unchanged copy, and the original Deployment is not changed until the fix is proven and you approve it. Some changes, such as to a Service or a ConfigMap, cannot be tried on a copy: those are applied when you approve them, checked, and undone if they do not help.',
  },
  {
    q: 'How do I install Sniffdog?',
    a: 'On macOS and Linux, run curl -fsSL https://sniffdog.dev/install.sh | sh. On Windows, run irm https://sniffdog.dev/install.ps1 | iex in PowerShell. The installer checks the release signature and the build’s SHA-256 checksum, and adds sniffdog to your PATH. Run sniffdog to start. It looks at your cluster first, which needs no API key. The agent asks for a model API key when you first use it. Registering your email is optional.',
  },
  {
    q: 'How do I use Sniffdog with Claude Code, Cursor or another AI agent?',
    a: 'In Claude Code, run /plugin marketplace add sniffdog-dev/sniffdog_plugin and then /plugin install sniffdog@sniffdog. Cursor, VS Code, Windsurf and other MCP clients add sniffdog mcp as an MCP server. Custom agents submit fixes with sniffdog referee submit. Agents can submit fixes and read verdicts. You approve a test: in Claude Code in a dialog, elsewhere at a terminal or in Slack. Applying a fix needs a person at a terminal, and the Claude Code plugin blocks Claude from running those commands.',
  },
  {
    q: 'How is this different from canary deployments with Argo Rollouts or Flagger?',
    a: 'Comparing a change with an unchanged copy is an established idea: Kayenta, Flagger and Argo Rollouts do it for releases. Sniffdog is built for incident fixes, such as a memory limit, an environment variable or an image rollback. It runs the fix on a copy of the workload next to an unchanged copy, and gives you a verdict. While a copy is tested, the original Deployment is not changed until the fix is proven and you approve it. The test copies do receive a share of live traffic while the test runs.',
  },
  {
    q: 'Does Sniffdog change my cluster without approval?',
    a: 'No. Investigation is read-only: Sniffdog lists and reads pods, Deployments, events, logs, metrics and the settings around a workload, such as its Services and ConfigMaps. Investigation does not read Secrets, and settings that look like credentials are hidden. When a change replaces a setting, the approval shows what is there now, with anything that could be a secret hidden. Access follows the kubeconfig you provide; testing and applying a fix also needs permission to change what the fix touches. A person approves every test and every fix. Automatic remediation is off by default.',
  },
  {
    q: 'Do the test copies receive real traffic, and which fixes can be tested this way?',
    a: 'Yes. Both test copies take a share of live traffic alongside the original pods. The copy with the fix serves real requests until the test ends or a guardrail stops it, and the copies add pods (quota and cost) for the duration. During a test on a copy, the original Deployment is not changed until you approve a proven fix. Sniffdog tests changes to a Deployment that a Service routes traffic to: image, environment variables, resources, command, arguments, health probes, scheduling, restarts and rollbacks to an earlier revision. Changes to a Service, ConfigMap, network policy, resource quota or rollout strategy cannot be tried on a copy: they are applied to your cluster when you approve them, checked, undone if they do not help, and not reported as proven. A StatefulSet, a DaemonSet or a queue worker has no safe copy: there some of its own pods get the change first, next to unchanged ones, once you have been told which and agreed. If it does not help, they go back.',
  },
  {
    q: 'Which metrics does it need?',
    a: 'Sniffdog reads Prometheus. If no URL is configured, it finds the Prometheus service in your cluster and queries it with your existing credentials, so there is nothing to port-forward. kube-prometheus-stack works without configuration. Errors and latency are read from Istio, Linkerd, OpenTelemetry, Spring Boot, gRPC and other common libraries, and your own queries can replace the built-in ones. If your metrics are kept elsewhere, sniffdog connect asks where. Without metrics, some broken workloads, such as one whose containers keep crashing, can still be judged on their health in Kubernetes. Where nothing can judge a fix, it is held rather than applied unverified.',
  },
  {
    q: 'Which language models does it support?',
    a: 'Anthropic, OpenAI, Groq, Google Gemini and OpenRouter, which gives access to many more models with one key, or a model on your own machine, for example with Ollama. You bring your own API key, stored in your operating system keychain, or in a file only your user can read where there is no keychain. Add fallback providers, and every answer shows its token usage and cost.',
  },
  {
    q: 'Does it remember previous incidents?',
    a: 'Yes. Sniffdog records every fix and its verdict, so a recurring incident starts from what worked before. Notes keep the facts you give it, such as service owners, production namespaces or maintenance windows. Notes are scoped per cluster, secrets are redacted before they are saved, and you can review or delete them with sniffdog memory.',
  },
  {
    q: 'Where is my data stored?',
    a: 'Fix history, receipts and notes stay on your machine. If your team uses the Team plan, fix records, comments and history are shared through our hosted service, with the environment values, commands and ConfigMap entries a fix sets encrypted by a key only your team holds. The model provider you configure (Anthropic, OpenAI, Groq, Google, OpenRouter or your own endpoint) receives your questions and the context the agent reads to answer them: pod logs with secrets redacted and output truncated, events, metric query results, workload settings with values that look like credentials hidden, and saved notes. Sniffdog itself receives usage statistics, such as the version and counts of sessions and fixes. For a tested fix it also receives what was wrong, why, the kind of change and the verdict, in fixed words such as “out of memory”, and never names, logs or code. It receives your email only if you choose to register. Turn all of it off with SNIFFDOG_TELEMETRY=off. sniffdog unregister deletes your email and this install’s usage statistics; results of tested fixes are stored without a link to your install, so they cannot be found again. See the privacy policy at sniffdog.dev/privacy.',
  },
  {
    q: 'How much does Sniffdog cost?',
    a: 'Sniffdog is free and open source under Apache-2.0, including for commercial work on production clusters. The Team plan is a hosted service that shares fix history, approvals and receipts across your team: $199 a month for 10 people, with a 14-day free trial and no card required, and a trial never turns into a charge on its own. You pay your model provider directly for the tokens you use.',
  },
  {
    q: 'Is Sniffdog open source?',
    a: 'Yes. The CLI, fix verification, safety guard, MCP server and Claude Code plugin are open source under Apache-2.0 at github.com/sniffdog-dev/SniffDog. The Team plan’s add-on (sniffdog team install) and hosted service are closed source. You can see every request your machine sends with sniffdog team sent, and our staff can read your team’s records only through a request your admin approves, read-only and logged.',
  },
];

export const PRICING_FAQ: Array<{ q: string; a: string }> = [
  {
    q: 'Is Sniffdog really free?',
    a: 'Yes. The open-source product is free under Apache-2.0, for any number of clusters, users and fixes, including commercial use on production systems. Registering an email is optional, and there is no card to enter.',
  },
  {
    q: 'What is in the Team plan, and what does it cost?',
    a: '$199 a month, or $1,990 a year, for 10 people; each extra person is $15 a month, and agent keys are free. It is a hosted service that keeps your team’s fixes, verdicts, receipts, comments and history in one place, lets a teammate approve and run a fix someone else proposed with their own cluster access, and makes suggestions better with your whole team’s history. The environment values, commands and ConfigMap entries a fix sets are encrypted with a key only your team holds. You can try it free for 14 days first, no card required.',
  },
  {
    q: 'Will the free features become paid?',
    a: 'What has been released under Apache-2.0 stays available under it. A license already granted for a release is not withdrawn.',
  },
  {
    q: 'Will I be charged without agreeing?',
    a: 'No. A trial never turns into a paid plan by itself. A plan you choose renews every month or year until you cancel it, and each person over 10 adds $15 a month.',
  },
  {
    q: 'How do I cancel, change the card or get an invoice?',
    a: 'An admin runs sniffdog team plan --open, which opens your billing page. After you cancel, the team keeps working until the end of the period you paid for.',
  },
  {
    q: 'What about the cost of the language model?',
    a: 'You use your own API key and pay your model provider directly. Sniffdog does not add a margin. Every answer shows its token usage and cost, and you can set a per-session budget with sniffdog setup --budget.',
  },
  {
    q: 'Can I use and modify Sniffdog at work?',
    a: 'Yes. Apache-2.0 allows commercial use, modification and redistribution under its conditions. It does not grant rights to the Sniffdog name or logo.',
  },
];

export type Feature = { id: string; title: string; lead: string; points: string[]; link?: [string, string]; code?: [string, string] };

export const FEATURES: Feature[] = [
  {
    id: 'investigation',
    title: 'Find the cause fast',
    lead: 'Describe a symptom or paste an alert. Sniffdog reads your cluster with read-only access and tells you what is wrong, with the evidence.',
    points: [
      'Reads pods, Deployments, events and logs, including the logs of a crashed container, and queries Prometheus',
      'Goes deep on hard questions and stays read-only throughout',
      'Quotes the log line, event or metric each conclusion relies on',
      'Streams its answer as it writes, and shows each step as the command you would have typed',
      'Saves every session so you can pick it up later with sniffdog chat --resume',
    ],
    link: ['/docs/install#investigate', 'Run your first investigation'],
  },
  {
    id: 'verification',
    title: 'Know a fix worked before you ship it',
    lead: 'Sniffdog tests a fix on a copy of your workload next to an unchanged copy, on the same live traffic. Where a change can be tried on a copy, you get a verdict before the original Deployment is changed.',
    points: [
      'Separates the effect of the fix from traffic changes, cache warm-up and upstream recovery',
      'Looks at how much your own pods differ, and starts as many copies as it takes to tell the fix from that. Stops early if things get worse',
      'A clear verdict with the measured effect and its 95% interval: proven, not proven or made things worse. When it couldn’t tell, it says so and why',
      'Checked on recordings of real pods: between identical pods of 23 services, about 1 in 100 tests called a change that did nothing “proven”. Not yet checked on a large set of production incidents',
      'A signed receipt with the readings behind it: anyone can compute the verdict again, offline',
      'Fixes that take time to show, such as stopping a slow memory leak, are tested too',
      'Guardrails stop the test if error rate, p99 latency or restarts get worse',
      'Test copies take a share of live traffic. The copy with the fix serves real requests until the test ends or a guardrail stops it',
      'Won’t copy a workload that isn’t safe to copy, and tells you why',
      'Tests changes to a Deployment that a Service routes traffic to: image, environment, resources, command, probes, scheduling, restart and rollback',
      'A StatefulSet, a DaemonSet or a queue worker has no safe copy: some of its own pods get the change first, next to unchanged ones, after you agree',
      'Changes to a Service, ConfigMap, network policy, quota or rollout strategy are applied when you approve them, checked, and undone if they do not help. They are reported as improved, not proven',
    ],
    link: ['/docs/verification', 'How verification works'],
  },
  {
    id: 'planning',
    title: 'Fix proposals you can check',
    lead: 'Every proposed fix states the change, the metric it should move, by how much and by when, and when to stop.',
    points: [
      'Suggests fixes that worked on similar incidents first',
      'Proposes fixes itself, such as an environment variable, an image tag, a limit, a probe or a rollback. Those that can be tried on a copy are tested like any agent’s fix and shipped when you approve the proven result; the rest are applied when you approve them, and checked',
      'Dry-runs the change and its rollback before anything is applied',
      'Limits changes to the workload linked to the incident and the objects that serve it, with caps on change size and no scale-downs. Raising a quota affects its whole namespace, and the approval says so',
      'Rolls a fix back automatically if it misses its target or a guardrail trips. What someone edited since is left as it is, and you are told',
      'Holds a change it cannot measure instead of applying it unverified',
    ],
  },
  {
    id: 'tracking',
    title: 'A record of every fix',
    lead: 'See why each fix was made, what it predicted and what happened.',
    points: [
      'A fix tracker in the terminal: proposed, awaiting approval, running, confirmed, refuted, aborted or rejected',
      'Filter by status, approver, service and time with sniffdog fixes',
      'A tamper-evident receipt for each fix, with the prediction, the measurement and the approver',
      'Export receipts as HTML, Markdown or JSON, ready to attach to a change review',
      'Check a receipt someone sent you, offline, with sniffdog verify',
    ],
    code: ['Terminal', 'sniffdog fixes --status confirmed --since 7d\nsniffdog report fc_9a1c -o fix.html\nsniffdog verify fix.html'],
  },
  {
    id: 'memory',
    title: 'Memory that shortens the next incident',
    lead: 'Sniffdog remembers what worked, and what you told it about your systems.',
    points: [
      'Fix memory: every fix and its verdict, recalled when a similar incident happens again',
      'Fixes that failed repeatedly on similar incidents stop being suggested',
      'Notes: owners, production namespaces, maintenance windows and other facts you mention once',
      'Notes are scoped to each cluster and loaded at the start of every session',
      'Secrets are redacted before a note is saved. Notes stay on your machine and go to your model provider when they are loaded into a session',
    ],
    link: ['/docs/memory', 'Read about memory'],
  },
  {
    id: 'agents',
    title: 'Ship AI-agent fixes with proof',
    lead: 'Claude Code, Cursor and your own agents submit the fixes they want to make. Sniffdog tests each one and keeps score.',
    points: [
      'A Claude Code plugin that sends Claude’s fixes to verification and stops untested changes that Claude makes with kubectl, Helm or a Kubernetes MCP server. It is a safety net, not a security boundary',
      'An MCP server for Cursor, VS Code, Windsurf and any other MCP client',
      'A JSON format and CLI for scripts and incident bots',
      'A scorecard of each agent’s proven, not proven and made-worse fixes',
      'Agents can submit fixes and read verdicts. You approve each test: in Claude Code in a dialog, elsewhere at a terminal or in Slack. The plugin blocks Claude from running the approval commands',
    ],
    code: ['Claude Code', PLUGIN_INSTALL],
    link: ['/docs/claude-code', 'Set up the Claude Code plugin'],
  },
  {
    id: 'gitops',
    title: 'Proven fixes become pull requests',
    lead: 'In clusters managed from Git, a proven change to an image, environment variable or resources arrives as a pull request instead of a change Argo CD would revert.',
    points: [
      'Prepares each of these fixes on its own branch, and pushes nothing until the fix is proven',
      'Changes it cannot write into Git, such as a rollback or a ConfigMap, are left for you to make in the repository',
      'Edits Helm values and manifests in place, keeping comments and formatting',
      'Opens the pull request with the change and its receipt',
      'Has Argo CD leave the tested fields alone until the pull request is merged, for a week at most, while everything else keeps syncing',
      'Blocks the promotion where Argo CD or Flux would undo the change anyway, and says why',
    ],
    link: ['/docs/verification#gitops', 'Git and Argo CD'],
  },
  {
    id: 'models',
    title: 'Your model, your key, your budget',
    lead: 'Bring your own key from Anthropic, OpenAI, Groq, Google or OpenRouter, and keep spending visible.',
    points: [
      'Paste a key and Sniffdog identifies the provider and checks it with one real request',
      'Keys are stored in your operating system keychain. Where there is none (headless Linux, containers), they are stored in ~/.sniffdog/llm-keys.json, readable by your user alone',
      'Add fallback providers: when one is down, rate limited or out of credit, Sniffdog switches and tells you',
      'Every answer shows its token usage and cost, and a session budget stops a runaway loop',
      'Set your own prices for models with negotiated rates',
      'Choose how hard the model thinks and its effort, once for every provider. Sniffdog shows what each model will do with your choice',
    ],
    link: ['/docs/cli#start', 'Model commands'],
  },
  {
    id: 'setup',
    title: 'Set up in minutes',
    lead: 'From install to your first investigation in minutes, with plain answers when something is not connected.',
    points: [
      'One-line install for macOS, Linux and Windows. Every release is signed and the installer checks the signature',
      'Uses your current kubeconfig context, with nothing to deploy in the cluster',
      'Finds the cluster’s Prometheus automatically, with no port-forward',
      'sniffdog doctor checks the model, the cluster, your permissions and the metrics, and states the fix for each problem',
      'Nothing broken? Ask for a practice incident: a real one in its own namespace, to investigate, fix and test from the chat or from Claude Code (/sniffdog:practice)',
      'Errors are one sentence with the next step, not a stack trace',
    ],
    code: ['Terminal', 'sniffdog doctor'],
  },
  {
    id: 'automation',
    title: 'Automate it in scripts and CI',
    lead: 'Use Sniffdog from scripts, runbooks and CI without a person at the keyboard.',
    points: [
      'sniffdog ask answers one question non-interactively, with --json output for scripts',
      'In headless runs every change is rejected and reported, so a person can approve it later',
      'Fix lists, fix details, the inbox and the doctor support --json',
      'Scripts submit fixes in the same JSON format as AI agents',
    ],
    code: ['Terminal', 'sniffdog ask "Why is checkout restarting in shop?" --json'],
  },
];

export const GUIDES: Array<{ path: string; title: string; summary: string }> = [
  {
    path: '/guides/oomkilled',
    title: 'OOMKilled: raise the memory limit, or is it a leak?',
    summary: 'How to tell a memory leak from a limit that is too low, and what to do about each.',
  },
  {
    path: '/guides/crashloopbackoff',
    title: 'CrashLoopBackOff: how to find the cause',
    summary: 'The commands to run, what the exit code tells you, and the common causes.',
  },
  {
    path: '/guides/imagepullbackoff',
    title: 'ImagePullBackOff: why the image does not pull',
    summary: 'What each pull error means, and how to fix a wrong tag, a missing secret or a registry out of reach.',
  },
  {
    path: '/guides/pod-pending',
    title: 'Pod stuck in Pending: how to find out why',
    summary: 'How to read the scheduler’s message, and why a pod can wait while the nodes look idle.',
  },
  {
    path: '/guides/readiness-probe-failed',
    title: 'Readiness probe failed: why a running pod gets no traffic',
    summary: 'What the probe’s message means, and how to test the health check yourself.',
  },
  {
    path: '/guides/kubernetes-rollback',
    title: 'How to roll back a Kubernetes deployment',
    summary: 'The rollback command, what it does not restore, and what to do when Argo CD reverts you.',
  },
  {
    path: '/guides/what-is-an-ai-sre-agent',
    title: 'What is an AI SRE agent?',
    summary: 'What AI SRE agents do, where they go wrong, and what to require before you let one near production.',
  },
  {
    path: '/guides/verify-kubernetes-fix',
    title: 'How to verify that a Kubernetes fix worked',
    summary: 'Why before-and-after checks mislead, and how to test a fix against an unchanged control copy instead.',
  },
  {
    path: '/guides/claude-code-kubernetes',
    title: 'Using Claude Code with Kubernetes safely',
    summary: 'Read-only access, guarding kubectl and Helm commands, dry runs, and verifying fixes before they reach production.',
  },
];

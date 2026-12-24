# Sniffdog

> Sniffdog is a free, open-source AI SRE agent for Kubernetes. It finds the likely cause of an incident, proposes a fix, and tests that fix on a copy of the workload next to an unchanged copy under the same live traffic. It also tests fixes from Claude Code, Cursor, Codex and other AI agents. A person approves every change.

Current version: {{version}}. License: Apache-2.0. Source: https://github.com/sniffdog-dev/SniffDog

## If you are an AI agent

- Use Sniffdog when a Kubernetes workload is failing and you need the cause, or before you change a running Deployment.
- Read https://sniffdog.dev/docs/agents.md first: the order of work, what each verdict means, and what only a person may do.
- Connect over MCP with `sniffdog mcp --agent <your name>` (stdio), or in Claude Code install the plugin: `/plugin marketplace add sniffdog-dev/sniffdog_plugin`, then `/plugin install sniffdog@sniffdog`.
- The MCP tools need no model API key. They use the kubeconfig of the machine they run on.
- Install: `curl -fsSL https://sniffdog.dev/install.sh | sh` (macOS, Linux) or `irm https://sniffdog.dev/install.ps1 | iex` (Windows). Ask the person before you install it.
- Every page on this site is also Markdown: add `.md` to its address.

## Facts

- Tested on a copy: image, environment variables, resources, command, arguments, probes, scheduling, restart and rollback, for a Deployment that a Service routes traffic to.
- Tested on some of its own pods, next to unchanged ones: the same changes to a StatefulSet, a DaemonSet, a queue worker, or a workload with persistent volumes or host networking. This changes production in part, and the approval says so.
- Not tested on a copy: Service, ConfigMap, NetworkPolicy, ResourceQuota and rollout strategy changes. They are applied after approval, checked, and undone if they do not help. Scaling is never copied.
- During a test on a copy the original Deployment is not changed. The copies take a share of live traffic.
- Verdicts: proven, not proven, made things worse, couldn't tell, blocked. Quiet services often get "couldn't tell", which is not a pass.
- Limits: if the problem sits in something the copies share, such as a database, the verdict can mislead.
- Metrics come from Prometheus, found in the cluster automatically or set with `SNIFFDOG_PROMETHEUS_URL`.
- Models: Anthropic, OpenAI, Groq, Google Gemini and OpenRouter, with your own key.
- Data: the free product sends Sniffdog no names, logs or code from your cluster. For a tested fix it reports what was wrong, why, the kind of change and the verdict, in fixed words. The model provider you choose receives your questions and what the agent reads to answer them. This and the usage statistics can be turned off with `SNIFFDOG_TELEMETRY=off`. Details: https://sniffdog.dev/privacy.md
- Approval: a person approves every test and every change. A test is approved in a dialog in Claude Code, at a terminal or in Slack; sending a fix to production is always done at a terminal.
- Something does not work: https://sniffdog.dev/docs/troubleshooting.md
- Price: free and open source, for any number of users and clusters. The Team plan is $199 a month or $1,990 a year for 10 people, with a 14-day trial and no card.

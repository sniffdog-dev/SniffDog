# Sniffdog Check

Find out what is wrong in a Kubernetes cluster, and why.

One command looks at the whole cluster: nodes, DNS, networking, scheduling, storage, certificates, rollouts, jobs and
workloads. For each problem it tells you what is broken, the likely cause and the next step.

- **It only reads.** It sends nothing but GET requests to your cluster, and never asks for Secrets.
- **No account, no AI key.** It uses the kubeconfig you already have, and sends nothing to us.
- **It says what it could not check.** Missing permissions count as unknown, never as healthy.

## Install

You need Python 3.11 or newer and [uv](https://docs.astral.sh/uv/).

```sh
uv tool install git+https://github.com/sniffdog-dev/SniffDog
```

## Use

```sh
sniffdog-check                 # the whole cluster
sniffdog-check -n shop         # what matters to one namespace
sniffdog-check --all           # also notices, evidence, and what was not checked
sniffdog-check --fail-on broken  # exit code 1 when something is broken, for CI
```

An example:

```
dev: 84 checks made

BROKEN  shop/checkout: 2 pods of 2 run out of memory (limit 256Mi) and are killed
  why   Every replica does it, so it is likely how this workload is set up or built, not one bad pod.
  next  Raise the memory limit or find what grew; roll back if this started with the new version.
        $ kubectl -n shop logs checkout-7d6ddbf4f9-a --previous
```

Some checks need metrics. Sniffdog Check finds a Prometheus in the cluster by itself, or you name one with
`--prometheus URL`. Without one, the other checks still work.

## With an AI agent

Your agent can run the same checks over MCP. It gets one tool, and that tool only reads.

```sh
claude mcp add sniffdog-check -- sniffdog-check mcp
```

Cursor, VS Code and other clients: add `sniffdog-check mcp` as a stdio server.

## Permissions

The built-in role `view` is enough for your namespaces. Nodes, volumes and other cluster-wide things need a role that may
list them. Whatever your account may not read is listed as not checked.

## Does the fix work?

Sniffdog Check finds the problem. [Sniffdog](https://sniffdog.dev), a separate program, tests the fix on real traffic before you roll it out.
It is not open source and not free: Personal is $19 a month for one person, Team is $199 a month for 10 people. Both open with the next version,
and you can [ask for early access](https://sniffdog.dev/early-access). Versions up to 0.5.0 stay under Apache-2.0.

## Sniffdog on Glama

The MCP server is also listed on [Glama](https://glama.ai/mcp/servers/sniffdog-dev/SniffDog).

## License

Apache-2.0. The Sniffdog name and logo are not part of it.

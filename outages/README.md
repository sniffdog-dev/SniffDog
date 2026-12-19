# Public Kubernetes outages, rebuilt

Each outage here follows a public write-up. It is rebuilt on a fresh test cluster, and Sniffdog is asked what is wrong.
Results: https://sniffdog.dev/outages

## Run it

In a fork, start the `outages` workflow and choose a Sniffdog version. On a machine with Docker, kind, kubectl and Sniffdog:

```
python outages/run.py dns     # or webhook, label, memory, priority
```

It creates a kind cluster named `kind` and breaks it. Delete it with `kind delete cluster`.

## Rules

`sniffdog brief` is run as released: read-only, with no AI model and no Prometheus.

1. Sniffdog is run once while the cluster is healthy.
2. The outage is planted, and the damage is confirmed without Sniffdog.
3. Sniffdog is asked at once, then every minute for up to 10 minutes.

| Result | Meaning |
|---|---|
| found | one finding, marked broken or at risk, names the cause as something happening now |
| warned only | the cause is named only as something that could happen |
| symptom only | the damage is named, but not its cause |
| missed | none of these |

The patterns each answer must match are in `scenarios.py`, with what each rebuild does differently from the original.

## What the results do not show

- A small cluster copies the failure, not the company's system. This does not show that Sniffdog would have prevented it.
- Sniffdog's cluster checks were written after reading public outages, these among them.

## Changes to the rules

The patterns were written before the first run, on 19 December 2026. One rule was made stricter that day: for the webhook outage, a
warning about what could happen had counted as found in a version under test. It now counts as "warned only". No result of
0.2.11 changed.

The Reddit rebuild was also changed that day, to match the post more closely: it now has both kinds of route reflector peering, one
among the reflectors and one from every other node to them, instead of a single one.

"""Under which names an app's requests are counted.

Memory, CPU and restarts have the same names in every cluster. Errors and latency do not: they come from the app's own
library, or from a service mesh or an eBPF tool around it, and each names them differently. This file knows the names of
the common ones, finds out which of them a workload's pods have, and writes the queries.

How one is chosen, so that the numbers are right or there are none:

* Only what is counted **per pod** is used. An ingress counts per service, which can't tell two copies apart.
* Only **incoming** requests. A mesh counts both ways, and libraries for outgoing calls have similar names.
* Each number comes from **one** metric, never from a sum of two: a mesh and the app both count the same request. The mesh goes
  first, because it also sees the requests the app never answered, unless it sees only a small part of them. What it does not
  have (Hubble without its histogram, say) may still come from the app: each number says which metric it is from.
* What counts as an error: a status of 500 or above; for gRPC the codes OpenTelemetry calls errors of the server.
* The 99th percentile needs a histogram. A mean is never shown in its place.

The choice is made once, on the workload as it runs, and kept for a whole test: both sides are read the same way.

The names were looked up in each project's own source or documentation in December 2026.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field, replace
from typing import Iterable

METRICS = ("error_rate", "p99_latency", "requests_per_second")  # what this file is about
TRAFFIC = "traffic"  # not a metric one can claim: how much each pod is sent

# How the pod and its namespace are called on a series: by what scraped it (Prometheus Operator and most charts; older
# charts; older Istio and Kubernetes), or by who measured it from outside the pod (OpenTelemetry and Beyla; Hubble; a
# collector whose own pod took the plain name).
WHERE = (("pod", "namespace"), ("k8s_pod_name", "k8s_namespace_name"), ("kubernetes_pod_name", "kubernetes_namespace"),
         ("pod_name", "namespace"), ("destination_pod", "destination_namespace"), ("exported_pod", "exported_namespace"))
# stands for the names of the workload's pods, here and in the queries people write (``kinds.pod_names`` says what they are)
PODS = "$deployment-[a-z0-9]+-[a-z0-9]+"

HTTP_LABELS = ("http_response_status_code", "http_status_code", "status_code", "code", "status", "http_code", "http_status")
GRPC_LABELS = ("grpc_code", "rpc_grpc_status_code", "rpc_response_status_code", "rpc_status_code", "grpc_status")
_OTHERS = ("reporter", "direction", "classification", "response_code", "quantile", "container")
_HTTP = re.compile(r"[1-5](\d\d|[xX][xX])")
_GRPC = re.compile(r"\d|1[0-6]|OK|Ok|[A-Z][a-z]+([A-Z][a-z]+)*|[A-Z]+(_[A-Z]+)*")
# UNKNOWN, DEADLINE_EXCEEDED, UNIMPLEMENTED, INTERNAL, UNAVAILABLE and DATA_LOSS, as numbers, as Go and as Java write them
GRPC_BAD = ("2|4|12|13|14|15|Unknown|DeadlineExceeded|Unimplemented|Internal|Unavailable|DataLoss|"
            "UNKNOWN|DEADLINE_EXCEEDED|UNIMPLEMENTED|INTERNAL|UNAVAILABLE|DATA_LOSS")


@dataclass(frozen=True)
class Family:
    """How one library, mesh or tool counts requests."""

    who: str
    count: str  # the counter of requests; "" when only the histogram counts them
    time: str = ""  # the histogram of their duration, without _bucket
    ms: bool = False  # it is in milliseconds, not seconds
    only: tuple[str, ...] = ()  # (label, value) it has to have: the pod as the one who answers
    bad: tuple[str, ...] = ()  # what an error looks like; () = by the status label it has
    needs: tuple[str, ...] = ()  # labels without which it is something else that has the same name
    around: bool = False  # it sees the requests from outside the app


FAMILIES = (
    Family("Istio", "istio_requests_total", "istio_request_duration_milliseconds", ms=True, around=True,
           only=("reporter", "destination"), needs=("response_code",),
           # a gRPC call that failed is a 200 with a status of its own
           bad=('response_code=~"5.."', f'response_code!~"5..",grpc_response_status=~"{GRPC_BAD}"')),
    Family("Linkerd", "response_total", "response_latency_ms", ms=True, around=True, only=("direction", "inbound"),
           needs=("classification",), bad=('classification="failure"',)),
    Family("Hubble", "hubble_http_requests_total", "hubble_http_request_duration_seconds", around=True,
           only=("reporter", "server")),
    # the convention of Prometheus' own client libraries; Express, Fastify, FastAPI, Fiber and .NET follow it too
    Family("Prometheus clients", "http_requests_total", "http_request_duration_highr_seconds"),  # FastAPI's finer one
    Family("Prometheus clients", "http_requests_total", "http_request_duration_seconds"),
    Family("prometheus-net", "http_requests_received_total", "http_request_duration_seconds"),
    Family("OpenTelemetry", "", "http_server_request_duration_seconds"),  # also .NET itself and Beyla
    Family("OpenTelemetry", "", "http_server_request_duration"),  # Node's exporter leaves the unit out: seconds as well
    Family("OpenTelemetry", "", "http_server_duration_milliseconds", ms=True),  # its names until 2023
    Family("OpenTelemetry", "", "http_server_duration_ms", ms=True),
    Family("OpenTelemetry", "", "http_server_duration", ms=True),
    Family("Spring Boot", "", "http_server_requests_seconds"),  # Micrometer: also Quarkus and Micronaut
    Family("Spring Boot", "", "http_server_requests_milliseconds", ms=True),  # ... sent by OTLP instead of scraped
    Family("Ktor", "", "ktor_http_server_requests_seconds"),
    Family("Vert.x", "vertx_http_server_requests_total", "vertx_http_server_response_time_seconds"),
    Family("Ruby (Rack)", "http_server_requests_total", "http_server_request_duration_seconds"),
    Family("Flask", "flask_http_request_total", "flask_http_request_duration_seconds"),
    Family("Django", "django_http_responses_total_by_status_total", "django_http_requests_latency_including_middlewares_seconds"),
    Family("Starlette", "starlette_requests_total", "starlette_request_duration_seconds"),
    Family("Starlette", "starlette_responses_total", "starlette_requests_processing_time_seconds"),
    Family("Rails", "rails_requests_total", "rails_request_duration_seconds"),
    Family("Rails", "ruby_http_requests_total", "ruby_http_request_duration_seconds"),
    Family("Axum", "axum_http_requests_total", "axum_http_requests_duration_seconds"),
    Family("Echo", "echo_requests_total", "echo_request_duration_seconds"),
    Family("Gin", "gin_requests_total", "gin_request_duration_seconds"),
    Family("Phoenix", "*_prom_ex_phoenix_http_requests_total", "*_prom_ex_phoenix_http_request_duration_milliseconds", ms=True),
    Family("nginx", "nginx_http_requests_total"),  # no word about how they ended
    # an ingress controller, when it is the workload itself: then its pods are its own
    Family("Traefik", "traefik_entrypoint_requests_total", "traefik_entrypoint_request_duration_seconds"),
    Family("ingress-nginx", "nginx_ingress_controller_requests", "nginx_ingress_controller_request_duration_seconds"),
    Family("gRPC", "grpc_server_handled_total", "grpc_server_handling_seconds"),
    Family("gRPC", "grpc_server_handled_total", "grpc_server_handled_latency_seconds"),  # Java
    Family("gRPC", "", "rpc_server_call_duration_seconds"),  # OpenTelemetry
    Family("gRPC", "", "rpc_server_call_duration"),
    Family("gRPC", "", "rpc_server_duration_milliseconds", ms=True),
    Family("gRPC", "", "rpc_server_duration_ms", ms=True),
    Family("gRPC", "", "rpc_server_duration", ms=True),
)
OUTGOING = re.compile(r"(^|_)(clients?|outgoing|outbound|egress|upstream|external|downstream_call)_|promhttp_|^istio_|^envoy_|^hubble_")
_COUNTS = re.compile(r"(requests?|responses?|handled|calls?)(_total|_count)?$|(duration|latency|time)_(seconds|milliseconds|ms)_count$")
# what the first question looks through; a pod's other metrics are not even counted
WORDS = "up|target_info|.*(http|rpc|request|response|handled|handling|latency).*|.*_calls?(_total|_count)"
NOT_WORDS = ".*(_bytes|_sum|_created|_max|_size)(_bucket|_count)?"


# ── what somebody named by hand ──────────────────────────────────────────────

def written() -> dict:
    """The file SNIFFDOG_PROM_QUERIES names, or the JSON it holds itself. {} without one."""
    text = os.getenv("SNIFFDOG_PROM_QUERIES", "").strip()
    if not text:
        return {}
    if not text.startswith("{"):
        with open(text, encoding="utf-8") as fh:
            text = fh.read()
    return json.loads(text)


_NAME = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*")


def is_name(value) -> bool:
    """A metric's name rather than a query."""
    return isinstance(value, str) and bool(_NAME.fullmatch(value.strip()))


def named(entries: dict) -> tuple[Family, ...]:
    """The families somebody described by their names only: {"requests": "checkout_calls_total", "latency": "checkout_seconds"}.
    A list of names is tried in its order. How a name ends says its unit, as Prometheus asks for."""
    def names(*keys: str) -> list[str]:
        found = [v for k in keys for v in (entries.get(k) if isinstance(entries.get(k), list) else [entries.get(k)])]
        return [v.strip() for v in found if is_name(v)]

    counts = list(dict.fromkeys(names("requests", "error_rate", "requests_per_second")))
    times = list(dict.fromkeys(re.sub(r"_(bucket|count|sum)$", "", n) for n in names("latency", "p99_latency")))
    return (*(Family(n, n) for n in counts), *(Family(n, "", n, ms=bool(re.search(r"_(milliseconds|millis|ms)$", n))) for n in times))


# ── the questions ────────────────────────────────────────────────────────────

def _pods(pod: str, namespace: str) -> str:
    return f'{namespace}="$namespace",{pod}=~"{PODS}"'


_LABELS = ", ".join(("__name__", *HTTP_LABELS, *GRPC_LABELS, *_OTHERS))


# Each question is a list of parts. Together they are one query (put "or" between them); a store that takes no query of that length is
# asked for a few at a time, and the answer is the same.

def first_question(own: tuple[Family, ...] = ()) -> list[str]:
    """Which metrics about requests these pods have, and with which labels. Of a histogram only one bucket is counted."""
    words = "|".join([WORDS, *dict.fromkeys(n for f in own for n in (f.count, f.time, *_parts(f.time)) if n)])
    return [f'label_replace(count by ({_LABELS}) ({{__name__=~"{words}",__name__!~"{NOT_WORDS}",le=~"|[+]Inf",{_pods(*where)}}}), '
            f'"at", "{i}", "", "")' for i, where in enumerate(WHERE)]


def by_exact_names(names: list[str]) -> list[str]:
    """The same for a service that takes no pattern for a name (Google's and Azure's): one part for each name there is."""
    def one(name: str) -> str:
        bucket = 'le="+Inf",' if name.endswith("_bucket") else ""
        return f'label_replace(count by ({_LABELS}) ({name}{{{bucket}{_pods(*WHERE[0])}}}), "as", "{name}", "", "")'

    return [one(n) for n in names]


def _parts(time: str) -> tuple[str, ...]:
    return (f"{time}_bucket", f"{time}_count") if time else ()


def known_names(there: list[str], own: tuple[Family, ...] = ()) -> list[str]:
    """Those of a store's metric names that a family here uses."""
    wanted = [re.escape(n).replace(r"\*", ".+") for f in (*own, *FAMILIES) for n in (f.count, f.time, *_parts(f.time)) if n]
    pattern = re.compile("|".join(["up", *wanted]))
    return [n for n in there if pattern.fullmatch(n)][:40]


# ── the answers ──────────────────────────────────────────────────────────────

@dataclass
class _Metric:
    """One metric name on these pods: which values its labels have."""

    labels: dict[str, set] = field(default_factory=dict)
    containers: set = field(default_factory=set)


@dataclass
class Candidate:
    family: Family
    count: str  # what is counted
    time: str  # its histogram, or ""
    at: int  # which labels name the pod
    native: bool = False  # a histogram without buckets of its own
    status: str = ""
    mean_only: str = ""  # a duration that is only kept as a sum
    summary: bool = False  # ... or as percentiles that can't be put together
    several: bool = False  # more than one container of the pod counts the same
    container: str | None = None  # ... then the one to go by ("" for a series that names none)
    given: bool = False  # somebody named it: that is not weighed against others

    def series(self, name: str, *more: str) -> str:
        only = [f'{self.family.only[0]}="{self.family.only[1]}"'] if self.family.only else []
        box = [f'container="{self.container}"'] if self.container is not None else []
        return f"{name}{{{','.join([_pods(*WHERE[self.at]), *only, *box, *more])}}}"

    def requests(self, *more: str, window: str = "2m") -> str:
        rate = f"rate({self.series(self.count, *more)}[{window}])"
        return f"histogram_count({rate})" if self.native and self.count == self.time else rate

    @property
    def errors(self) -> tuple[str, ...]:
        """What tells a failed request from the others; () when nothing does."""
        if self.family.bad:
            return self.family.bad
        if self.status in GRPC_LABELS:
            return (f'{self.status}=~"{GRPC_BAD}"',)
        if self.status == "http_response_status_code":  # a request that broke off before there was a status
            return (f'{self.status}=~"5.."', f'{self.status}="",error_type!=""')
        return (f'{self.status}=~"5.."',) if self.status else ()

    def queries(self) -> dict[str, dict]:
        """{metric: {"from": the name a person reads, "query": the template}}"""
        every = f"sum({self.requests()})"
        pod = WHERE[self.at][0]
        out = {"requests_per_second": {"from": self.count, "query": every},
               TRAFFIC: {"from": self.count, "query": f"sum by ({pod}) ({self.requests()})"}}
        if self.errors:
            failed = " or ".join(self.requests(bad) for bad in self.errors)
            # most libraries write down the first error only when it happens: until then the rate is 0, not unknown
            out["error_rate"] = {"from": self.count, "query": f"100 * (sum({failed}) or 0 * {every}) / {every}"}
        if self.time:
            factor = "" if self.family.ms else "1000 * "
            of = (f"sum(rate({self.series(self.time)}[2m]))" if self.native
                  else f"sum by (le) (rate({self.series(self.time + '_bucket')}[2m]))")
            out["p99_latency"] = {"from": self.time, "query": f"{factor}histogram_quantile(0.99, {of})"}
        return out


def _status(labels: dict[str, set]) -> str:
    """The label that says how a request ended, going by its values."""
    for label in HTTP_LABELS:
        if any(_HTTP.fullmatch(v) for v in labels.get(label) or ()):
            return label
    return next((g for g in GRPC_LABELS if any(_GRPC.fullmatch(v) for v in labels.get(g) or ())), "")


def _seen(rows: list[dict]) -> dict[tuple[int, str], _Metric]:
    out: dict[tuple[int, str], _Metric] = {}
    for row in rows:
        labels = dict(row.get("metric") or {})
        name, at = labels.pop("as", "") or labels.pop("__name__", ""), labels.pop("at", "0")
        if not name or not str(at).isdigit():
            continue
        labels.pop("__name__", None)
        m = out.setdefault((int(at), name), _Metric())
        m.containers.add(labels.pop("container", ""))
        for k, v in labels.items():
            if v:
                m.labels.setdefault(k, set()).add(v)
    return out


_ANYBODYS = frozenset(("api", "app", "service", "server", "svc", "web", "backend", "frontend", "http", "https", "grpc", "rest", "proxy"))


def _own_prefix(workload: str, seen: dict) -> tuple[Family, ...]:
    """An app that puts its own name first, as Prometheus recommends: ``checkout_http_requests_total`` in ``checkout-api``.
    With another name in front it may count the calls to somebody else, so that one is only mentioned."""
    ours, out = set(re.split(r"[^a-z0-9]+", workload.lower())), []
    for name in sorted({n for _, n in seen}):
        count = re.fullmatch(r"(.+?)((?:_http|_http_server|_grpc_server)?_requests?)_total", name)
        time = re.fullmatch(r"(.+?)(?:_http|_http_server|_grpc_server)?_requests?_(?:duration|latency)_(seconds|milliseconds|ms)(?:_bucket|_count)?", name)
        if not (count or time) or OUTGOING.search(name):
            continue
        prefix = set((count or time)[1].lower().split("_"))
        if not prefix <= ours or prefix <= _ANYBODYS:
            continue
        out.append(Family(workload, name, f"{count[1]}{count[2].removesuffix('s')}_duration_seconds") if count
                   else Family(workload, "", re.sub(r"_(bucket|count)$", "", name), ms=time[2] != "seconds"))
    return tuple(sorted(dict.fromkeys(out), key=lambda f: not f.count))  # a counter before a histogram's own count


def _spelled(pattern: str, there: set[str]) -> list[str]:
    if "*" not in pattern:
        return [pattern] if pattern in there else []
    exact = re.compile(re.escape(pattern).replace(r"\*", ".+"))
    return sorted(n for n in there if exact.fullmatch(n))


def candidates(rows: list[dict], workload: str, own: tuple[Family, ...] = ()) -> list[Candidate]:
    """Every way these pods' requests can be read, the preferred ones first: what somebody named, what sees the requests from
    outside the app, then the app's own."""
    seen = _seen(rows)
    out: list[Candidate] = []
    for n, family in enumerate((*own, *FAMILIES, *_own_prefix(workload, seen))):
        for at in range(len(WHERE)):
            here = {n: m for (a, n), m in seen.items() if a == at}
            there = set(here)
            for count in _spelled(family.count, there) or [""]:
                time = family.time.replace("*", count.split("_prom_ex_")[0]) if "*" in family.time else family.time
                c = _candidate(family, count, time, at, here)
                if c and not any((c.count, c.time, c.at) == (o.count, o.time, o.at) for o in out):
                    out.append(replace(c, given=n < len(own)))
    return out[:MOST_ASKED]


def _candidate(family: Family, count: str, time: str, at: int, here: dict[str, _Metric]) -> Candidate | None:
    def fits(name: str) -> bool:
        m = here.get(name)
        return bool(m) and (not family.only or family.only[1] in m.labels.get(family.only[0], ()))

    buckets, plain = bool(time) and fits(f"{time}_bucket"), bool(time) and fits(time)
    summary = plain and "quantile" in here[time].labels
    native = plain and not buckets and not summary
    counted = count if fits(count) else f"{time}_count" if time and fits(f"{time}_count") else time if native else ""
    if not counted:
        return None
    m = here[counted]
    if any(label not in m.labels for label in family.needs):
        return None
    histogram = time if buckets or native else ""
    return Candidate(family, counted, histogram, at, native, _status(m.labels) if not family.bad else "",
                     mean_only=time if time and not histogram and fits(f"{time}_count") else "", summary=summary,
                     several=len(m.containers) > 1)


MOST_ASKED = 8  # ways to read the same requests; a pod with more than a few has none that is better


def second_question(found: list[Candidate]) -> list[str]:
    """How many requests a second each way counts per pod, and where the last bucket of its histogram ends."""
    parts = []
    for i, c in enumerate(found):
        pod, by = WHERE[c.at][0], "container" if c.several else ""
        parts.append(f'label_replace(avg by ({by}) (sum by ({", ".join(x for x in (pod, by) if x)}) ({c.requests(window="5m")})), '
                     f'"as", "{i}", "", "")')
        if c.time and not c.native:
            parts.append(f'label_replace(count by (le) ({c.series(c.time + "_bucket")}), "as", "{i}", "", "")')
    return parts


PROBES = 1.0  # requests a second that may be no more than Kubernetes' probes and Prometheus itself asking
MOST_OF_IT = 0.5  # a source that sees less than this part of the requests is not the one to go by


def ranked(found: list[Candidate], rows: list[dict]) -> list[tuple[Candidate, float]]:
    """The ways that see most of the requests, the preferred ones first, each with the end of its last bucket in milliseconds."""
    rates: dict[int, dict[str, float]] = {}
    ends: dict[int, float] = {}
    for row in rows:
        labels = row.get("metric") or {}
        if not str(labels.get("as")).isdigit():
            continue
        i, value = int(labels["as"]), float((row.get("value") or (0, "NaN"))[1])
        if "le" in labels:
            end = float(labels["le"].replace("+Inf", "inf"))
            if end != float("inf"):
                ends[i] = max(ends.get(i, 0.0), end)
        elif value == value:
            rates.setdefault(i, {})[labels.get("container", "")] = value
    out = []
    best = max((max(r.values()) for r in rates.values()), default=0.0)
    for i, c in enumerate(found):
        seen = rates.get(i) or {}
        rate = max(seen.values(), default=0.0)
        most = MOST_OF_IT * max(best - (PROBES if c.family.around else 0.0), 0.0)
        if not c.given and best and (not rate or rate < most):
            continue
        if c.several and seen:  # a request that passes two containers of the pod, or is scraped twice, is one request
            c = replace(c, container=max(sorted(seen), key=lambda name: (seen[name] >= 0.99 * rate, bool(name))))
        out.append((c, ends.get(i, 0.0) * (1 if c.family.ms else 1000)))
    return out


@dataclass
class Found:
    """How one workload's requests can be read, and what is missing where they can't."""

    readings: dict[str, dict] = field(default_factory=dict)  # metric -> {"from", "query", "ends"?}
    lacks: dict[str, tuple[str, str]] = field(default_factory=dict)  # metric -> (what is the matter, the one next step)


def choose(first: list[dict], second: list[dict], found: list[Candidate], workload: str) -> Found:
    out = Found()
    for c, ends in ranked(found, second):
        for metric, reading in c.queries().items():
            if metric not in out.readings:
                out.readings[metric] = {**reading, **({"ends": ends} if ends and metric == "p99_latency" else {})}
    for metric in METRICS:
        if metric not in out.readings:
            out.lacks[metric] = _lack(metric, first, found)
    return out


def who_counts(names: Iterable[str]) -> list[str]:
    """Whose way of counting requests is found among a store's metric names."""
    there = set(names)
    return list(dict.fromkeys(f.who for f in FAMILIES if any(_spelled(n, there) for n in (f.count, *_parts(f.time)) if n)))


def looked_for() -> str:
    """The families, as a person reads them."""
    names = list(dict.fromkeys(f.who for f in FAMILIES if f.who not in ("ingress-nginx", "Traefik")))
    shown = ["Istio", "Linkerd", "OpenTelemetry", "Spring Boot", "gRPC"]
    return f"{', '.join(shown)} and {len(names) - len(shown)} more"


def close(rows: list[dict]) -> list[tuple[str, str]]:
    """What these pods have that looks like a count of requests, though nobody here knows it: [(name, its status label)]."""
    out = []
    for (_, name), m in sorted(_seen(rows).items()):
        if _COUNTS.search(name) and not OUTGOING.search(name) and name not in {n for f in FAMILIES for n in (f.count, f"{f.time}_count")}:
            out.append((name, _status(m.labels)))
    return sorted(dict.fromkeys(out), key=lambda c: (not c[1], len(c[0])))[:3]


# where the app can't simply add a label
_HOW_THEY_ENDED = {
    "nginx": "Read them from the app behind it, or from a service mesh: nginx's status page does not say how requests ended",
    "Spring Boot": "Let Spring Boot keep the tag `status` on http.server.requests, which it has unless something removes it",
}


def _lack(metric: str, rows: list[dict], found: list[Candidate]) -> tuple[str, str]:
    what = {"error_rate": "errors", "p99_latency": "latency", "requests_per_second": "requests"}[metric]
    names = {n for _, n in _seen(rows)}
    if metric == "p99_latency" and found:
        kept = next((c for c in found if c.mean_only), None)
        if kept is None:
            return (f"its requests are counted ({found[0].count}), but not how long they take",
                    "Let the app record their duration as a histogram")
        how = "as ready-made percentiles, which can't be put together" if kept.summary else "as a mean"
        turn_on = {"Spring Boot": "Set management.metrics.distribution.percentiles-histogram.http.server.requests=true",
                   "Ktor": "Turn on percentiles-histogram for its timer"}.get(
                       kept.family.who, f"Let the app record {kept.mean_only} as a histogram")
        return f"it keeps latency only {how} ({kept.mean_only}), and the 99th percentile needs a histogram", turn_on
    if metric == "error_rate" and found:
        labels = next((m.labels for (_, n), m in _seen(rows).items() if n == found[0].count), {})
        said = next((f"{label} is {' or '.join(sorted(labels[label])[:3])}" for label in HTTP_LABELS if labels.get(label)), "")
        if said:
            return (f"it counts requests ({found[0].count}), but says in words how they ended ({said})",
                    f"Let the label `{said.split()[0]}` hold the HTTP status code, such as 200 or 503")
        return f"it counts requests ({found[0].count}), but not how they ended", _HOW_THEY_ENDED.get(
            found[0].family.who, "Let the app add the HTTP status code to it as a label, such as `code` or `status`")
    if near := close(rows):
        name, status = near[0]
        also = f" ({', '.join(n for n, _ in near[1:])} too)" if near[1:] else ""
        return (f"its pods have no metric about {what} that Sniffdog knows ({looked_for()}), but {name} looks close{also}",
                "If it counts the requests this app answers, "
                f"set SNIFFDOG_PROM_QUERIES='{{\"requests\": \"{name}\"}}'")
    if "target_info" in names:
        return ("its metrics arrive through OpenTelemetry without the name of the pod",
                "Let the store keep the attributes k8s.pod.name and k8s.namespace.name as labels (in Prometheus: "
                "promote_resource_attributes)")
    if "up" in names:
        return (f"its pods are scraped, but have no metric about {what} that Sniffdog knows ({looked_for()})",
                "Turn on request metrics in the app's web framework, or put it into a service mesh")
    return ("the app's own metrics are not in Prometheus, only what Kubernetes measures from outside",
            "Let Prometheus scrape the app (with a PodMonitor or a ServiceMonitor), or put it into a service mesh")

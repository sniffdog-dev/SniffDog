"""Metrics, when there is a Prometheus: at an address you name, or the one in the cluster, read through the API server.

Every metric is optional. Without them the checks that live on metrics say so, and all the others work."""

from __future__ import annotations

import json
import os
from urllib.parse import urlencode

from . import cluster

_NOT = ("operator", "exporter", "alertmanager", "kube-state-metrics", "pushgateway", "adapter", "blackbox", "grafana", "thanos")
_PORTS = ("http-web", "web", "http", "prometheus")


class Prometheus:
    """``ask(path, params)`` returns (status, body)."""

    def __init__(self, where: str, ask) -> None:
        self.where, self._ask = where, ask

    def query(self, promql: str) -> list[dict]:
        status, body = self._ask("/api/v1/query", [("query", promql)])
        if status != 200:
            raise cluster.ApiError(status, "Prometheus")
        return (json.loads(body).get("data") or {}).get("result") or []


def at(url: str) -> Prometheus:
    import urllib3

    token = os.getenv("SNIFFDOG_CHECK_PROMETHEUS_TOKEN")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    pool = urllib3.PoolManager()

    def ask(path, params):
        r = pool.request("GET", f"{url.rstrip('/')}{path}?{urlencode(params)}", headers=headers, retries=False, timeout=10.0)
        return r.status, r.data

    return Prometheus(url, ask)


def _likely(services: list[dict]) -> list[tuple[str, str, int]]:
    """(namespace, name, port) of the services that look like a Prometheus, the likeliest first."""
    found = []
    for s in services:
        meta, spec = s.get("metadata") or {}, s.get("spec") or {}
        name, labels, ports = (meta.get("name") or "").lower(), meta.get("labels") or {}, spec.get("ports") or []
        labelled = "prometheus" in (labels.get("app.kubernetes.io/name"), labels.get("app"))
        if not ports or not ("prometheus" in name or labelled) or any(w in name for w in _NOT):
            continue
        port = next((p["port"] for want in _PORTS for p in ports if p.get("name") == want), None) or ports[0].get("port")
        score = 4 * labelled + 2 * (spec.get("clusterIP") not in (None, "", "None"))
        found.append((-score, meta.get("namespace") or "", meta.get("name") or "", port))
    return [(ns, name, port) for _, ns, name, port in sorted(found)]


def find(api, url: str | None = None) -> Prometheus | None:
    """The Prometheus to ask, or None. Looking for it never fails the check of the cluster."""
    if url := url or os.getenv("SNIFFDOG_CHECK_PROMETHEUS_URL"):
        return at(url)
    try:
        services = cluster.get_json(api, "/api/v1/services", timeout=5).get("items") or []
    except Exception:  # noqa: BLE001
        return None
    for ns, name, port in _likely(services)[:3]:
        base = f"/api/v1/namespaces/{ns}/services/{name}:{port}/proxy"
        prom = Prometheus(f"{ns}/{name}", lambda path, params, base=base: cluster.get(api, base + path, params, timeout=10)[:2])
        try:
            prom.query("vector(1)")
            return prom
        except Exception:  # noqa: BLE001 - the next one may answer
            continue
    return None

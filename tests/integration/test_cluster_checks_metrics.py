"""Every Prometheus query of the cluster checks on a real kube-prometheus-stack: valid, answered, and silent when healthy.

A query with a typo looks exactly like a metric nobody collects, so nothing but a real Prometheus can tell them apart.
CI's ``kind-cluster-metrics`` job runs this with machine and etcd metrics on.
"""

import json
import os
import time

import pytest

from backend.harness.checks.base import METRICS, NOT_MEASURED
from sniffdog import checkup, kit

pytestmark = pytest.mark.skipif(not os.getenv("SNIFFDOG_TEST_CHECK_METRICS"), reason="needs a full kube-prometheus-stack")

# No data here is right: kind's volumes report no usage, and a healthy cluster may have had no failure to count
# (the exporter skips overlay filesystems, which is what / is in kind: those two queries are tried on /var instead)
ROOT_DISK = {"node_disk_available", "node_inodes_free"}
MAY_BE_EMPTY = {"volume_free", "volume_inodes_free", "dns_servfail", "api_errors", "pod_throttled"}


def test_every_query_is_valid_answered_and_quiet_on_a_healthy_cluster():
    clients = kit.kube(quiet=True)
    prom = kit.metrics(clients)
    assert prom is not None, "no Prometheus was found"

    def ask(query: str) -> dict:
        with prom.endpoint.client() as http:
            return http.get("/api/v1/query", params={"query": query}).json()

    queries = {name: q.replace('mountpoint="/"', 'mountpoint="/var"') if name in ROOT_DISK else q for name, q in METRICS.items()}
    invalid = {name: body for name, q in queries.items() if (body := ask(q)).get("status") != "success"}
    assert invalid == {}

    end, empty = time.time() + 600, set(METRICS)
    while empty - MAY_BE_EMPTY and time.time() < end:
        empty = {name for name in empty if not ask(queries[name])["data"]["result"]}
        time.sleep(0 if not empty - MAY_BE_EMPTY else 10)
    for name, q in queries.items():
        rows = ask(q)["data"]["result"]
        print(f"{name}: {len(rows)} series, e.g. {json.dumps(rows[0]) if rows else 'none'}")
    assert empty - MAY_BE_EMPTY == set(), "no data for these"

    report = checkup.check(clients, prom).to_dict()
    for f in report["findings"]:
        print(f"  {f['severity']} {f['check']} {f['ref']}: {f['title']} | {f['evidence'][:2]}")
    # the CI machine's own disk really is nearly full, and on a shared machine sometimes really slow: then that must be reported
    true_here = {"node_disk_full"}
    if max([float(r["value"][1]) for r in ask(queries["etcd_fsync_p99"])["data"]["result"]], default=0.0) >= 0.08:
        true_here.add("etcd_slow_disk")  # reported from 0.1 s; a reading taken a moment later may be a little lower
    assert [f for f in report["findings"] if f["severity"] != "notice" and f["check"] not in true_here] == []
    assert {n["check"] for n in report["not_checked"] if n["why"] != NOT_MEASURED} == set()

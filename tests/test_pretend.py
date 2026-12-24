"""The pretend cluster itself: what the first-hour tests stand on has to answer as a real API server does."""

import json
import urllib.error
import urllib.request

from .pretend import Pretend


def ask(c, path, method="GET", body=None, kind="application/json"):
    r = urllib.request.Request(c.url + path, None if body is None else json.dumps(body).encode(), {"Content-Type": kind}, method=method)
    try:
        with urllib.request.urlopen(r, timeout=5) as a:
            return a.status, json.loads(a.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_it_lists_selects_pages_and_changes_things():
    with Pretend() as c:
        c.workload("shop", "checkout", replicas=3)
        assert len(ask(c, "/api/v1/pods?labelSelector=app%3Dcheckout")[1]["items"]) == 3
        assert len(ask(c, "/api/v1/namespaces/shop/pods?labelSelector=app+in+(cart,checkout),!gone")[1]["items"]) == 3
        first = ask(c, "/api/v1/pods?limit=2")[1]
        assert len(first["items"]) == 2 and len(ask(c, f"/api/v1/pods?limit=2&continue={first['metadata']['continue']}")[1]["items"]) == 1
        at = "/apis/apps/v1/namespaces/shop/deployments/checkout"
        change = {"spec": {"template": {"spec": {"containers": [{"name": "app", "image": "checkout:2"}]}}}}
        assert ask(c, at + "?dryRun=All", "PATCH", change, "application/strategic-merge-patch+json")[0] == 200
        assert ask(c, at)[1]["spec"]["template"]["spec"]["containers"][0]["image"] == "checkout:1"  # a trial run changes nothing
        ask(c, at, "PATCH", change, "application/strategic-merge-patch+json")
        now = ask(c, at)[1]
        assert now["spec"]["template"]["spec"]["containers"][0]["image"] == "checkout:2" and now["metadata"]["generation"] == 2
        assert now["spec"]["template"]["spec"]["containers"][0]["resources"]  # merged by the container's name
        assert ask(c, at, "DELETE")[0] == 200 and ask(c, at)[0] == 404


def test_it_refuses_what_an_account_may_not_do():
    with Pretend() as c:
        c.workload("shop", "checkout")
        c.may = lambda verb, group, resource, namespace: namespace == "shop" and verb in ("get", "list")
        assert ask(c, "/api/v1/namespaces/shop/pods")[0] == 200
        code, said = ask(c, "/api/v1/pods")
        assert code == 403 and "at the cluster scope" in said["message"]
        assert ask(c, "/apis/apps/v1/namespaces/shop/deployments", "POST", {"metadata": {"name": "x"}})[0] == 403

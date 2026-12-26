"""The way into the cluster: your kubeconfig, or the pod's own account inside a cluster. This file sends GET requests only.

``get`` is the one place a request to the API server leaves this program. It has no parameter for another method."""

from __future__ import annotations

import json
import os
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode

TIMEOUT = float(os.getenv("SNIFFDOG_CHECK_TIMEOUT", "15"))
CONNECT = 5.0


class ApiError(Exception):
    """The API server answered, with an error status."""

    def __init__(self, status: int, reason: str = "") -> None:
        super().__init__(f"({status}) {reason}".strip())
        self.status, self.reason = status, reason


def connect(context: str | None = None):
    """A client for the kubeconfig's current context, or for the one that is named."""
    from kubernetes import client, config

    settings = client.Configuration()
    try:
        config.load_kube_config(config_file=os.getenv("KUBECONFIG") or None, context=context, client_configuration=settings)
    except config.ConfigException:
        if context or not os.getenv("KUBERNETES_SERVICE_HOST"):
            raise
        config.load_incluster_config(client_configuration=settings)
    settings.retries = 0  # a cluster that is gone should cost seconds
    return client.ApiClient(settings)


def current_context(context: str | None = None) -> str:
    """The name of the cluster that is looked at, for the headline."""
    from kubernetes import config

    if context:
        return context
    try:
        return config.list_kube_config_contexts(os.getenv("KUBECONFIG") or None)[1]["name"]
    except Exception:  # noqa: BLE001 - only a name
        return "this cluster"


def current_namespace(context: str | None = None) -> str:
    """The namespace the context names: what is read when the account may not read all of them."""
    from kubernetes import config

    try:
        contexts, active = config.list_kube_config_contexts(os.getenv("KUBECONFIG") or None)
        mine = next((c for c in contexts if c["name"] == context), None) if context else active
        return mine["context"].get("namespace") or "default"
    except Exception:  # noqa: BLE001
        return "default"


def get(api, path: str, params: list | None = None, timeout: float = TIMEOUT, headers: dict | None = None) -> tuple[int, bytes, dict]:
    """One GET: (status, body, headers of the answer). Network failures raise as they are."""
    import urllib3

    settings = api.configuration
    send = {"Accept": "application/json", "Accept-Encoding": "gzip", **(headers or {})}
    for login in (settings.auth_settings() or {}).values():
        if login.get("in") == "header" and login.get("value"):
            send[login["key"]] = login["value"]
    url = settings.host.rstrip("/") + path + (("?" + urlencode(params)) if params else "")
    r = api.rest_client.pool_manager.request("GET", url, headers=send, retries=False,
                                             timeout=urllib3.Timeout(connect=min(timeout, CONNECT), read=timeout))
    return r.status, r.data, {k.lower(): v for k, v in r.headers.items()}


def get_json(api, path: str, params: list | None = None, timeout: float = TIMEOUT) -> dict:
    status, body, _ = get(api, path, params, timeout)
    if not 200 <= status <= 299:
        try:
            reason = str(json.loads(body).get("message") or "")[:200]
        except (ValueError, AttributeError):
            reason = ""
        raise ApiError(status, reason)
    return json.loads(body)


def server_time(api, timeout: float = 10) -> float | None:
    """The API server's clock. None when it can't be had."""
    try:
        return parsedate_to_datetime(get(api, "/version", timeout=timeout)[2]["date"]).timestamp()
    except Exception:  # noqa: BLE001 - only a better clock
        return None


def explain(exc: BaseException) -> tuple[str, str]:
    """(what is wrong, what to do) when the cluster can't be looked at."""
    kind, text, status = type(exc).__name__, str(exc), getattr(exc, "status", None)
    if kind == "ConfigException":
        return f"There is no cluster to look at: {text.splitlines()[0][:160]}", "Check `kubectl config get-contexts`, or name one with --context."
    if status == 401:
        return "The cluster rejected your login.", "Log in again, then check with `kubectl get nodes`."
    if status == 403:
        return "Your account may not read this cluster.", "Ask for the built-in role `view`, or name a namespace you may read with -n."
    if status:
        return f"The cluster answered with an error: {text}", "Check with `kubectl get nodes`."
    if "certificate" in text.lower():
        return "The cluster's certificate could not be verified.", "Refresh the kubeconfig for this cluster."
    return "Can't reach the cluster.", "Check your VPN and that the cluster is running: `kubectl get nodes` should answer."

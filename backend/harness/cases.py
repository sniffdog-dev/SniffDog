"""What a finished test teaches, in fixed words: what was wrong, why, and what kind of change was tested.

A case is a few words from the lists below and a few plain numbers. It is never a sentence, because names slip into
sentences. Nothing here passes on a name, a value, an image, a command or a line of log: only which part of a workload a
change touched and, for a limit, a request or a number of copies, how many times larger it became. A word that is not on
its list becomes "other" or "unknown", whoever wrote it.
"""

from __future__ import annotations

import math

from .casualties import _cause_of
from .contract import HEALTH, Action, ActionKind, FixContract

# what was wrong, as Kubernetes or a metric shows it
CAUSES = frozenset({
    "out_of_memory", "crashing", "image_pull", "bad_config", "unschedulable", "unreachable", "not_ready", "rollout_stuck",
    "disk_full", "dns_failure", "cert_expiry", "queue_backlog", "slow", "errors", "low_throughput", "memory_high",
    "cpu_high", "cpu_throttled", "other"})

# why
REASONS = frozenset({
    "memory_limit_low", "oom_leak", "oom_load", "cpu_limit_low", "requests_too_high", "too_few_replicas", "hpa_at_max",
    "bad_release", "bad_image", "image_pull_auth", "missing_env", "bad_env_value", "env_typo_host", "bad_command", "bad_args",
    "configmap_key_missing", "bad_config_key", "probe_path", "probe_port", "probe_timeout", "liveness_early",
    "service_selector_mismatch", "service_port_mismatch", "network_policy_block", "dependency_no_endpoints",
    "dependency_timeout", "pool_db_limit", "dns_failure", "node_selector_mismatch", "untolerated_taint", "affinity_unmet",
    "node_not_ready", "eviction_disk", "disk_full", "pvc_unbound", "volume_permission", "quota_exceeded", "cert_expired",
    "rollout_settings", "stuck_until_restart", "other", "unknown"})

# the reasons a change does not show by itself: whoever proposes it is asked for one of these (any on the list is taken)
ASKED = ("memory_limit_low", "oom_leak", "oom_load", "too_few_replicas", "hpa_at_max", "requests_too_high", "bad_release",
         "missing_env", "bad_env_value", "env_typo_host", "pool_db_limit", "dependency_timeout", "dependency_no_endpoints",
         "dns_failure", "stuck_until_restart", "other")

_SIZED = ("memory_limit", "cpu_limit", "memory_request", "cpu_request", "replicas")
# what kind of change was tested; "set" where there was none before
FIXES = frozenset({f"{part}_{way}" for part in _SIZED for way in ("up", "down", "set")} | {
    "restart", "rollback", "image", "env", "command", "args", "readiness_probe", "liveness_probe", "startup_probe",
    "node_selector", "tolerations", "affinity", "rollout_strategy", "service_selector", "service_port", "configmap",
    "network_policy", "quota", "several"})

METRICS = frozenset({
    HEALTH, "error_rate", "p99_latency", "memory_usage", "memory_working_set", "restart_count", "cpu_usage",
    "cpu_throttled_pct", "readiness_failures", "requests_per_second", "available_replicas"})

MOST_PARTS = 3  # a change of more parts than this is "several"

_CAUSE = {"OOMKilled": "out_of_memory", "ImagePull": "image_pull", "ConfigError": "bad_config", "Crash": "crashing"}
_FAILURE = {"oom": "out_of_memory", "crash": "crashing", "cpu_throttling": "cpu_throttled", "disk_full": "disk_full",
            "latency_spike": "slow", "queue_backlog": "queue_backlog", "ssl_expiry": "cert_expiry",
            "dns_failure": "dns_failure"}
_METRIC = {"memory_usage": "memory_high", "memory_working_set": "memory_high", "error_rate": "errors", "p99_latency": "slow",
           "restart_count": "crashing", "cpu_usage": "cpu_high", "cpu_throttled_pct": "cpu_throttled",
           "readiness_failures": "not_ready", "available_replicas": "not_ready", "requests_per_second": "low_throughput"}


def word(said, known: frozenset[str]) -> str:
    """``said`` if it is on the list, else nothing: whoever wrote it, no other text gets through."""
    text = said.strip().lower().replace("-", "_").replace(" ", "_") if isinstance(said, str) else ""
    return text if text in known else ""


# ── what was wrong ───────────────────────────────────────────────────────────

def cause_of(health: dict | None, failure_type: str, metric: str) -> str:
    """What was wrong right before the change. What Kubernetes shows comes first, then what the incident was reported
    as, then the metric the fix was to move."""
    seen = health or {}
    broken = {_cause_of(reason) for reason in seen.get("broken") or []}
    for name in ("ImagePull", "ConfigError"):
        if name in broken:
            return _CAUSE[name]
    reported = _FAILURE.get(failure_type, "")
    crashing = "Crash" in broken or "restarts" in (seen.get("kinds") or []) or reported in ("", "crashing")
    if seen.get("oom_killed") and crashing:
        return "out_of_memory"
    if "Crash" in broken:
        return "crashing"
    if reported:
        return reported
    kinds = seen.get("kinds") or []
    if "pending" in kinds:
        return "unschedulable"
    if "restarts" in kinds:
        return "crashing"
    if "port" in kinds or seen.get("dangling"):
        return "unreachable"
    if metric in _METRIC:
        return _METRIC[metric]
    return "rollout_stuck" if "rollout" in kinds else "not_ready" if "not ready" in kinds else "other"


# ── what was changed, and what that says about why ───────────────────────────

def _times(old, new) -> float | None:
    """How many times larger ``new`` is than ``old``; None where either is missing or not a quantity."""
    from .changes import quantity

    a, b = (v if isinstance(v, (int, float)) and not isinstance(v, bool) else quantity(v) for v in (old, new))
    return b / a if a and b is not None and a > 0 else None


def _sized(part: str, old, new) -> tuple[str, float | None]:
    if old in (None, ""):
        return f"{part}_set", None
    times = _times(old, new)
    return f"{part}_{'down' if times is not None and times < 1 else 'up'}", times


_WHY_SIZED = {"memory_limit_up": "memory_limit_low", "cpu_limit_up": "cpu_limit_low", "replicas_up": "too_few_replicas",
              "memory_request_down": "requests_too_high", "cpu_request_down": "requests_too_high"}
_PROBES = {"readiness": "readinessProbe", "liveness": "livenessProbe", "startup": "startupProbe"}


def _probe_reason(kind: str, was: dict | None, now: dict | None) -> str:
    """What a changed check says was wrong with the old one."""
    if not was or not now:
        return "liveness_early" if kind == "startup" and now else "other"

    def at(probe: dict, key: str):
        return next((probe[how].get(key) for how in ("httpGet", "tcpSocket", "grpc") if probe.get(how)), None)

    if at(was, "port") != at(now, "port"):
        return "probe_port"
    if at(was, "path") != at(now, "path"):
        return "probe_path"
    if kind == "liveness" and (now.get("initialDelaySeconds") or 0) > (was.get("initialDelaySeconds") or 0):
        return "liveness_early"
    return "probe_timeout"


def _container_parts(action: Action, snap: dict, cause: str) -> list[tuple[str, float | None, str]]:
    from .container_patch import apply_container_patch

    patch = action.container_patch
    before = {"containers": (snap.get("pod_spec") or {}).get("containers") or []}
    was = next((c for c in before["containers"] if c.get("name") == patch.container), {})
    out: list[tuple[str, float | None, str]] = []
    if patch.image:
        out.append(("image", None, "bad_image" if cause == "image_pull" else "bad_release"))
    if patch.env:
        had = {e.get("name") for e in was.get("env") or []}
        out.append(("env", None, "bad_env_value" if had & set(patch.env) else "missing_env"))
    for section, short in (("limits", "limit"), ("requests", "request")):
        old = (was.get("resources") or {}).get(section) or {}
        for name, value in sorted((patch.resources.get(section) or {}).items()):
            part, times = _sized(f"{name}_{short}", old.get(name), value)
            out.append((part, times, _WHY_SIZED.get(part, "other")))
    if patch.command is not None:
        out.append(("command", None, "bad_command"))
    if patch.args is not None:
        out.append(("args", None, "bad_args"))
    if patch.probes:
        try:
            after = apply_container_patch(before, patch)
            now = next((c for c in after["containers"] if c.get("name") == patch.container), {})
        except Exception:  # noqa: BLE001 - the change itself is refused elsewhere, with its reason
            now = {}
        for kind in sorted(patch.probes):
            key = _PROBES[kind]
            out.append((f"{kind}_probe", None, _probe_reason(kind, was.get(key), now.get(key))))
    return out


def _parts(action: Action, snap: dict, cause: str) -> list[tuple[str, float | None, str]]:
    """(the word for each part changed, how many times larger it became, the reason that points to)."""
    kind = action.kind
    if action.container_patch is not None:
        return _container_parts(action, snap, cause)
    if kind is ActionKind.PATCH_MEMORY_LIMIT:
        limits = snap.get("memory_limits") or {}
        old = limits.get(action.params.get("container") or next(iter(limits), None))
        times = _times(old, snap.get("to"))
        return [("memory_limit_up", times or 1 + float(action.params["increase_pct"]) / 100, "memory_limit_low")]
    if kind is ActionKind.SCALE_DEPLOYMENT:
        old, delta = snap.get("replicas"), action.params.get("delta")
        new = snap.get("to", action.params.get("replicas", old + delta if old is not None and delta is not None else None))
        part, times = _sized("replicas", old, new)
        return [(part, times, _WHY_SIZED.get(part, "other"))]
    if kind is ActionKind.RESTART_DEPLOYMENT:
        return [("restart", None, "stuck_until_restart")]
    if kind is ActionKind.ROLLBACK_DEPLOYMENT:
        return [("rollback", None, "bad_release")]
    if action.scheduling is not None:
        s = action.scheduling
        return [(part, None, why) for part, changed, why in (
            ("node_selector", bool(s.node_selector), "node_selector_mismatch"),
            ("tolerations", s.tolerations is not None, "untolerated_taint"),
            ("affinity", s.affinity is not None, "affinity_unmet")) if changed]
    if action.strategy is not None:
        return [("rollout_strategy", None, "rollout_settings")]
    if action.service is not None:
        return [(part, None, why) for part, changed, why in (
            ("service_selector", action.service.selector is not None, "service_selector_mismatch"),
            ("service_port", bool(action.service.ports), "service_port_mismatch")) if changed]
    if action.configmap is not None:
        was = ((snap.get("was") or {}).get("data")) or {}
        had = any(was.get(key) is not None for key in action.configmap.data)
        return [("configmap", None, "bad_config_key" if had else "configmap_key_missing")]
    if action.network_policy is not None:
        return [("network_policy", None, "network_policy_block")]
    if action.quota is not None:
        return [("quota", None, "quota_exceeded")]
    return []


# ── the case ─────────────────────────────────────────────────────────────────

def describe(contract: FixContract, snapshots: dict, health: dict | None, said: str = "") -> dict:
    """The case so far, before the test: ``cause``, ``reason``, ``fix`` and, for one sized part, ``size``.

    ``said`` is the reason whoever proposed the fix gave, if it is on the list. Otherwise the reason is the one the
    change itself points to; a change of several parts points to none."""
    metric = contract.expectations[0].metric if contract.expectations else ""
    cause = cause_of(health, contract.failure_type, metric)
    parts = [p for i, a in enumerate(contract.actions) for p in _parts(a, snapshots.get(str(i)) or {}, cause)]
    if not parts:
        return {}
    names = sorted({name for name, _, _ in parts})
    reasons = {why for _, _, why in parts}
    given = word(said, REASONS - {"unknown"})
    out = {"cause": cause, "reason": given or (reasons.pop() if len(reasons) == 1 else "unknown"),
           "reason_by": "agent" if given else "change",
           "fix": "+".join(names) if len(names) <= MOST_PARTS else "several"}
    sizes = {round(times, 2) for _, times, _ in parts if times}
    if len(sizes) == 1:
        out["size"] = sizes.pop()
    return out


def finished(case: dict | None, metric: str = "", benefit: float | None = None) -> dict:
    """The case once the test is over: with the metric that was watched and by how many percent it got better (below zero:
    worse) than on the unchanged copy, whichever way that metric has to move."""
    return checked({**case, "metric": metric, "better_pct": benefit * 100 if _plain(benefit) else None}) if case else {}


def checked(case: dict | None) -> dict:
    """The only form in which a case leaves the machine: every word looked up in its list, every number plain."""
    case = case if isinstance(case, dict) else {}
    fix = case.get("fix") if isinstance(case.get("fix"), str) else ""
    if not fix or any(part not in FIXES for part in fix.split("+")):
        return {}
    out = {"cause": word(case.get("cause"), CAUSES) or "other", "reason": word(case.get("reason"), REASONS) or "unknown",
           "reason_by": "agent" if case.get("reason_by") == "agent" else "change", "fix": fix}
    if _plain(case.get("size")) and case["size"] > 0:
        out["size"] = round(float(case["size"]), 2)
    if case.get("metric") in METRICS:
        out["metric"] = case["metric"]
        if _plain(case.get("better_pct")):
            out["better_pct"] = round(case["better_pct"])
    return out


def _plain(number) -> bool:
    return isinstance(number, (int, float)) and not isinstance(number, bool) and math.isfinite(number) and abs(number) < 1e5

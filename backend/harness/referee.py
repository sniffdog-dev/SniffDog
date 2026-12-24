"""The fix referee: any agent's fix, proven or refuted by a controlled canary, and graded per agent.

An agent (Datadog Bits, Sentry Seer, a Claude session, a person) submits the change it wants. The
referee turns it into a pre-registered ``FixContract`` (``source="agent"``) with "do no harm"
guardrails, and the normal harness runs it: a human approves the canary, the treatment clone is
compared with an unchanged control clone on the same live traffic, and the deployment itself is not changed.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import socket
import statistics
import time
import uuid
from typing import Literal

from urllib.parse import urlparse

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from . import cases, kinds, kube
from .container_patch import PatchError, apply_container_patch
from .copies import NEVER, NOT_NOW
from .gitops import unwritable
from .health import copy_cannot_show, dies_too_seldom
from .masking import error_words
from .memory import ASKED
from .wording import moved_by_itself, part_line, some_pods
from .contract import (
    AUTOMATABLE_KINDS,
    HEALTH,
    AbortCondition,
    Action,
    ActionKind,
    Comparator,
    ContainerPatch,
    Expectation,
    FixContract,
    ConfigMapPatch,
    NetworkPolicyPatch,
    QuotaPatch,
    SchedulingPatch,
    ServicePatch,
    StrategyPatch,
)
from .prometheus import DEFAULT_QUERIES as TEMPLATES, k8s_entity_id, why_none

# treatment vs control: abort if the fixed copy is this much worse (RISE_PCT), whatever the agent claimed
GUARDRAILS: dict[str, float] = {"error_rate": 20.0, "p99_latency": 25.0, "restart_count": 50.0}
DEFAULT_CLAIM_METRICS = ("error_rate", "p99_latency")
CALLBACK_BACKOFF = (2, 8, 30)  # seconds before the 2nd, 3rd (and a 4th that never comes) attempt
logger = logging.getLogger(__name__)
ACTIVE = ("queued", "awaiting_approval", "running")


def known_metrics() -> list[str]:
    return sorted([*TEMPLATES, HEALTH])


class Claim(BaseModel):
    """What the agent predicts its fix does. Pre-registered: it cannot change after submission."""

    metric: str
    direction: Literal["down", "up"]
    min_effect_pct: float = Field(default=15.0, gt=0, le=100)
    within_seconds: int = Field(default=300, ge=60, le=3600)

    @field_validator("metric")
    @classmethod
    def _known(cls, v: str) -> str:
        if v not in TEMPLATES and v != HEALTH:
            raise ValueError(f"unknown metric '{v}'; use one of: {', '.join(known_metrics())}")
        return v


class Workload(BaseModel):
    """The workload a fix is for: ``{"namespace", "kind", "name"}``, or ``{"namespace", "deployment"}`` as it has always
    been written. It is kept in one text, "checkout" or "statefulset/db" (see ``kinds``)."""

    namespace: str = Field(min_length=1, max_length=63)
    deployment: str = Field(min_length=1, max_length=253)

    @model_validator(mode="before")
    @classmethod
    def _kind_and_name(cls, data):
        if not isinstance(data, dict):
            return data
        data = dict(data)
        kind, name = data.pop("kind", None), data.pop("name", None)
        for word in (kinds.STATEFULSET, kinds.DAEMONSET):  # {"statefulset": "db"}, as an alert writes it
            if word in data:
                kind, name = word, data.pop(word)
        if name is None and kind is None:
            return data
        if name is not None and data.get("deployment") not in (None, name):
            raise ValueError("give the workload's kind and name, or deployment, not two names")
        name = data.get("deployment") if name is None else name
        known = kinds.kind_of(kind) if kind is not None else kinds.DEPLOYMENT
        if known is None:
            raise ValueError(_not_testable(str(kind), name))
        if not isinstance(name, str) or not name:
            raise ValueError("the workload needs a name")
        return {**data, "deployment": name if "/" in name else kinds.target(known, name)}

    @field_validator("deployment")
    @classmethod
    def _a_workload(cls, v: str) -> str:
        if "/" in v and not kinds.is_target(v):
            raise ValueError(f"'{v}' is not a workload: write a Deployment's name, statefulset/<name> or daemonset/<name>")
        return v


def _not_testable(kind: str, name) -> str:
    """Why a fix for this kind of object is not taken, and what a person can do instead."""
    word = kind.strip().lower().split(".", 1)[0]
    if word in ("cronjob", "cronjobs", "cj"):
        return ("Sniffdog does not test a change to a CronJob: between two runs there is nothing to compare. Change it, start one "
                f"run by hand (kubectl create job --from=cronjob/{name or '<name>'} {name or '<name>'}-test) and look at how that "
                "run goes")
    if word in ("job", "jobs"):
        return ("Sniffdog does not test a change to a Job: its pods can't be changed once it exists. Create it again with the "
                "change, under another name, and look at how that run goes")
    if word in ("pod", "pods", "po", "replicaset", "replicasets", "rs"):
        return f"a {kind} is made by something else: name the Deployment, StatefulSet or DaemonSet it belongs to"
    return f"Sniffdog tests changes to a Deployment, a StatefulSet or a DaemonSet, not to a {kind}"


class IncidentRef(BaseModel):
    id: str | None = None
    summary: str = Field(default="", max_length=500)
    reason: str = ""  # why it broke, one word of cases.REASONS; any other text is dropped, never refused

    @field_validator("reason", mode="before")
    @classmethod
    def _known(cls, v):
        return cases.word(v, cases.REASONS)


class RollbackRequest(BaseModel):
    revision: int | None = Field(default=None, ge=1, description="Left out: the revision before the current one")


class Submission(BaseModel):
    workload: Workload
    change: list[ContainerPatch] = Field(default_factory=list, max_length=3)
    rollback: RollbackRequest | None = None
    scheduling: SchedulingPatch | None = None
    strategy: StrategyPatch | None = None
    service: ServicePatch | None = None
    configmap: ConfigMapPatch | None = None
    network_policy: NetworkPolicyPatch | None = None
    quota: QuotaPatch | None = None
    claim: Claim | None = None
    incident: IncidentRef | None = None
    callback_url: str | None = None

    @field_validator("rollback", mode="before")
    @classmethod
    def _yes_or_no(cls, v):
        return {} if v is True else None if v is False else v

    @model_validator(mode="after")
    def _something(self) -> "Submission":
        if not (self.change or self.rollback is not None or self.scheduling or self.strategy or self.service
                or self.configmap or self.network_policy or self.quota):
            raise ValueError("nothing to change: give a container change, a rollback, scheduling, strategy, service, "
                             "configmap, network_policy or quota")
        return self

    def actions(self, agent: str) -> list[Action]:
        ns, dep = self.workload.namespace, self.workload.deployment
        out = [Action(kind=ActionKind.PATCH_CONTAINER, target=dep, namespace=ns, container_patch=p,
                      description=f"{agent}: change container {p.container}") for p in self.change]
        if self.rollback is not None:
            params = {"revision": self.rollback.revision} if self.rollback.revision else {}
            out.append(Action(kind=ActionKind.ROLLBACK_DEPLOYMENT, target=dep, namespace=ns, params=params))
        if self.scheduling is not None:
            out.append(Action(kind=ActionKind.PATCH_SCHEDULING, target=dep, namespace=ns, scheduling=self.scheduling))
        if self.strategy is not None:
            out.append(Action(kind=ActionKind.PATCH_STRATEGY, target=dep, namespace=ns, strategy=self.strategy))
        for kind, name in ((ActionKind.PATCH_SERVICE, "service"), (ActionKind.PATCH_CONFIGMAP, "configmap"),
                           (ActionKind.PATCH_NETWORKPOLICY, "network_policy"), (ActionKind.PATCH_QUOTA, "quota")):
            if getattr(self, name) is not None:
                out.append(Action(kind=kind, target=dep, namespace=ns, **{name: getattr(self, name)}))
        return out


class Locked(Exception):
    def __init__(self, active_id: str) -> None:
        super().__init__(f"another fix is already being tested on this workload (submission {active_id})")
        self.active_id = active_id


class Refused(ValueError):
    """The submission cannot be tested as given; the message says what to change."""


class NotPromotable(ValueError):
    """Only a fix the canary proved can go to production."""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS referee_submissions (
    id TEXT PRIMARY KEY,
    agent TEXT NOT NULL,
    contract_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    deployment TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    verification TEXT NOT NULL,
    promotion TEXT,
    promotion_contract_id TEXT,
    guardrails_unchecked TEXT NOT NULL DEFAULT '[]',
    callback_url TEXT,
    callback_status TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_referee_workload ON referee_submissions(namespace, deployment, status);
"""


class RefereeStore:
    """Submissions, in the same database (and connection) as the attempts they point to."""

    def __init__(self, memory) -> None:
        self._db, self._lock = memory._db, memory._lock
        with self._lock:
            self._db.executescript(_SCHEMA)

    def insert(self, row: dict) -> None:
        cols = ",".join(row)
        with self._lock:
            self._db.execute(f"INSERT INTO referee_submissions({cols}) VALUES ({','.join('?' * len(row))})",
                             tuple(row.values()))

    def update(self, sid: str, **values) -> None:
        sets = ",".join(f"{k}=?" for k in values)
        with self._lock:
            self._db.execute(f"UPDATE referee_submissions SET {sets} WHERE id=?", (*values.values(), sid))

    def get(self, sid: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM referee_submissions WHERE id=?", (sid,)).fetchone()
        return dict(row) if row else None

    def active_for(self, namespace: str, deployment: str) -> str | None:
        with self._lock:
            row = self._db.execute(
                f"SELECT id FROM referee_submissions WHERE namespace=? AND deployment=? AND status IN "
                f"({','.join('?' * len(ACTIVE))}) ORDER BY created_at LIMIT 1", (namespace, deployment, *ACTIVE),
            ).fetchone()
        return row["id"] if row else None

    def unsettled(self) -> list[dict]:
        """Submissions whose test or promotion is marked as running."""
        with self._lock:
            rows = self._db.execute("SELECT * FROM referee_submissions WHERE status='running' OR "
                                    "promotion='running'").fetchall()
        return [dict(r) for r in rows]

    def all(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM referee_submissions ORDER BY created_at DESC").fetchall()
        return [dict(r) for r in rows]


def validate_callback_url(url: str) -> None:
    """Callbacks go to the public internet over HTTPS: never to an address inside the cluster's network."""
    if os.getenv("SNIFFDOG_REFEREE_ALLOW_PRIVATE_CALLBACKS", "").strip().lower() in ("1", "true", "yes"):
        return
    parts = urlparse(url)
    if parts.scheme != "https" or not parts.hostname:
        raise Refused(f"callback_url must be an https:// URL (got {url!r})")
    try:
        addrs = {info[4][0] for info in socket.getaddrinfo(parts.hostname, parts.port or 443)}
    except OSError:
        raise Refused(f"callback_url host {parts.hostname!r} does not resolve") from None
    private = [a for a in addrs if not ipaddress.ip_address(a.split("%")[0]).is_global]
    if private:
        raise Refused(f"callback_url {parts.hostname!r} points at a private address ({', '.join(sorted(private))}); "
                      "set SNIFFDOG_REFEREE_ALLOW_PRIVATE_CALLBACKS=true to allow it")


METRIC_WORDS = {"health": "health", "error_rate": "error rate", "p99_latency": "p99 latency", "memory_usage": "memory use",
                "restart_count": "restarts", "cpu_usage": "CPU use", "cpu_throttled_pct": "CPU throttling",
                "readiness_failures": "readiness failures", "requests_per_second": "throughput",
                "memory_working_set": "memory", "available_replicas": "available replicas"}
WORDS = {"confirmed": "proven", "refuted": "not proven", "aborted": "made things worse",
         "inconclusive": "couldn't tell", "blocked": "blocked", "rejected": "rejected",
         "failed_to_apply": "couldn't tell", "awaiting_approval": "waiting for approval", "running": "testing"}
PROMOTED = {"confirmed": "applied", "refuted": "rolled_back", "aborted": "rolled_back"}  # a promotion's outcome
SHIPPED = {"applied": "is in production already", "running": "is being put into production right now", "pr_opened": "has its pull request already",
           "rolled_back": "was put into production already, and taken back because it did not help there", "rejected": "was turned down by a person"}
TERMINAL = ("confirmed", "refuted", "aborted", "inconclusive", "blocked", "rejected", "failed_to_apply")


def _clock(at: float) -> str:
    return time.strftime("%H:%M", time.localtime(at))


WITHDRAWN = "withdrawn by the agent"  # sniffdog/guard_context.py has it too: the quick checks don't load the harness


def _turned_down(reason: str | None) -> str:
    """A person's no, or what an agent took back itself."""
    _, withdrawn, why = str(reason or "").partition(f": {WITHDRAWN}")
    return f"Withdrawn{why}" if withdrawn else f"Rejected: {reason}"


def _blocked(attempt, reason: str) -> str:
    if put_off := _put_off(attempt):
        return f"Blocked for now: {put_off}. Nothing was changed; submit it again to try once more."
    return f"Blocked: {reason}."


def _part_view(row: dict, attempt, promoted=None) -> dict:
    """The verdict of a test on some of the workload's own pods."""
    status, promotion, detail = row["status"], row.get("promotion"), attempt.detail or {}
    contract, plan, info = attempt.contract, detail.get("part_plan") or {}, detail.get("part") or {}
    plan = {"namespace": row["namespace"], "kind": kinds.split(row["deployment"])[0], "name": kinds.plain(row["deployment"]),
            "of": 0, "size": 1, "beside": 0, **plan}
    metric = contract.expectations[0].metric
    j = (detail.get("causal") or {}).get(metric) or {}
    what, n, size = METRIC_WORDS.get(metric, metric.replace("_", " ")), plan["of"], plan["size"]
    direction = contract.expectations[0].comparator.value
    moved = "fell" if direction in ("drop_pct", "lt", "le") else "rose"
    effect = round(j["effect"] * 100, 1) if j.get("effect") is not None else None
    ci = [round(j["lower"] * 100, 1), round(j["upper"] * 100, 1)] if j.get("lower") is not None else None
    if ci and moved == "fell":
        ci[1] = min(ci[1], 100.0)  # with few pods the interval is wide, but nothing falls by more than all of it
    where = kinds.where(row["namespace"], row["deployment"])
    names = info.get("changed") if plan["kind"] == kinds.STATEFULSET else None
    them, one = some_pods(plan, names), size == 1
    are, they = ("is", "it") if one else ("are", "they")
    held, until = info.get("state") == "held" and not promotion, info.get("until") or 0.0
    waiting = held and time.time() < until
    reason = _short(row.get("reason") or detail.get("detail"))
    reason = reason.split(" pods: ", 1)[-1] if reason.startswith(("on ", "proven on ", "improved on ")) else reason
    pods = f"{size} of {n} pods"
    beside = f"{plan['beside']} unchanged pod{'' if plan['beside'] == 1 else 's'}"
    first = them if names else them[0].upper() + them[1:]  # a pod's name is written as it is
    was = "was" if one else "were"
    due = f"{first} {was} due to go back by {'itself' if one else 'themselves'} at {_clock(until)}."
    back = {"back": f"{first} {are} back as {they} {was}.", "held": due, "due": due,
            "gone": "Nothing of the test is left in the cluster.",
            "again": f"{where} was made again since, and nothing of the test is on it.",
            "kept": f"Somebody else's version of {where} has the change in it by now, for all of its pods.",
            "over": f"Somebody else has changed {where} since, and nothing of the test is left on it."}.get(
                info.get("state"), "Nothing was changed." if status in TERMINAL else "")
    proven = attempt.evidence is not None and attempt.evidence.value == "causal"
    weak = proven and status == "confirmed" and metric in moved_by_itself(contract.model_dump(mode="json"))
    touched = bool(info) or promotion in ("applied", "rolled_back")
    if status == "confirmed":
        size_of = f" {abs(effect):g}%" if effect is not None else ""
        band = f" (95% interval {ci[0]:g}% to {ci[1]:g}%)" if ci else ""
        seen = f"{what}{(' ' + moved) if size_of else ' improved'}{size_of} against {beside}"
        said = (f"Weak proof on {pods}: {seen}{band}, but this change moves that number by itself, so watch whether the trouble "
                "returns." if weak else f"Proven on {pods}: {seen}{band}." if proven else
                f"Improved on {pods}: {seen}. With so few pods that can be chance, so this is not proof.")
        follow = "all of them run it" if promotion == "applied" else ""
        said += " " + {
            "applied": f"Shipped: {follow}.", "rolled_back": f"Shipped, then put back on all {n} pods.",
            "failed": "Shipped, and it could not be put back.",
            "pr_opened": f"{back} Pull request opened; production changes when it is merged.",
            "rejected": f"Not shipped. {back}"}.get(promotion or "", (
                f"The change stays on {them} until {_clock(until)}: ship it and the other "
                f"{'one follows' if n - size == 1 else f'{n - size} follow'}, or {they} go{'es' if one else ''} back by "
                f"{'itself' if one else 'themselves'}." if waiting else
                back if info.get("state") == "kept" else f"{back} Shipping it changes all {n}."))
        words = "weak proof" if weak else "proven" if proven else "improved"
    elif status == "refuted":
        said, words = f"Not proven: {what} did not move enough on {pods} against {beside}. {back}", "not proven"
    elif status == "aborted":
        said, words = f"Made things worse: {reason or what + ' got worse on the changed pods'}. {back}", WORDS["aborted"]
    elif status in ("inconclusive", "failed_to_apply"):
        said, words = f"Couldn't tell: {reason or 'not enough data'}. {back}", WORDS[status]
    elif status == "blocked":
        said, words = _blocked(attempt, reason), "blocked"
    elif status == "rejected":
        said, words = f"{_turned_down(reason)}. Nothing was changed.", "rejected"
    elif status == "running":
        said, words = f"Testing on {pods} of {where} now, next to {beside}.", "testing"
    else:
        said, words = f"Waiting for a person to approve it. Nothing has been changed. {part_line(plan)}", WORDS.get(status, status)
    resolved = (((promoted.detail or {}).get("resolved") or {}) if promoted and promotion in ("applied", "rolled_back") else {})
    if status == "confirmed" and resolved:
        if resolved.get("resolved"):
            words, said = "resolved", f"{said} Resolved: {resolved['detail']}."
        else:
            said = f"{said} {'Not resolved' if resolved.get('resolved') is False else 'Not shown to be resolved'}: {resolved['detail']}."
    undone = promoted if promotion in ("applied", "rolled_back", "failed") else attempt
    if failed := ((undone.detail or {}).get("undo_failed") if undone else None) or (
            info.get("note") if info.get("state") == "stuck" else None):
        words, touched = "not undone", True
        said = (f"{WORDS.get(status, status).capitalize()}, and the change could not be undone: {_short(failed)}. "
                "Check the cluster by hand.")
    evidence = detail.get("copy_evidence")
    return {"submission_id": row["id"], "agent": row["agent"], "sentence": said, "outcome": status, "words": words,
            "tested_on_copy": False, "compared": proven, "on_part": True, "on_copy": False, "resolved": resolved.get("resolved"),
            "noun": kinds.noun(row["deployment"]),
            **({"copy_evidence": evidence} if evidence else {}),
            "evidence": attempt.evidence.value if attempt.evidence and status in ("confirmed", "refuted", "aborted") else None,
            "metric": metric, **_read_from(detail, metric), "effect_pct": effect, "ci_pct": ci, "pods": j.get("pods"), "copies": None,
            "part": {**{k: plan[k] for k in ("kind", "name", "namespace", "of", "size", "beside", "changed", "unchanged", "back_alone",
                                             "missing", "stays") if k in plan},
                     "state": "due" if held and not waiting else info.get("state"), "until": until if waiting else None},
            "direction": "down" if moved == "fell" else "up",
            "guardrails": {"unchecked": json.loads(row.get("guardrails_unchecked") or "[]"),
                           "checked": [a.metric for a in contract.abort_if]},
            "production_touched": touched, "promotion": promotion, "contract_id": row["contract_id"],
            **({"since_shipped": since} if (since := _since_shipped(attempt, promotion)) else {}),
            **({"objections": known} if (known := _objections(attempt)) else {}),
            "put_back": bool(info) and not waiting and promotion not in ("applied", "failed") and not failed}


def _read_from(detail: dict, metric: str) -> dict:
    """The app's own name for what was measured, where it has one, and where the numbers came from: {"read_from": "istio_requests_total",
    "metrics_at": "monitoring/prometheus"}."""
    name, at = ((detail.get("read_from") or {}).get(metric) or {}).get("from"), detail.get("metrics_at")
    return {**({"read_from": name} if name else {}), **({"metrics_at": at} if at else {})}


def _reading(metric: str, value: float) -> str:
    unit = {"p99_latency": " ms", "error_rate": "%", "memory_usage": "% of its limit", "memory_working_set": " MiB",
            "cpu_usage": "% of its limit", "cpu_throttled_pct": "%"}.get(metric, "")
    return f"{value:.0f}{unit}" if abs(value) >= 10 else f"{value:.2g}{unit}"


def _whole_words(whole: dict, what: str, lower: bool) -> str:
    """What a check before and after saw, as a person says it: "memory is 48% lower than right before (78 MiB, 150 MiB before)"."""
    before, after, then = (whole.get(k) for k in ("before", "after", "then"))
    if after is None or before is None:
        return ""
    metric, way = whole["metric"], "lower" if lower else "higher"
    if whole.get("restart_only"):
        return (f"{what} is {way} than right before, but not {way} than at the same age after the last restart "
                f"({_reading(metric, after)}, then {_reading(metric, then)}). It was the restart, not the change")
    # of two measures, the one the change does less well by
    than_then = then is not None and (then < before if lower else then > before)
    was, when = (then, "at the same age after its last restart") if than_then else (before, "right before")
    if not was or (after >= was if lower else after <= was):
        return f"{what} is not {way} than {when} ({_reading(metric, after)}, {_reading(metric, was)} then)"
    return f"{what} is {abs(was - after) / abs(was):.0%} {way} than {when} ({_reading(metric, after)}, {_reading(metric, was)} then)"


def verdict_view(row: dict, attempt, promoted=None) -> dict:
    """The verdict as a person reads it (one sentence first) and as software reads it (the fields)."""
    if row.get("verification") == "part" and attempt is not None:
        return _part_view(row, attempt, promoted)
    status = row["status"]
    noun = kinds.noun(row.get("deployment") or "")
    contract = attempt.contract if attempt else None
    metric = contract.expectations[0].metric if contract else ""
    j = ((attempt.detail or {}).get("causal") or {}).get(metric) if attempt else None
    effect = round(j["effect"] * 100, 1) if j and j.get("effect") is not None else None
    ci = [round(j["lower"] * 100, 1), round(j["upper"] * 100, 1)] if j and j.get("lower") is not None else None
    if ci and contract.expectations[0].comparator.value in ("drop_pct", "lt", "le"):
        ci[1] = min(ci[1], 100.0)  # nothing falls by more than all of it
    promotion = row.get("promotion")
    touched = promotion in ("applied", "rolled_back", "applied_as_test")
    what = METRIC_WORDS.get(metric, metric.replace("_", " "))
    direction = (contract.expectations[0].comparator.value if contract else "")
    moved = "fell" if direction in ("drop_pct", "lt", "le") else "rose"
    detail = (attempt.detail or {}).get("detail", "") if attempt else ""
    whole = ((attempt.detail or {}).get("whole") or {}) if attempt else {}
    # why it was tried as a whole is no reason for how that ended
    reason = detail if detail and (row.get("reason") or "").startswith(AS_A_WHOLE) else row.get("reason") or detail
    # A controlled test runs on copies that take live traffic next to the original pods; the deployment itself
    # is not changed. A before/after test (the fallback) changes the deployment and rolls back on failure.
    direct = row.get("verification") == "canary" or promotion == "applied_as_test"
    testable = contract.copy_testable if contract else True
    proves = testable and not direct  # only a copy next to an unchanged one can prove anything
    counted = (j or {}).get("pods")
    restarted = bool(contract) and all(a.kind is ActionKind.RESTART_DEPLOYMENT for a in contract.actions)
    versus = ("before and after the change" if direct else "against the pods that were not restarted" if restarted and counted
              else f"against {counted[1]} unchanged copies" if counted and counted[1] > 1 else "against an unchanged copy")
    unchanged = (f"The change was applied to the {noun} for the test and rolled back." if direct
                 else f"Your {noun} was not changed.")
    weak = bool(contract and proves and status == "confirmed" and metric in moved_by_itself(contract.model_dump(mode="json")))
    # a side that could only be read as a whole says nothing about how much its pods differ by themselves
    as_a_whole = bool(proves and status == "confirmed" and metric != HEALTH and j and "pods" in j and not counted)
    if status == "failed_to_apply" and "nothing was written" in detail:  # refused before it reached the cluster
        unchanged, touched = "Nothing was changed.", False
    if status == "confirmed" and metric == HEALTH and (direct or not testable):
        why = "" if testable else " This kind of change can't be tested on a copy, so this is not proof."
        sentence = f"Improved: the workload is healthy in Kubernetes after the change. Production was changed.{why}"
    elif status == "confirmed" and not proves:  # measured before and after only: an improvement, never a proof
        seen = _whole_words(whole, what, moved == "fell") or f"{what} got better {versus}"
        sentence = (f"Improved: {seen}. It was applied to your {noun} and not tested on a copy, so this is not proof.")
    elif status == "confirmed" and metric == HEALTH:
        tail = {"applied": "Promoted to production.", "rolled_back": "Promoted, then rolled back in production.",
                "pr_opened": "Pull request opened; production changes when it is merged.",
                "rejected": "Promotion declined; your deployment was not changed."}.get(
                    promotion, "Your deployment is not changed yet.")
        sentence = f"Proven: the copy with the change stayed healthy while the unchanged copy did not. {tail}"
    elif status == "refuted" and metric == HEALTH:
        sentence = f"Not proven: {_short(detail) or 'the copy with the change was not healthy'}. {unchanged}"
    elif status == "refuted" and _short(detail).startswith(NEVER):
        sentence = f"Not proven: {_short(detail)}. {unchanged}"
    elif status == "refuted" and not proves:
        seen = _whole_words(whole, what, moved == "fell")
        sentence = f"Not improved: {seen or f'{what} did not move enough {versus}'}. {unchanged}"
    elif status == "confirmed":
        size = f" {abs(effect):g}%" if effect is not None else ""
        band = f" (95% interval {ci[0]:g}% to {ci[1]:g}%)" if ci else ""
        tail = {"applied": "Promoted to production.", "rolled_back": "Promoted, then rolled back in production.",
                "pr_opened": "Pull request opened; production changes when it is merged.",
                "rejected": "Promotion declined; your deployment was not changed."}.get(
                    promotion, "Your deployment is not changed yet.")
        result = f"{what}{(' ' + moved) if size else ' improved'}{size} {versus}{band}"
        # e.g. memory as a share of its limit falls whenever the limit is raised, whether or not anything is fixed
        sentence = (f"Weak proof: {result}, but this change moves that number by itself, so watch whether the trouble "
                    f"returns. {tail}" if weak else
                    f"Weak proof: {result}, but it could only be read for each side as a whole, so the interval allows for how much "
                    f"the pods of a typical service differ, not these. {tail}" if as_a_whole else f"Proven: {result}. {tail}")
    elif status == "refuted":
        sentence = f"Not proven: {what} did not move enough {versus}. {unchanged}"
    elif status == "aborted":
        ended = json.dumps((attempt.detail or {}).get("copy_evidence") or {}, default=str) if attempt else ""
        sentence = (f"Made things worse: {_short(reason) or what + ' got worse on the fixed copy'}. "
                    + ("The copies with the change ran out of memory. " if "OOMKilled" in ended and not direct else "")
                    + ("Rolled back." if direct else f"Test stopped and the copies removed. {unchanged}"))
    elif status in ("inconclusive", "failed_to_apply"):
        sentence = f"Couldn't tell: {_short(reason) or 'not enough data'}. {unchanged}"
    elif status == "blocked":
        sentence = _blocked(attempt, _short(reason))
    elif status == "rejected":
        sentence = f"{_turned_down(_short(row.get('reason')))}. Nothing was changed."
    elif status == "running":
        many = int((((attempt.detail or {}) if attempt else {}).get("copies") or {}).get("copies") or 1)
        sentence = (f"Testing directly on the {noun} now (before and after)." if direct else
                    "Testing on a copy now; the copy takes live traffic. Your deployment is not changed." if many == 1 else
                    f"Testing on {many} copies now; they take live traffic. Your deployment is not changed.")
    elif direct:
        why = "this workload can't be copied" if testable else "this kind of change can't be tested on a copy"
        if testable and row.get("reason"):
            why = row["reason"] if row["reason"].startswith(AS_A_WHOLE) else "Kubernetes health can't show this fix on a copy"
        sentence = ("Waiting for a person to approve it. Nothing has been changed. Approving applies it to your "
                    f"{noun}, because {why}; it is undone if it does not help.")
    else:
        sentence = "Waiting for a person to approve the test. Nothing has been changed."
    words = "weak proof" if weak or as_a_whole else WORDS.get(status, status)
    if not proves:
        words = {"confirmed": "improved", "refuted": "not improved", "running": "applying"}.get(status, words)
    # "resolved" speaks of production only: the attempt that changed it, never a test on copies
    applied = promoted if promotion in ("applied", "rolled_back") else attempt if direct else None
    resolved = ((applied.detail or {}).get("resolved") or {}) if applied else {}
    if status == "confirmed" and resolved:
        if resolved.get("resolved"):
            words, sentence = "resolved", f"{sentence} Resolved: {resolved['detail']}."
        else:
            sentence = f"{sentence} {'Not resolved' if resolved.get('resolved') is False else 'Not shown to be resolved'}: {resolved['detail']}."
    if attempt and (attempt.detail or {}).get("kept"):
        sentence, touched = f"Couldn't tell: {_short(detail)}. The change is still applied.", True
    undone = promoted if promotion in ("applied", "rolled_back", "failed") else attempt
    if failed := ((undone.detail or {}).get("undo_failed") if undone else None):
        words = "not undone"
        sentence = (f"{WORDS.get(status, status).capitalize()}, and the change could not be undone: {_short(failed)}. "
                    "Check the cluster by hand.")
        touched = True
    known = _objections(attempt)
    if known and status == "confirmed" and promotion is None:  # a test of minutes doesn't outweigh what the last days say
        sentence = f"{sentence} Known before the test: {' '.join(known)}"
    put_back = bool(promotion == "applied_as_test" and touched and not failed and status != "confirmed"
                    and not (attempt and (attempt.detail or {}).get("kept")))
    return {"submission_id": row["id"], "agent": row["agent"], "sentence": sentence, "outcome": status,
            "words": words, "tested_on_copy": proves, "compared": proves, "resolved": resolved.get("resolved"),
            "noun": noun,
            **({"copy_evidence": failed} if (failed := (attempt.detail or {}).get("copy_evidence")
                                             if attempt else None) else {}),
            "evidence": (getattr(getattr(attempt, "evidence", None), "value", None)
                         if status in ("confirmed", "refuted", "aborted") else None),
            "metric": metric, **_read_from((attempt.detail or {}) if attempt else {}, metric), "effect_pct": effect, "ci_pct": ci,
            "pods": counted,
            "copies": (attempt.detail or {}).get("copies") if attempt and not direct else None,
            "direction": ("down" if moved == "fell" else "up") if contract else None,  # which way the claim said it moves
            "guardrails": {"unchecked": json.loads(row.get("guardrails_unchecked") or "[]"),
                           "checked": [a.metric for a in contract.abort_if] if contract else []},
            "production_touched": touched, "promotion": promotion, "contract_id": row["contract_id"],
            **({"since_shipped": since} if (since := _since_shipped(attempt, promotion)) else {}),
            **({"objections": known} if known else {}),
            "put_back": put_back,  # the test changed the deployment itself, and it is again as it was
            "on_copy": not direct}  # False: the test changes the deployment itself (before/after), rolled back on failure


def _objections(attempt) -> list[str]:
    """What the records said against the change before it was tested (``sniffdog.mcp.second_thoughts``)."""
    said = ((attempt.detail or {}) if attempt else {}).get("objections")
    return [str(s) for s in said][:4] if isinstance(said, list) else []


def _put_off(attempt) -> str:
    """Why a run ended before anything was changed, where the reason may be gone in a moment (the cluster could not be read, another
    run was first). That is no verdict on the fix."""
    said = ((attempt.detail or {}) if attempt else {}).get("held")
    return _short(said) if isinstance(said, str) else ""


def _since_shipped(attempt, promotion: str | None) -> str:
    """What became of a shipped fix in production, once that is known (sniffdog/held.py writes it down)."""
    if promotion not in ("applied", "applied_as_test"):
        return ""
    detail = (attempt.detail or {}) if attempt else {}
    if attempt and attempt.recurred_count:
        return "did not hold: the trouble came back"
    held = detail.get("held")
    return str(held.get("sentence") or "") if isinstance(held, dict) else ""  # a run that was put off says why there, as plain text


def _short(text: str | None, limit: int = 400) -> str:
    """Trim engine detail for a sentence: no internal prefixes, and never cut mid-word."""
    text = (text or "").strip().rstrip(".").removeprefix("causal canary: ").removesuffix(" (original workload never changed)")
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0] + "…"


def _no_metrics_advice(harness) -> str:
    """What to do when no metric has data, depending on whether a Prometheus is connected at all."""
    label = getattr(harness, "metrics_label", "")
    if label:
        return (f"Prometheus is connected ({label}) but has no data for this workload; check that its pods are "
                "scraped (cAdvisor and kube-state-metrics)")
    problem, fix = why_none()
    return f"{problem[:1].lower()}{problem[1:]} {fix}".rstrip(". ")


def _fallback_namespaces() -> set[str]:
    return {n.strip() for n in os.getenv("SNIFFDOG_REFEREE_FALLBACK_NAMESPACES", "").split(",") if n.strip()}


def _may_change_memory(sub: "Submission") -> bool:
    """Whether what a fix changes can move how much memory the program needs, or may have. A probe or a rule for the network can't."""
    return bool(sub.rollback or sub.configmap) or any(
        p.image or p.env or p.command is not None or p.args is not None or "memory" in (p.resources.get("limits") or {}) for p in sub.change)


AS_A_WHOLE = "it can only be tried as a whole"  # how a reason starts that offers a check before and after
ANOTHER_CLAIM = "Claim what it should cure instead (health, restart_count or an error rate). Nothing was changed."


def settle_interrupted(store: RefereeStore, memory) -> list[str]:
    """Submissions still marked running although their attempt has ended: the process that ran the test died, and
    crash recovery (``FixHarness.recover_inflight``) settled only the attempt. Without this the workload would stay
    locked for every later fix. Returns the submissions that were settled."""
    settled = []
    for row in store.unsettled():
        update = {}
        if row["status"] == "running":
            att = memory.get_attempt(row["contract_id"])
            if att is not None and att.status == "finished" and att.outcome is not None:
                update["status"] = att.outcome.value
        if row["promotion"] == "running" and row.get("promotion_contract_id"):
            att = memory.get_attempt(row["promotion_contract_id"])
            if att is not None and att.status == "finished" and att.outcome is not None:
                update["promotion"] = PROMOTED.get(att.outcome.value, "failed")
        if update:
            store.update(row["id"], **update)
            settled.append(row["id"])
    return settled


class Referee:
    def __init__(self, harness, store: RefereeStore | None = None, workspace=None, *, http=None,
                 sleep=None) -> None:
        self.harness = harness
        self.store = store or RefereeStore(harness.memory)
        self.workspace = workspace
        self._http = http  # httpx.AsyncClient for callbacks (created on first use)
        self._sleep = sleep or asyncio.sleep
        self._deliveries: list[asyncio.Task] = []

    async def submit(self, sub: Submission, agent) -> dict:
        sub = await self._named(sub)
        ns, dep = sub.workload.namespace, sub.workload.deployment
        h = self.harness
        active = self.store.active_for(ns, dep)
        if active and active in settle_interrupted(self.store, h.memory):
            active = self.store.active_for(ns, dep)
        if active:
            raise Locked(active)
        await self._check_containers(ns, dep, sub.change)
        actions = await self._pinned(sub, agent)
        same = getattr(h.executor, "changes_nothing", None)
        if same is not None and all([await same(a) for a in actions]):
            raise Refused(f"{kinds.where(ns, dep)} has this already, so nothing would change and there is nothing to test. Read its settings as "
                          "they are now, and look for another cause")
        entity = k8s_entity_id(ns, dep)
        observable = await h._observable(entity)
        health = await self._health(sub, observable)
        incident, failure = self._incident(sub, agent, ns, dep, entity)
        claim, defaults = self._claim(sub, observable, incident, health)
        checked = [m for m in GUARDRAILS if observable is None or m in observable]
        contract = self._contract(sub, agent, incident, entity, failure, actions, claim, checked)
        objections = []
        if claim.metric == "restart_count" and claim.direction == "down" and (seldom := dies_too_seldom(health)):
            if health.oom_killed and (observable is None or "memory_usage" in observable) and _may_change_memory(sub):
                claim = Claim(metric="memory_usage", direction="down")
                defaults = {"claim": claim.model_dump(), "why": f"{seldom}. It is killed for its memory, and that shows within minutes: the test is "
                            "judged on memory use"}
                contract = self._contract(sub, agent, incident, entity, failure, actions, claim, checked)
            else:
                objections = [f"{seldom[:1].upper()}{seldom[1:]}. Claim what leads up to a crash instead (an error rate, memory use): this "
                              "test will most likely not be able to tell."]
        if (claim.metric == HEALTH and not sub.claim and any(
                observable is None or m in observable for m in DEFAULT_CLAIM_METRICS)
                and await self._health_cannot_tell(contract, health)):
            claim, defaults = self._claim(sub, observable, incident, health, visible=False)  # a metric can, so it is judged on that
            contract = self._contract(sub, agent, incident, entity, failure, actions, claim, checked)
        if sub.claim and observable is not None and claim.metric not in observable and getattr(health, "problems", None):
            # that can't be read here, and what is broken shows in Kubernetes itself: a test all the same, not a dead end
            seen = Claim(metric=HEALTH, direction="up")
            by_health = self._contract(sub, agent, incident, entity, failure, actions, seen, checked)
            if not await self._health_cannot_tell(by_health, health):
                defaults = {"claim": seen.model_dump(), "why": f"{claim.metric.replace('_', ' ')} can't be read here, so the test is judged on "
                            "what Kubernetes itself shows: whether the workload becomes healthy"}
                claim, contract = seen, by_health
        problems = h.policy.violations(contract, allowed_targets={dep})
        if problems:
            raise Refused("; ".join(problems))
        if claim.metric == HEALTH:
            await self._refuse_unjudgeable(contract, health)
        status, reason, verification = "awaiting_approval", "", "causal"
        if observable is not None and claim.metric not in observable:
            what = claim.metric.replace("_", " ")
            status, verification = "blocked", "blocked"
            reason = (f"no {what} data for {kinds.where(ns, dep)}, so this fix can't be measured. Production was not touched")
            if (ask := getattr(h.metrics, "lacks", None)) and (why := await ask(entity, claim.metric)):
                reason += f". Why: {why[0]}. {why[1]}"
            elif not [m for m in observable if m != HEALTH]:
                reason += "; " + _no_metrics_advice(h)
        # what cannot be put on a copy at all is applied on approval, checked before and after, and undone
        blockers = [] if status == "blocked" or not contract.copy_testable else (
            ["the controlled canary is turned off on this server"] if h.causal is None
            else await h.executor.clone_blockers(ns, dep))
        room = ""
        if status != "blocked" and contract.copy_testable and not blockers and hasattr(h, "let_in"):
            said = await h.let_in(contract)  # the rules, limits and quotas of the cluster, before a person is asked
            if said is not None and said.change:
                status = verification = "blocked"
                reason = f"{kinds.where(ns, dep)} can't have this change: {said.words}. Nothing was changed"
            elif said is not None and not said.replace:  # a test on its own pods would take away what can't come back
                status = verification = "blocked"
                reason = f"{said.words}. Nothing was changed"
            elif said is not None and not said.ok:
                blockers = [said.words]
                room = said.words  # whoever can make room for copies wants to know
        if status != "blocked" and not contract.copy_testable:
            verification = "canary"
        part = None
        if blockers:
            verification, reason, part = await self._instead_of_a_copy(contract, ns, blockers, room)
            status = "blocked" if verification == "blocked" else status
        if (status != "blocked" and claim.metric == HEALTH and ns in _fallback_namespaces()
                and self._copy_shows_nothing(contract, health)):
            # approval would find the same and block a copy test: offered as what it can be, before and after
            verification, reason = "canary", ("Kubernetes health can't show this fix on a copy: approving applies it "
                                              "to the deployment itself, checks before and after, and undoes it if it "
                                              "does not help")
        if sub.callback_url:
            validate_callback_url(sub.callback_url)
        h.memory.record_incident(incident)
        h.memory.add_proposed(contract)
        sid = "sub_" + uuid.uuid4().hex[:12]
        h.memory.annotate(contract.id, "referee", {"submission_id": sid, "agent": agent.handle})
        h.memory.annotate(contract.id, "cluster", kube.current_context())  # staging's lesson is not production's
        if sub.incident and sub.incident.reason:
            h.memory.annotate(contract.id, "reason", sub.incident.reason)
        unchecked = [m for m in GUARDRAILS if m not in checked]
        self.store.insert({
            "id": sid, "agent": agent.handle, "contract_id": contract.id, "namespace": ns, "deployment": dep,
            "payload": sub.model_dump_json(), "status": status, "reason": reason, "verification": verification,
            "guardrails_unchecked": json.dumps(unchecked), "callback_url": sub.callback_url, "created_at": time.time(),
        })
        if part:
            h.memory.annotate(contract.id, "part_plan", part)  # what is approved is what runs
        if objections:
            h.memory.annotate(contract.id, "objections", objections)  # whoever approves reads it
        result = {"submission_id": sid, "contract_id": contract.id, "status": status, "reason": reason,
                  "deployment": sub.workload.deployment,  # with its kind, also where only the name was given
                  "verification": verification, "defaults": defaults,
                  "tested_on_copy": contract.copy_testable and verification not in ("canary", "part"),
                  "guardrails": {"checked": checked, "unchecked": unchecked}, "production_touched": False,
                  **({"part": part} if part else {}), **({"objections": objections} if objections else {})}
        if status != "blocked" and (read_from := await h.read_from(contract)).get(claim.metric):
            result["read_from"] = read_from[claim.metric]["from"]
        if status != "blocked" and result["tested_on_copy"]:
            result["copies"] = await h.plan_copies(contract)  # what is approved is what runs
        if status == "blocked":
            self._notify(sid)
        hook = self._gitops()
        if hook is not None and status != "blocked":
            if unwritable(contract):
                if hook.manages(contract):
                    result["git"] = {"state": "not_written",
                                     "note": "Sniffdog can't write this change into Git: it is made there by hand"}
            else:
                git = await hook.prepare_fix(contract)  # its own tree and branch; nothing pushed
                if git is not None:
                    result["git"] = git
        return result

    async def _instead_of_a_copy(self, contract: FixContract, ns: str, blockers: list[str],
                                 room: str = "") -> tuple[str, str, dict | None]:
        """(verification, reason, plan) where a copy would do harm: some of the workload's own pods first, or all of it with a
        check before and after, or a clear no where a change would not last."""
        h, why = self.harness, "; ".join(blockers)
        no = ("blocked", f"can't test this safely on a copy: {why}. Production was not touched.", None)
        whole = ("canary", "", None)  # the namespace's owner has agreed to that beforehand
        if refused := await h._wont_stick(contract):
            return "blocked", f"{refused}. Nothing was changed.", None
        if ns in _fallback_namespaces() and (said := await h.shows_nothing(contract)):
            return "blocked", f"{said}. {ANOTHER_CLAIM}", None
        if h.causal is None or not hasattr(h.executor, "plan_part"):
            return whole if ns in _fallback_namespaces() else no
        plan = await h.plan_part(contract) if h.can_do_parts() else {"why_not": "none of its metrics can be read"}
        if "refused" in plan:
            return "blocked", f"{plan['refused']}. Nothing was changed.", None
        if "why_not" in plan:
            if said := await h.shows_nothing(contract):
                return "blocked", f"{plan['why_not']}. {said}. {ANOTHER_CLAIM}", None
            return whole if ns in _fallback_namespaces() else (
                "canary", f"{AS_A_WHOLE}: {'; '.join(filter(None, (room, plan['why_not'])))}", None)
        return "part", "", plan

    async def _named(self, sub: Submission) -> Submission:
        """The submission with its workload's kind. Whoever writes only a name may mean a StatefulSet or a DaemonSet:
        where no Deployment is called that and exactly one of the others is, it is that one."""
        find = getattr(self.harness.executor, "find_kind", None)
        if find is None or "/" in sub.workload.deployment:
            return sub
        meant = await find(sub.workload.namespace, sub.workload.deployment)
        return sub if meant is None else sub.model_copy(
            update={"workload": Workload(namespace=sub.workload.namespace, deployment=meant)})

    @staticmethod
    def _contract(sub: Submission, agent, incident: dict, entity: str, failure: str, actions: list[Action],
                  claim: Claim, checked: list[str]) -> FixContract:
        where = kinds.where(sub.workload.namespace, sub.workload.deployment)
        try:
            return FixContract(
                incident_id=incident["id"], entity_id=entity, failure_type=failure,
                hypothesis=(sub.incident.summary if sub.incident and sub.incident.summary
                            else f"{agent.handle}'s change to {where} moves {claim.metric} {claim.direction}"),
                rationale=f"submitted by {agent.handle} for verification",
                source="agent", source_ref=agent.handle,
                actions=actions,
                expectations=[Expectation(
                    metric=claim.metric,
                    comparator=Comparator.DROP_PCT if claim.direction == "down" else Comparator.RISE_PCT,
                    value=claim.min_effect_pct, within_seconds=claim.within_seconds)],  # health: always "healthy"
                abort_if=[AbortCondition(metric=m, comparator=Comparator.RISE_PCT, value=GUARDRAILS[m],
                                         grace_seconds=60) for m in checked],
                risk="medium", confidence=0.5,
            )
        except ValidationError as e:
            raise Refused("; ".join(str(err["msg"]).removeprefix("Value error, ") for err in e.errors())) from None

    async def _health_cannot_tell(self, contract: FixContract, health) -> bool:
        """Whether Kubernetes health says nothing about this change: it switches a check off, or a copy shows no trouble."""
        ex = self.harness.executor
        for a in contract.actions:
            if ex.switches_off(a, await ex.snapshot(a)):
                return True
        return bool(self._copy_shows_nothing(contract, health))

    async def _pinned(self, sub: Submission, agent) -> list[Action]:
        """The submitted actions as they would run: what only the cluster knows (which revision, what it changes) is
        read now, so the person approves exactly that. What cannot be done safely is refused here."""
        actions = sub.actions(agent.handle)
        prepare = getattr(self.harness.executor, "prepare_action", None)
        if prepare is None:
            return actions
        try:
            return [await prepare(a) for a in actions]
        except Exception as exc:  # noqa: BLE001 - the reason is the answer
            raise Refused(error_words(exc)) from None

    async def _health(self, sub: Submission, observable: list[str] | None):
        """The workload's Kubernetes health now, when this executor can read it."""
        reader = getattr(self.harness.executor, "health", None)
        if reader is None or (observable is not None and HEALTH not in observable):
            return None
        return await reader(sub.workload.namespace, sub.workload.deployment,
                            service=sub.service.name if sub.service else None)

    async def _refuse_unjudgeable(self, contract: FixContract, health) -> None:
        """Health proves nothing where nothing is visibly wrong, or where the change switches the check off."""
        if health is None or not health.problems:
            raise Refused("Kubernetes shows nothing wrong with this workload, so its health can't tell whether a change "
                          "fixed anything: add a claim naming a metric your fix should move")
        ex = self.harness.executor
        for a in contract.actions:
            off = ex.switches_off(a, await ex.snapshot(a))
            if off:
                raise Refused(f"health can't judge this change: {off}. Claim a metric instead")
        if contract.actions[0].namespace not in _fallback_namespaces():
            if why := self._copy_shows_nothing(contract, health):
                raise Refused(f"health can't prove this on a copy: {why}. Add a claim naming a metric your fix should "
                              "move")

    def _copy_shows_nothing(self, contract: FixContract, health) -> str | None:
        """Why a copy test judged on health would be refused at approval, or None when one can run."""
        if health is None or not contract.copy_testable or self.harness.causal is None:
            return None
        return copy_cannot_show(health.to_dict(),
                                restart=any(a.kind is ActionKind.RESTART_DEPLOYMENT for a in contract.actions))

    def _gitops(self):
        return next((x for x in getattr(self.harness, "hooks", []) if hasattr(x, "prepare_fix")), None)

    async def _check_containers(self, ns: str, dep: str, change: list[ContainerPatch]) -> None:
        lister = getattr(self.harness.executor, "containers", None)
        names = await lister(ns, dep) if lister else None
        if names is None:
            return  # unknown here: the server-side dry-run catches it before anything runs
        spec = {"containers": [{"name": n} for n in names]}
        for patch in change:
            try:
                apply_container_patch(spec, patch)
            except PatchError as e:
                raise Refused(f"{e} (workload {kinds.where(ns, dep)})") from None

    def _incident(self, sub: Submission, agent, ns: str, dep: str, entity: str) -> tuple[dict, str]:
        given = sub.incident.id if sub.incident and sub.incident.id else None
        if given:
            existing = self.harness.memory.get_prediction(given)
            if existing is None:
                raise Refused(f"no incident '{given}'; leave incident.id out to have one created")
            return {**existing, "id": given}, existing.get("failure_type") or "unknown"
        claim_metric = sub.claim.metric if sub.claim else DEFAULT_CLAIM_METRICS[0]
        incident = {
            "id": ASKED + uuid.uuid4().hex[:12], "source": "agent", "entity_id": entity, "entity_name": kinds.plain(dep),
            "entity_type": "service", "deployment": dep, "namespace": ns, "failure_type": "unknown",
            "failure_label": f"submitted by {agent.handle}", "severity": "warning", "confidence": 1.0,
            "time_to_failure": 0, "explanation": (sub.incident.summary if sub.incident else "") or "agent fix",
            "root_cause_attribution": [{"metric": claim_metric, "metric_key": claim_metric, "direction": "up"}],
            "ml_insights": {"causal_chains": []},
        }
        return incident, "unknown"

    def _claim(self, sub: Submission, observable: list[str] | None, incident: dict,
               health=None, *, visible: bool = True) -> tuple[Claim, dict]:
        """What the fix is judged on; where the agent doesn't say, by what is wrong. ``visible``: the workload's health may be it."""
        if sub.claim:
            return sub.claim, {}
        measured = observable is None or any(m != HEALTH for m in observable)
        if visible and health is not None and health.problems:
            # What is broken shows in Kubernetes itself: judge the fix on the workload becoming healthy. A Service that
            # reaches no pod has no traffic, and an error rate of 0 that no repair can lower.
            claim = Claim(metric=HEALTH, direction="up")
            return claim, {"claim": claim.model_dump()}
        rca = (incident.get("root_cause_attribution") or [{}])[0]
        killed = getattr(health, "oom_killed", False)  # a fix for that shows in memory, long before the next kill
        candidates = [rca["metric_key"]] if sub.incident and sub.incident.id and rca.get("metric_key") in TEMPLATES \
            else [*(("memory_usage",) if killed else ()), *DEFAULT_CLAIM_METRICS]
        metric = next((m for m in candidates if observable is None or m in observable), None)
        if metric is None and not measured:
            raise Refused("Sniffdog sees no metrics for this workload, so it can't judge a fix yet: "
                          + _no_metrics_advice(self.harness) + ", then submit again.")
        if metric is None:
            raise Refused("no metric to judge this fix on (no error rate or latency data for this workload); "
                          "add a claim naming the metric your fix should move")
        claim = Claim(metric=metric, direction="up" if rca.get("direction") == "down" and sub.incident else "down")
        return claim, {"claim": claim.model_dump()}

    # ── the two gates ────────────────────────────────────────────────────

    def _row(self, sid: str) -> dict:
        row = self.store.get(sid)
        if row is None:
            raise Refused(f"no submission {sid}")
        return row

    async def approve(self, sid: str, by: str, *, changes_production: bool = False) -> dict:
        """Gate 1: a person approves the test. A causal test runs on copies; it never changes the deployment.

        A change that cannot be put on a copy is applied to the workload itself. ``changes_production`` says the person
        was told so; without it such an approval is refused, whichever way it arrived."""
        row = self._row(sid)
        if row["status"] != "awaiting_approval":
            raise Refused(f"submission {sid} is {row['status']}, not awaiting approval")
        attempt = self.harness.memory.get_attempt(row["contract_id"])
        # a fallback that says why it can't be a copy test is new ground: it runs only if the person was told
        on_part = row["verification"] == "part"
        fallback = on_part or row["verification"] == "canary" and bool(row.get("reason"))
        if attempt is not None and (not attempt.contract.copy_testable or fallback) and not changes_production:
            raise Refused(f"approving {sid} changes production itself (it can't be tested on a copy): run `sniffdog "
                          f"referee approve {sid}` at a terminal, which shows the change first")
        before_after = row["verification"] == "canary"
        self.store.update(sid, status="running")
        try:
            report = await self.harness.execute(row["contract_id"], approved_by=by, force_before_after=before_after,
                                                **({"on_part": True} if on_part else {}))
        except Exception:
            self.store.update(sid, status="awaiting_approval")
            raise
        if report.status == "held" and NOT_NOW in report.reasons:  # a right that somebody can give, a rule that can be met: it waits
            self.store.update(sid, status="awaiting_approval")
            raise Refused(f"{report.detail}, and the fix still waits")
        outcome = report.outcome.value if report.outcome else report.status
        touched = (before_after and report.outcome is not None and outcome != "blocked"
                   and "nothing was written" not in report.detail)
        update = {"status": outcome}
        if touched:
            update["promotion"] = "applied_as_test"
        touched = touched or bool(report.part)  # some of its own pods, for the test
        self.store.update(sid, **update)
        if outcome in TERMINAL:
            self._notify(sid)
        return {"submission_id": sid, "outcome": outcome,
                "tested_on_copy": report.tested_on_copy,
                "evidence": report.evidence.value if report.evidence else None,
                "detail": report.detail, "production_touched": touched,
                **({"resolved": report.resolved, "resolved_detail": report.resolved_detail} if touched else {}),
                **({"case": report.case} if report.case else {}),
                "verdict": self.view(sid)}

    def not_to_ship(self, sid: str) -> str:
        """Why this one does not go into production, in words; "" when a person may send it there."""
        row = self._row(sid)
        if row["status"] == "confirmed" and row["promotion"] == "applied_as_test":
            return (f"{kinds.where(row['namespace'], row['deployment'])} runs this change already, on all of its pods: it "
                    "could only be tried as a whole")
        if row["status"] != "confirmed" or row["verification"] not in ("causal", "part"):
            return f"{sid} is not proven ({self.view(sid)['words']}), and only a fix that a test has proven goes into production"
        return f"{sid} {SHIPPED.get(row['promotion'], 'was already ' + row['promotion'])}" if row["promotion"] else ""

    async def promote(self, sid: str, approved_by: str) -> dict:
        """Gate 2: a person sends a proven fix to production, where it is checked again before/after."""
        if why := self.not_to_ship(sid):
            raise NotPromotable(why)
        row = self._row(sid)
        mem = self.harness.memory
        proven = mem.get_attempt(row["contract_id"]).contract
        hook = self._gitops()
        if hook is not None and hook.manages(proven) and unwritable(proven):
            raise NotPromotable("Git owns this workload and Sniffdog cannot write this change into it: make it in "
                                "the repository")
        if hook is not None and hook.manages(proven):
            # GitOps owns this workload: production changes through its pull request, not a direct patch
            try:
                pr = await hook.promote(proven)
            except ValueError as exc:
                raise NotPromotable(f"can't open a pull request for this fix: {exc}") from None
            self.store.update(sid, promotion="pr_opened")
            if row["verification"] == "part":
                await self.harness.drop_part(row["contract_id"])
            self._notify(sid)
            return {"submission_id": sid, "promotion": "pr_opened", "pull_request": pr.get("url"),
                    "branch": pr.get("branch"), "detail": pr.get("note") or pr.get("url") or "",
                    "production_touched": False, "verdict": self.view(sid)}
        # some of its pods may have the change already: then the rest only has to follow
        held = await self.harness.held_part(row["contract_id"]) if row["verification"] == "part" else None
        same, actions = getattr(self.harness.executor, "changes_nothing", None), [a for a in proven.actions if a.kind in AUTOMATABLE_KINDS]
        if held is None and same is not None and actions and all([await same(a) for a in actions]):  # somebody was quicker
            raise NotPromotable(f"{kinds.where(row['namespace'], row['deployment'])} runs this change already, on all of its pods: "
                                "there is nothing left to ship")
        step, n = proven.id + "-p", 1
        while mem.get_attempt(step) is not None:  # held back before, with nothing changed: this is another try
            n += 1
            step = f"{proven.id}-p{n}"
        promo = proven.model_copy(update={"id": step, "rationale": f"promotion of {proven.id}"})
        mem.add_proposed(promo)
        self.store.update(sid, promotion="running", promotion_contract_id=promo.id)
        report = await self.harness.execute(promo.id, approved_by=approved_by, force_before_after=True, compared=True,
                                            **({"held": held} if held else {}))
        outcome = report.outcome.value if report.outcome else report.status
        if outcome == "blocked":  # stopped before anything was written: still proven, and still to be shipped
            self.store.update(sid, promotion=None, promotion_contract_id=None)
            raise NotPromotable(report.detail)
        promotion = "failed" if "NOT UNDONE" in report.detail else PROMOTED.get(outcome, "failed")
        self.store.update(sid, promotion=promotion)
        if held:
            self.harness.note_part(row["contract_id"], state="shipped" if promotion == "applied" else "back")
        self._notify(sid)
        return {"submission_id": sid, "promotion": promotion, "outcome": outcome, "detail": report.detail,
                "resolved": report.resolved, "resolved_detail": report.resolved_detail,
                "production_touched": promotion in ("applied", "rolled_back"), "verdict": self.view(sid)}

    async def reject(self, sid: str, reason: str, by: str) -> dict:
        """No at either gate: before the test (nothing runs) or after a proven test (production stays as is)."""
        if not reason.strip():
            raise Refused("a reason is required to reject")
        row = self._row(sid)
        if row["status"] == "awaiting_approval":
            from .contract import Evidence, Outcome

            self.harness.memory.record_outcome(row["contract_id"], Outcome.REJECTED, Evidence.HUMAN,
                                               {"detail": f"rejected by {by}: {reason}"})
            self.store.update(sid, status="rejected", reason=f"rejected by {by}: {reason}")
            self._notify(sid)
            return {"submission_id": sid, "status": "rejected", "production_touched": False,
                    "verdict": self.view(sid)}
        if row["status"] == "confirmed":
            return await self.reject_promotion(sid, reason, by)
        raise Refused(f"submission {sid} is {row['status']}: nothing to reject")

    async def reject_promotion(self, sid: str, reason: str, by: str) -> dict:
        row = self._row(sid)
        if row["promotion"]:
            raise NotPromotable(f"submission {sid} was already {row['promotion']}")
        self.store.update(sid, promotion="rejected", reason=f"promotion rejected by {by}: {reason}")
        put_back = await self.harness.drop_part(row["contract_id"]) if row["verification"] == "part" else ""
        self._notify(sid)
        return {"submission_id": sid, "promotion": "rejected", "production_touched": False,
                **({"put_back": put_back} if put_back else {})}

    # ── what people and agents see ───────────────────────────────────────

    def view(self, sid: str) -> dict:
        row = self._row(sid)
        memory, promo = self.harness.memory, row.get("promotion_contract_id")
        return verdict_view(row, memory.get_attempt(row["contract_id"]), memory.get_attempt(promo) if promo else None)

    def scorecard(self) -> dict[str, dict]:
        """Per agent: graded trials (the canary verdicts), never the promotions."""
        from .memory import wilson_lower_bound

        cards: dict[str, dict] = {}
        for row in self.store.all():
            c = cards.setdefault(row["agent"], {"trials": 0, "proven": 0, "not_proven": 0, "made_worse": 0,
                                                "couldnt_tell": 0, "blocked": 0, "rejected": 0, "causal_trials": 0,
                                                "before_after_trials": 0, "_effects": [], "last": []})
            key = {"confirmed": "proven", "refuted": "not_proven", "aborted": "made_worse",
                   "inconclusive": "couldnt_tell", "failed_to_apply": "couldnt_tell", "blocked": "blocked",
                   "rejected": "rejected"}.get(row["status"])
            view = self.view(row["id"])
            if not view["compared"] and key in ("proven", "not_proven"):
                key = None  # nothing was proven either way: a before/after look is not a comparison
            if view["words"] == "weak proof":
                key = "couldnt_tell"  # it may help, but the number it was judged on moves with any such change
            if key:
                c[key] += 1
            if key in ("proven", "not_proven", "made_worse"):
                c["trials"] += 1
                c["causal_trials" if row["verification"] in ("causal", "part") else "before_after_trials"] += 1
                if view["effect_pct"] is not None:
                    c["_effects"].append(view["effect_pct"])
            if len(c["last"]) < 10:
                c["last"].append(view["sentence"])
        for c in cards.values():
            effects = c.pop("_effects")
            c["wilson_lower_bound"] = round(wilson_lower_bound(c["proven"], c["trials"]), 4) if c["trials"] else 0.0
            c["median_effect_pct"] = statistics.median(effects) if effects else None
        return cards

    # ── signed callbacks: delivered in the background, never blocking or failing a verdict ──────────

    def _notify(self, sid: str) -> None:
        row = self.store.get(sid)
        if not row or not row.get("callback_url") or self.workspace is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._deliveries.append(loop.create_task(self._deliver(sid)))

    async def drain(self) -> None:
        """Wait for callbacks in flight (tests, shutdown)."""
        while self._deliveries:
            await self._deliveries.pop()

    async def _deliver(self, sid: str) -> None:
        import httpx

        row = self.store.get(sid)
        body = json.dumps(self.view(sid)).encode()
        secret = self.workspace.agent_secret(row["agent"])
        sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        client = self._http or httpx.AsyncClient()
        last = ""
        try:
            for attempt in range(1, 4):
                try:
                    if self._http is None:  # its name may lead somewhere else by now than when it was given
                        await asyncio.to_thread(validate_callback_url, row["callback_url"])
                    r = await client.post(row["callback_url"], content=body, timeout=5.0,
                                          headers={"Content-Type": "application/json", "X-Sniffdog-Signature": sig})
                    if r.status_code < 300:
                        self.store.update(sid, callback_status="delivered")
                        return
                    last = f"HTTP {r.status_code}"
                except Exception as exc:  # noqa: BLE001 - a dead callback never breaks the verdict
                    last = type(exc).__name__
                if attempt < 3:
                    await self._sleep(CALLBACK_BACKOFF[attempt - 1])
            self.store.update(sid, callback_status=f"failed after 3 attempts ({last})")
            logger.warning("referee callback for %s failed: %s", sid, last)
        finally:
            if self._http is None:
                await client.aclose()

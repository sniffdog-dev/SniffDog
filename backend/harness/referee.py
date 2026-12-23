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

from . import kube
from .container_patch import PatchError, apply_container_patch
from .gitops import unwritable
from .health import copy_cannot_show
from .masking import error_words
from .wording import moved_by_itself
from .contract import (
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
from .prometheus import DEFAULT_QUERIES as TEMPLATES, k8s_entity_id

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
    namespace: str = Field(min_length=1, max_length=63)
    deployment: str = Field(min_length=1, max_length=253)


class IncidentRef(BaseModel):
    id: str | None = None
    summary: str = Field(default="", max_length=500)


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
TERMINAL = ("confirmed", "refuted", "aborted", "inconclusive", "blocked", "rejected", "failed_to_apply")


def verdict_view(row: dict, attempt, promoted=None) -> dict:
    """The verdict as a person reads it (one sentence first) and as software reads it (the fields)."""
    status = row["status"]
    contract = attempt.contract if attempt else None
    metric = contract.expectations[0].metric if contract else ""
    j = ((attempt.detail or {}).get("causal") or {}).get(metric) if attempt else None
    effect = round(j["effect"] * 100, 1) if j and j.get("effect") is not None else None
    ci = [round(j["lower"] * 100, 1), round(j["upper"] * 100, 1)] if j and j.get("lower") is not None else None
    promotion = row.get("promotion")
    touched = promotion in ("applied", "rolled_back", "applied_as_test")
    what = METRIC_WORDS.get(metric, metric.replace("_", " "))
    direction = (contract.expectations[0].comparator.value if contract else "")
    moved = "fell" if direction in ("drop_pct", "lt", "le") else "rose"
    detail = (attempt.detail or {}).get("detail", "") if attempt else ""
    reason = row.get("reason") or detail
    # A controlled test runs on copies that take live traffic next to the original pods; the deployment itself
    # is not changed. A before/after test (the fallback) changes the deployment and rolls back on failure.
    direct = row.get("verification") == "canary" or promotion == "applied_as_test"
    testable = contract.copy_testable if contract else True
    proves = testable and not direct  # only a copy next to an unchanged one can prove anything
    versus = "before and after the change" if direct else "against an unchanged copy"
    unchanged = ("The change was applied to the deployment for the test and rolled back." if direct
                 else "Your deployment was not changed.")
    weak = bool(contract and proves and status == "confirmed" and metric in moved_by_itself(contract.model_dump(mode="json")))
    if status == "failed_to_apply" and "nothing was written" in detail:  # refused before it reached the cluster
        unchanged, touched = "Nothing was changed.", False
    if status == "confirmed" and metric == HEALTH and (direct or not testable):
        why = "" if testable else " This kind of change can't be tested on a copy, so this is not proof."
        sentence = f"Improved: the workload is healthy in Kubernetes after the change. Production was changed.{why}"
    elif status == "confirmed" and not proves:  # measured before and after only: an improvement, never a proof
        size = f" {abs(effect):g}%" if effect is not None else ""
        sentence = (f"Improved: {what}{(' ' + moved) if size else ' got better'}{size} {versus}. It was applied to your "
                    "deployment and not tested on a copy, so this is not proof.")
    elif status == "confirmed" and metric == HEALTH:
        tail = {"applied": "Promoted to production.", "rolled_back": "Promoted, then rolled back in production.",
                "pr_opened": "Pull request opened; production changes when it is merged.",
                "rejected": "Promotion declined; your deployment was not changed."}.get(
                    promotion, "Your deployment is not changed yet.")
        sentence = f"Proven: the copy with the change stayed healthy while the unchanged copy did not. {tail}"
    elif status == "refuted" and metric == HEALTH:
        sentence = f"Not proven: {_short(detail) or 'the copy with the change was not healthy'}. {unchanged}"
    elif status == "refuted" and not proves:
        sentence = f"Not improved: {what} did not move enough {versus}. {unchanged}"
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
                    f"returns. {tail}" if weak else f"Proven: {result}. {tail}")
    elif status == "refuted":
        sentence = f"Not proven: {what} did not move enough {versus}. {unchanged}"
    elif status == "aborted":
        sentence = (f"Made things worse: {_short(reason) or what + ' got worse on the fixed copy'}. "
                    + ("Rolled back." if direct else f"Test stopped and the copies removed. {unchanged}"))
    elif status in ("inconclusive", "failed_to_apply"):
        sentence = f"Couldn't tell: {_short(reason) or 'not enough data'}. {unchanged}"
    elif status == "blocked":
        sentence = f"Blocked: {_short(row.get('reason') or reason)}."
    elif status == "rejected":
        sentence = f"Rejected: {_short(row.get('reason'))}. Nothing was changed."
    elif status == "running":
        sentence = ("Testing directly on the deployment now (before and after)." if direct else
                    "Testing on a copy now; the copy takes live traffic. Your deployment is not changed.")
    elif direct:
        why = "this workload can't be copied" if testable else "this kind of change can't be tested on a copy"
        if testable and row.get("reason"):
            why = "Kubernetes health can't show this fix on a copy"
        sentence = ("Waiting for a person to approve it. Nothing has been changed. Approving applies it to your "
                    f"deployment, because {why}; it is undone if it does not help.")
    else:
        sentence = "Waiting for a person to approve the test. Nothing has been changed."
    words = "weak proof" if weak else WORDS.get(status, status)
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
    put_back = bool(promotion == "applied_as_test" and touched and not failed and status != "confirmed"
                    and not (attempt and (attempt.detail or {}).get("kept")))
    return {"submission_id": row["id"], "agent": row["agent"], "sentence": sentence, "outcome": status,
            "words": words, "tested_on_copy": proves, "resolved": resolved.get("resolved"),
            **({"copy_evidence": failed} if (failed := (attempt.detail or {}).get("copy_evidence")
                                             if attempt else None) else {}),
            "evidence": (getattr(getattr(attempt, "evidence", None), "value", None)
                         if status in ("confirmed", "refuted", "aborted") else None),
            "metric": metric, "effect_pct": effect, "ci_pct": ci,
            "direction": ("down" if moved == "fell" else "up") if contract else None,  # which way the claim said it moves
            "guardrails": {"unchecked": json.loads(row.get("guardrails_unchecked") or "[]"),
                           "checked": [a.metric for a in contract.abort_if] if contract else []},
            "production_touched": touched, "promotion": promotion, "contract_id": row["contract_id"],
            **({"since_shipped": since} if (since := _since_shipped(attempt)) else {}),
            "put_back": put_back,  # the test changed the deployment itself, and it is again as it was
            "on_copy": not direct}  # False: the test changes the deployment itself (before/after), rolled back on failure


def _since_shipped(attempt) -> str:
    """What became of a shipped fix in production, once that is known (sniffdog/held.py writes it down)."""
    detail = (attempt.detail or {}) if attempt else {}
    if attempt and attempt.recurred_count:
        return "did not hold: the trouble came back"
    return str((detail.get("held") or {}).get("sentence") or "")


def _short(text: str | None, limit: int = 400) -> str:
    """Trim engine detail for a sentence: no internal prefixes, and never cut mid-word."""
    text = (text or "").strip().rstrip(".").removeprefix("causal canary: ")
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0] + "…"


def _no_metrics_advice(harness) -> str:
    """What to do when no metric has data, depending on whether a Prometheus is connected at all."""
    label = getattr(harness, "metrics_label", "")
    if label:
        return (f"Prometheus is connected ({label}) but has no data for this workload; check that its pods are "
                "scraped (cAdvisor and kube-state-metrics)")
    return ("no Prometheus was found in the cluster; install one (for example kube-prometheus-stack) or set "
            "SNIFFDOG_PROMETHEUS_URL to yours")


def _fallback_namespaces() -> set[str]:
    return {n.strip() for n in os.getenv("SNIFFDOG_REFEREE_FALLBACK_NAMESPACES", "").split(",") if n.strip()}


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
        ns, dep = sub.workload.namespace, sub.workload.deployment
        h = self.harness
        active = self.store.active_for(ns, dep)
        if active and active in settle_interrupted(self.store, h.memory):
            active = self.store.active_for(ns, dep)
        if active:
            raise Locked(active)
        await self._check_containers(ns, dep, sub.change)
        actions = await self._pinned(sub, agent)
        entity = k8s_entity_id(ns, dep)
        observable = await h._observable(entity)
        health = await self._health(sub, observable)
        incident, failure = self._incident(sub, agent, ns, dep, entity)
        claim, defaults = self._claim(sub, observable, incident, health)
        checked = [m for m in GUARDRAILS if observable is None or m in observable]
        contract = self._contract(sub, agent, incident, entity, failure, actions, claim, checked)
        if (claim.metric == HEALTH and not sub.claim and any(
                observable is None or m in observable for m in DEFAULT_CLAIM_METRICS)
                and await self._health_cannot_tell(contract, health)):
            claim, defaults = self._claim(sub, observable, incident)  # a metric can, so it is judged on that
            contract = self._contract(sub, agent, incident, entity, failure, actions, claim, checked)
        problems = h.policy.violations(contract, allowed_targets={dep})
        if problems:
            raise Refused("; ".join(problems))
        if claim.metric == HEALTH:
            await self._refuse_unjudgeable(contract, health)
        status, reason, verification = "awaiting_approval", "", "causal"
        if observable is not None and claim.metric not in observable:
            what = claim.metric.replace("_", " ")
            status, verification = "blocked", "blocked"
            reason = (f"no {what} data for {ns}/{dep}, so this fix can't be measured. Production was not touched")
            if not [m for m in observable if m != HEALTH]:
                reason += "; " + _no_metrics_advice(h)
        # what cannot be put on a copy at all is applied on approval, checked before and after, and undone
        blockers = [] if status == "blocked" or not contract.copy_testable else (
            ["the controlled canary is turned off on this server"] if h.causal is None
            else await h.executor.clone_blockers(ns, dep))
        if status != "blocked" and not contract.copy_testable:
            verification = "canary"
        if blockers:
            if ns in _fallback_namespaces():
                verification = "canary"  # before/after: the test itself changes production (one approval)
            else:
                status, verification = "blocked", "blocked"
                reason = ("can't test this safely on a copy: " + "; ".join(blockers)
                          + ". Production was not touched.")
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
        unchecked = [m for m in GUARDRAILS if m not in checked]
        self.store.insert({
            "id": sid, "agent": agent.handle, "contract_id": contract.id, "namespace": ns, "deployment": dep,
            "payload": sub.model_dump_json(), "status": status, "reason": reason, "verification": verification,
            "guardrails_unchecked": json.dumps(unchecked), "callback_url": sub.callback_url, "created_at": time.time(),
        })
        result = {"submission_id": sid, "contract_id": contract.id, "status": status, "reason": reason,
                  "verification": verification, "defaults": defaults,
                  "tested_on_copy": contract.copy_testable and verification != "canary",
                  "guardrails": {"checked": checked, "unchecked": unchecked}, "production_touched": False}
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

    @staticmethod
    def _contract(sub: Submission, agent, incident: dict, entity: str, failure: str, actions: list[Action],
                  claim: Claim, checked: list[str]) -> FixContract:
        where = f"{sub.workload.namespace}/{sub.workload.deployment}"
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
                raise Refused(f"{e} (workload {ns}/{dep})") from None

    def _incident(self, sub: Submission, agent, ns: str, dep: str, entity: str) -> tuple[dict, str]:
        given = sub.incident.id if sub.incident and sub.incident.id else None
        if given:
            existing = self.harness.memory.get_prediction(given)
            if existing is None:
                raise Refused(f"no incident '{given}'; leave incident.id out to have one created")
            return {**existing, "id": given}, existing.get("failure_type") or "unknown"
        claim_metric = sub.claim.metric if sub.claim else DEFAULT_CLAIM_METRICS[0]
        incident = {
            "id": "ref-" + uuid.uuid4().hex[:12], "source": "agent", "entity_id": entity, "entity_name": dep,
            "entity_type": "service", "deployment": dep, "namespace": ns, "failure_type": "unknown",
            "failure_label": f"submitted by {agent.handle}", "severity": "warning", "confidence": 1.0,
            "time_to_failure": 0, "explanation": (sub.incident.summary if sub.incident else "") or "agent fix",
            "root_cause_attribution": [{"metric": claim_metric, "metric_key": claim_metric, "direction": "up"}],
            "ml_insights": {"causal_chains": []},
        }
        return incident, "unknown"

    def _claim(self, sub: Submission, observable: list[str] | None, incident: dict,
               health=None) -> tuple[Claim, dict]:
        if sub.claim:
            return sub.claim, {}
        measured = observable is None or any(m != HEALTH for m in observable)
        if health is not None and health.problems:
            # What is broken shows in Kubernetes itself: judge the fix on the workload becoming healthy. A Service that
            # reaches no pod has no traffic, and an error rate of 0 that no repair can lower.
            claim = Claim(metric=HEALTH, direction="up")
            return claim, {"claim": claim.model_dump()}
        rca = (incident.get("root_cause_attribution") or [{}])[0]
        candidates = [rca["metric_key"]] if sub.incident and sub.incident.id and rca.get("metric_key") in TEMPLATES \
            else list(DEFAULT_CLAIM_METRICS)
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
        fallback = row["verification"] == "canary" and bool(row.get("reason"))
        if attempt is not None and (not attempt.contract.copy_testable or fallback) and not changes_production:
            raise Refused(f"approving {sid} changes production itself (it can't be tested on a copy): run `sniffdog "
                          f"referee approve {sid}` at a terminal, which shows the change first")
        before_after = row["verification"] == "canary"
        self.store.update(sid, status="running")
        try:
            report = await self.harness.execute(row["contract_id"], approved_by=by, force_before_after=before_after)
        except Exception:
            self.store.update(sid, status="awaiting_approval")
            raise
        outcome = report.outcome.value if report.outcome else report.status
        touched = (before_after and report.outcome is not None and outcome != "blocked"
                   and "nothing was written" not in report.detail)
        update = {"status": outcome}
        if touched:
            update["promotion"] = "applied_as_test"
        self.store.update(sid, **update)
        if outcome in TERMINAL:
            self._notify(sid)
        return {"submission_id": sid, "outcome": outcome,
                "tested_on_copy": report.tested_on_copy,
                "evidence": report.evidence.value if report.evidence else None,
                "detail": report.detail, "production_touched": touched,
                **({"resolved": report.resolved, "resolved_detail": report.resolved_detail} if touched else {}),
                "verdict": self.view(sid)}

    async def promote(self, sid: str, approved_by: str) -> dict:
        """Gate 2: a person sends a proven fix to production, where it is checked again before/after."""
        row = self._row(sid)
        if row["status"] != "confirmed" or row["verification"] != "causal":
            raise NotPromotable(f"submission {sid} is {row['status']}: only a fix the canary proved can be promoted")
        if row["promotion"]:
            raise NotPromotable(f"submission {sid} was already {row['promotion']}")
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
            self._notify(sid)
            return {"submission_id": sid, "promotion": "pr_opened", "pull_request": pr.get("url"),
                    "branch": pr.get("branch"), "detail": pr.get("note") or pr.get("url") or "",
                    "production_touched": False, "verdict": self.view(sid)}
        promo =proven.model_copy(update={"id": proven.id + "-p", "rationale": f"promotion of {proven.id}"})
        mem.add_proposed(promo)
        self.store.update(sid, promotion="running", promotion_contract_id=promo.id)
        report = await self.harness.execute(promo.id, approved_by=approved_by, force_before_after=True)
        outcome = report.outcome.value if report.outcome else report.status
        promotion = "failed" if "NOT UNDONE" in report.detail else PROMOTED.get(outcome, "failed")
        self.store.update(sid, promotion=promotion)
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
        self._notify(sid)
        return {"submission_id": sid, "promotion": "rejected", "production_touched": False}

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
            if not view["tested_on_copy"] and key in ("proven", "not_proven"):
                key = None  # nothing was proven either way: a before/after look is not a trial on a copy
            if view["words"] == "weak proof":
                key = "couldnt_tell"  # it may help, but the number it was judged on moves with any such change
            if key:
                c[key] += 1
            if key in ("proven", "not_proven", "made_worse"):
                c["trials"] += 1
                c["causal_trials" if row["verification"] == "causal" else "before_after_trials"] += 1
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

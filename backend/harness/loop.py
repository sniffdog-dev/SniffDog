"""The fix harness, as two LangGraph graphs.

``plan`` graph   record -> (propose x N, in parallel) -> fence -> persist
``fix`` graph    load -> prepare -> [await_decision] -> (causal canary) -> baseline -> apply
                 -> observe <-> wait -> (rollback) -> finish
``causal canary`` canary_start -> canary_observe <-> canary_wait -> canary_end
                 Treatment and control arms (clone Deployments) serve the same traffic; an
                 anytime-valid sequential test decides. Only a causally confirmed fix is promoted
                 to the real workload, which is then checked before/after as usual. A refuted fix
                 never touches the original Deployment (see ``causal.py``).

The fix graph runs with a durable checkpointer (``durability="sync"``), which buys
three safety properties a hand-rolled loop does not have:

* approval is a persisted breakpoint: a pending decision survives a restart;
* the pre-change snapshots are checkpointed *before* anything is applied, so a
  crash mid-canary can be rolled back on the next start (``recover_inflight``);
* ``apply`` derives absolute targets from the snapshot, so re-running it is idempotent.

Invariants (kept from the original loop and covered by tests): no change is
applied unless the telemetry that would prove it wrong is observable, and no
change survives its own refutation.

Approval uses a static breakpoint (``interrupt_before``) plus ``aupdate_state``, and events
travel inside checkpointed state. (Written when the project targeted Python 3.10, where
LangGraph's ``interrupt()`` was unavailable in async graphs; it is kept because it is explicit
and checkpoint-friendly. The project now requires 3.11.)
"""

from __future__ import annotations

import asyncio
import logging
import operator
import sys
import time
import uuid
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from copy import deepcopy
from datetime import datetime, timezone
from typing import Annotated, Any, Awaitable, Callable, Container, Protocol, TypedDict

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from . import cases, kinds
from .causal import (
    CONFIRMED,
    HARM,
    REFUTED,
    TOO_SHORT,
    LESS_THAN_SAID,
    MOVED,
    WITHIN_LUCK,
    CausalConfig,
    add_pair,
    add_pods,
    FRESH_VS_AGED,
    choose_design,
    describe,
    held_to_pods,
    judge,
    judge_pods,
    less_than_said_words,
    looks_better,
    mechanical_metrics,
    new_pods,
    new_series,
    predicted_effect,
    within_luck_words,
    WINDOW_SECONDS,
    broken_since,
    lasting_harm,
    nothing_to_improve,
)
from .contract import (
    AUTOMATABLE_KINDS,
    HEALTH,
    Action,
    ActionKind,
    Evidence,
    FixContract,
    Outcome,
    holds,
)
from .part_loop import IMPROVED, PART, WHOLE, PartRun, moved_words
from .parts import WontStick
from .proof import pack, planned_looks
from .spread import MAX_COPIES, Spread, copies_needed
from .executors import Executor
from .health import (ABORT_GRACE, DEATHS_ON_COPY, ERROR_RATE_OK, MAX_WATCH, NO_POD_GRACE, RESOLVE_TIMEOUT, SOAK_SECONDS,
                     Health, copy_cannot_show, deaths, fails_the_same_way, judged_by_deaths, watch_seconds)
from .checks.nodes import dur
from .copies import HAND_BACK, NEVER, NOT_NOW, TROUBLE_AFTER, LetIn, NoCopies, no_right
from .masking import error_words
from .memory import FixMemory, RecalledFix
from .metrics import MetricSource
from .policy import AutonomyPolicy, Policy
from .prometheus import parse_k8s_entity
from .proposers import Proposal, ProposalContext, Proposer, deployment_name, incident_namespace
from .model import runbooks_for, sanitize_log_lines
from .signature import IncidentSignature
from .young import BETTER, MOVES_AFTER_START, NOT_BETTER, NOT_KNOWN, NOT_YET, SHOWS_AGE, YoungPods
from .wording import harm_words

logger = logging.getLogger(__name__)

EventSink = Callable[[dict], None]


class HarnessHook(Protocol):
    """Side-effects around a fix that the harness itself stays ignorant of (GitOps, ticketing, ...)."""

    async def before_apply(self, contract: FixContract) -> str | None:
        """Called before the real workload is changed; a returned reason blocks the change."""

    async def after_verdict(self, contract: FixContract, outcome: Outcome, evidence: Evidence,
                            detail: str) -> dict | None:
        """Called once the outcome is recorded; may return an event dict to emit ({type, content, ...})."""
AWAY = 120.0  # seconds without a look that are no slow answer any more
SILENT = 90.0  # seconds without any reading, after which whoever watches a test is told
CLEANUP_GRACE = 900.0  # the cluster removes the copies itself this long after the longest a test can take
_MAX_TIMELINE = 120
UNDO_WATCH = 180.0  # how long an undo of a StatefulSet is seen through: it replaces its pods one after the other
ROLLING_PATIENCE = 300.0  # a rollout that got no further for this long is stuck
ROLLING_LONGEST = 3600.0  # and one that takes longer than this goes on without being watched
AWAITING = "await_decision"


class HarnessError(Exception):
    pass


class NotRunnable(HarnessError):
    pass


class NoExecutor(HarnessError):
    pass


@dataclass
class Plan:
    incident_id: str
    signature: IncidentSignature
    recalled: list[RecalledFix]
    proposals: list[Proposal]
    suppressed: list[dict] = field(default_factory=list)
    blocked: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    recurred_attempts: list[str] = field(default_factory=list)
    hints: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "incident_id": self.incident_id,
            "signature": {
                "failure_type": self.signature.failure_type,
                "entity_type": self.signature.entity_type,
                "entity_name": self.signature.entity_name,
                "metrics": sorted(self.signature.metrics),
                "causal": sorted(self.signature.causal),
            },
            "recalled": [r.to_dict() for r in self.recalled],
            "proposals": [p.to_dict() for p in self.proposals],
            "suppressed": self.suppressed,
            "blocked": self.blocked,
            "notes": self.notes,
            "recurred_attempts": self.recurred_attempts,
            **({"hints": self.hints} if self.hints else {}),
        }


@dataclass
class RunReport:
    contract_id: str
    outcome: Outcome | None  # None for a dry run or while awaiting approval
    evidence: Evidence | None
    executor: str
    detail: str = ""
    status: str = "finished"  # finished | awaiting_approval | dry_run | held
    reasons: list[str] = field(default_factory=list)  # why approval is needed
    baselines: dict = field(default_factory=dict)
    timeline: list[dict] = field(default_factory=list)
    rollbacks: list[str] = field(default_factory=list)
    next_candidates: list[str] = field(default_factory=list)
    resolved: bool | None = None  # the original problem is gone (None: nothing can say)
    resolved_detail: str = ""
    copy_evidence: dict = field(default_factory=dict)  # why a copy failed: logs, events, state (untrusted)
    tested_on_copy: bool = False  # judged on a copy next to an unchanged one, not only before and after
    part: dict = field(default_factory=dict)  # tested on a part of the workload's own pods: which, and what became of it
    case: dict = field(default_factory=dict)  # what was wrong, why and what was changed, in fixed words (see cases.py)

    def to_dict(self) -> dict:
        return {
            "resolved": self.resolved,
            "resolved_detail": self.resolved_detail,
            **({"copy_evidence": self.copy_evidence} if self.copy_evidence else {}),
            "contract_id": self.contract_id,
            "status": self.status,
            "outcome": self.outcome.value if self.outcome else None,
            "evidence": self.evidence.value if self.evidence else None,
            "executor": self.executor,
            "detail": self.detail,
            "reasons": self.reasons,
            "baselines": self.baselines,
            "timeline": self.timeline,
            "rollbacks": self.rollbacks,
            "next_candidates": self.next_candidates,
            "tested_on_copy": self.tested_on_copy,
            **({"part": self.part} if self.part else {}),
            **({"case": self.case} if self.case else {}),
        }


# ── graph states ─────────────────────────────────────────────────────────────

class _PlanState(TypedDict, total=False):
    prediction: dict
    ctx: ProposalContext
    recurred: list[str]
    candidates: Annotated[list, operator.add]
    notes: Annotated[list, operator.add]
    events: Annotated[list, operator.add]
    kept: list
    blocked: list
    suppressed: list
    held_back: dict[str, str]  # an add-on's fix classes not to propose, and why
    plan: Plan


class _FixState(TypedDict, total=False):
    contract_id: str
    approved_by: str | None
    dry_run_only: bool
    force_before_after: bool
    contract: dict
    evidence: str
    snapshots: dict  # str(action index) -> executor snapshot
    baselines: dict
    needs_human: bool
    decision_reasons: list
    rejected: str | None
    rejected_by: str | None
    applied: list
    failed_index: int | None
    t0: float
    exp: list
    timeline: Annotated[list, operator.add]
    events: Annotated[list, operator.add]
    outcome: str | None
    detail: str
    rollbacks: list
    result: str  # "" | recorded | held | dry_run
    next_candidates: list
    # causal canary
    design: str | None  # causal.TWO_ARM | causal.FRESH_VS_AGED | None (before/after only)
    claimed: bool
    arms: dict
    canary_t0: float
    canary_ready_at: float | None
    looked_at: float  # when the copies were looked at last
    away: float  # seconds nobody looked in the middle of the test: this computer slept, or was cut off
    heard: float  # when anything was last read from either side
    silent: bool  # it has been said that nothing is read any more
    copies: dict  # plan_copies(): how many copies a side, and how much this service's own pods differ
    on_part: bool  # a person agreed that a part of the workload's own pods is changed for the test
    compared: bool  # this very change was compared with unchanged pods before: here it only has to hold
    starts: dict | None  # when each pod had started, right before a change that restarts them all (see ``young``)
    whole: dict  # what was read before and after a change to all pods at once
    part: dict  # plan_part(): which of its pods get the change first, and which are restarted as they are
    part_moved: float  # when a part on its way up last got further
    part_running: str
    part_health: dict | None  # the workload's health right before its first pod got the change
    part_info: dict  # what became of the part, for whoever reads the verdict
    held: dict | None  # {"arms", "snapshots"}: a part that helped and is let through to the rest now
    older: float  # by how many seconds the changed copies began before the unchanged ones
    series: dict  # expectation index -> causal.new_series() accumulator, for a side read as a whole
    pods: dict  # expectation index -> causal.new_pods() accumulator, for a metric read pod by pod
    causal: dict  # metric -> latest causal.Judgement as a dict
    measured: dict | None  # proof.pack(): the numbers the verdict was made from, for the receipt
    canary_verdict: str | None
    harm_since: dict  # abort condition -> since when the changed copy has broken it without a break
    off_the_scale: dict  # metric -> the end of its histogram, where both sides were beyond it
    live_harm_since: dict  # the same on the workload itself
    rolling: dict | None  # a StatefulSet or DaemonSet on its way to the change: since when, and when it last got further
    causal_detail: str
    causal_confirmed: bool
    arms_deleted: bool
    # Kubernetes health
    health_before: dict | None  # health.Health as a dict, read right before the change
    resolve_t0: float
    healthy_since: float | None
    resolved: dict  # {"resolved": bool | None, "detail": str}
    copy_evidence: dict  # what a failed copy said before it was deleted
    undo_failed: str  # why the automatic undo did not happen ("" when it did)
    watch_next: bool  # confirmed on the workload itself: watch whether the trouble is gone
    tries_before: dict | None  # a quota raise: the pods and refusals there were, to tell whether any was tried since
    kept: bool  # the window ended before anything was tried under the change: it stays, and nothing is claimed
    control_seen: dict | None  # what the unchanged copy showed, poll by poll, in a health comparison
    case: dict  # cases.describe, read right before the test


EXPLORE_TRIALS = 3  # below this many real tests, a fix class is still worth exploring


def learn_order(proposals: list, recalled: dict) -> list:
    """Rank proposals so Sniffdog learns which fixes work, on the go, from every verdict.

    The ranking exploits: the best cautious estimate (the Wilson lower bound of "it held") leads. It also explores,
    deterministically and in the open: a fix class with fewer than EXPLORE_TRIALS real tests whose optimistic
    estimate beats the leader's cautious one goes second, labelled as worth testing. It never goes first, so a
    person always sees the proven option on top, and every verdict moves both bounds. SNIFFDOG_EXPLORE=off keeps the
    ranking purely by evidence. Each proposal also says, in one line, why it is where it is."""
    import os

    if not proposals:
        return proposals
    for p in proposals:
        rec = recalled.get(p.contract.fix_class)
        if rec and rec.attempts:
            why = (f"tested {rec.attempts} time{'s' if rec.attempts != 1 else ''} on similar incidents: "
                   f"{rec.confirmed} held" + (f", {rec.refuted} refuted" if rec.refuted else "")
                   + (f", {rec.aborted} made worse" if rec.aborted else ""))
        else:
            why = "not tested on a similar incident yet"
        if why not in p.reasons:
            p.reasons = [why, *p.reasons]
    if os.getenv("SNIFFDOG_EXPLORE", "").strip().lower() in ("off", "0", "no", "false") or len(proposals) < 3:
        return proposals
    leader = proposals[0]
    best = leader.score
    pick = None
    for p in proposals[2:]:  # the current second place stays where it is unless something better is unexplored
        rec = recalled.get(p.contract.fix_class)
        trials = rec.attempts if rec else 0
        upper = rec.upper if rec else 1.0
        if trials < EXPLORE_TRIALS and upper > best and (pick is None or upper > pick[1]):
            pick = (p, upper, trials)
    if pick is None:
        return proposals
    p, upper, trials = pick
    p.reasons = [f"worth testing: with only {trials} test{'s' if trials != 1 else ''} so far it could still beat "
                 "the first choice", *p.reasons]
    rest = [x for x in proposals if x is not p]
    return [rest[0], p, *rest[1:]]


def _ev(kind: str, content: str, **metadata) -> dict:
    return {"type": kind, "content": content, "metadata": metadata}


def _begins(need: float, contract: FixContract) -> list[dict]:
    """The change is in place and works; what follows is waiting, and whoever waits wants to know for how long."""
    return [_ev("watching", f"it runs with the change; watched for {round(need / 60)} minutes, until the trouble would have come back",
                contract_id=contract.id)] if need >= 120 else []


def _not_undone(events: list[dict]) -> str:
    return "; ".join(e["content"] for e in events if e["type"] == "rollback" and not e["metadata"].get("ok"))


class FixHarness(PartRun, YoungPods):
    def __init__(
        self,
        memory: FixMemory,
        proposers: list[Proposer],
        metrics: MetricSource,
        executor: Executor | None = None,
        *,
        policy: Policy | None = None,
        autonomy: AutonomyPolicy | None = None,
        namespace: str = "default",
        poll_interval: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        wall: Callable[[], float] = time.time,
        checkpoint_path: str | None = None,
        runbooks: list[dict] | None = None,
        causal: CausalConfig | None = CausalConfig(),
    ) -> None:
        self.runbooks = runbooks or []  # catalogue shown to the model as context
        self.causal = causal  # None: before/after verification only
        self.hooks: list[HarnessHook] = []  # lifecycle side-effects, e.g. gitops.GitOpsHook
        self.health_abort = True  # undo at once when a change breaks pods that were not broken before
        # An add-on's planning hints: planning_hints(signature, {namespace, deployment, version}) returns
        # (sentences for the model, {fix class not to propose: why}). None: no hints.
        self.advisor: Any | None = None
        self.memory = memory
        self.proposers = proposers
        self.metrics = metrics
        self.executor = executor
        self.policy = policy or Policy()
        self.autonomy = autonomy or AutonomyPolicy()
        self.namespace = namespace
        self.poll_interval = poll_interval
        self._clock = clock
        self._sleep = sleep
        self._wall = wall  # the time of day, which the ages of pods are told by
        self._checkpoint_path = checkpoint_path
        self._subscribers: list[EventSink] = []
        self._stack: AsyncExitStack | None = None
        self._plan_graph = None
        self._fix_graph = None
        self._start_lock: asyncio.Lock | None = None

    # ── lifecycle ────────────────────────────────────────────────────────

    async def start(self) -> None:
        """Open the checkpointer and compile the graphs (idempotent, called lazily)."""
        if self._start_lock is None:  # created lazily so it binds to the running loop
            self._start_lock = asyncio.Lock()
        async with self._start_lock:
            if self._fix_graph is not None:
                return
            stack = AsyncExitStack()
            if self._checkpoint_path and self._checkpoint_path.startswith(("postgres://", "postgresql://")):
                # Several API replicas need a shared store; requires langgraph-checkpoint-postgres.
                if sys.platform == "win32" and isinstance(asyncio.get_running_loop(), getattr(
                        asyncio, "ProactorEventLoop", ())):
                    raise HarnessError(
                        "A postgresql:// checkpoint store cannot run on Windows' default ProactorEventLoop "
                        "(psycopg async limitation). Run the API on Linux/Docker, or use a SQLite path."
                    )
                from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

                saver = await stack.enter_async_context(AsyncPostgresSaver.from_conn_string(self._checkpoint_path))
                await saver.setup()
            elif self._checkpoint_path:
                from pathlib import Path

                from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

                Path(self._checkpoint_path).parent.mkdir(parents=True, exist_ok=True)
                saver = await stack.enter_async_context(AsyncSqliteSaver.from_conn_string(self._checkpoint_path))
            else:
                saver = InMemorySaver()  # not durable: pending approvals and crash recovery need a path
            self._stack = stack
            self._plan_graph = self._build_plan_graph()
            self._fix_graph = self._build_fix_graph(saver)

    async def aclose(self) -> None:
        if self._stack is not None:
            await self._stack.aclose()
        self._stack, self._plan_graph, self._fix_graph = None, None, None
        closer = getattr(self.metrics, "aclose", None)
        if closer:
            await closer()

    # ── events ───────────────────────────────────────────────────────────

    def subscribe(self, sink: EventSink) -> None:
        self._subscribers.append(sink)

    def _dispatch(self, event: dict) -> None:
        event = {**event, "timestamp": datetime.now(timezone.utc).isoformat()}
        for sink in list(self._subscribers):
            try:
                sink(event)
            except Exception:  # a broken subscriber must never break a fix
                logger.exception("harness event sink failed")

    def _emit(self, kind: str, content: str, **metadata) -> None:
        self._dispatch(_ev(kind, content, **metadata))

    async def _stream(self, graph, inputs, config) -> None:
        """Run a graph to completion or breakpoint, forwarding events as nodes finish."""
        async for _mode, chunk in graph.astream(inputs, config, stream_mode=["updates"], durability="sync"):
            for update in (chunk or {}).values():
                for event in (update or {}).get("events", []) if isinstance(update, dict) else []:
                    self._dispatch(event)

    # ══════════════════════════════════════════════════════════════════════
    # plan graph
    # ══════════════════════════════════════════════════════════════════════

    def _build_plan_graph(self):
        g = StateGraph(_PlanState)
        g.add_node("record", self._p_record)
        g.add_node("propose", self._p_propose)
        g.add_node("fence", self._p_fence)
        g.add_node("persist", self._p_persist)
        g.add_edge(START, "record")
        g.add_conditional_edges("record", self._p_fan_out, ["propose", "fence"])
        g.add_edge("propose", "fence")
        g.add_edge("fence", "persist")
        g.add_edge("persist", END)
        return g.compile(name="sniffdog-plan")

    async def _observable(self, entity: str) -> list[str] | None:
        """Metrics with live data for the entity (None = unknown). Sources may list asynchronously."""
        alister = getattr(self.metrics, "alist_metrics", None)
        if alister:
            known = await alister(entity)
        else:
            lister = getattr(self.metrics, "list_metrics", None)
            known = lister(entity) if lister else None
        where = parse_k8s_entity(entity)
        reader = getattr(self.executor, "health", None)
        if known is not None and where and reader and HEALTH not in known and await reader(*where) is not None:
            known = [*known, HEALTH]
        return known

    async def _p_record(self, s: _PlanState) -> dict:
        prediction = s["prediction"]
        incident_id = prediction.get("id") or ""
        if not incident_id:
            raise HarnessError("prediction has no id")
        signature, recurred = self.memory.record_incident(prediction)
        entity_id = prediction.get("entity_id", "")
        recalled = self.memory.recall(signature, exclude_incident=incident_id)
        events = [_ev(
            "recall",
            f"recalled {len(recalled)} fix class(es) from similar incidents"
            if recalled else "no similar incidents with recorded outcomes",
            incident_id=incident_id, fix_classes=[r.fix_class for r in recalled],
        )]
        notes: list[str] = []
        if recurred:
            note = f"{len(recurred)} earlier fix(es) did not hold: this incident recurred on the same workload"
            notes.append(note)
            events.insert(0, _ev("recurrence", note, incident_id=incident_id, attempts=recurred))
        ctx = ProposalContext(
            prediction=prediction,
            signature=signature,
            recalled=recalled,
            incident_id=incident_id,
            entity_id=entity_id,
            namespace=incident_namespace(prediction, self.namespace),
            deployment=deployment_name(prediction),
            observable_metrics=await self._observable(entity_id),
            memory=self.memory,
            runbooks=runbooks_for(self.runbooks, signature.failure_type, (prediction.get("entity_type") or "").lower()),
            recent_logs=sanitize_log_lines(prediction.get("recent_logs")),
        )
        ctx.hints, held_back = await self._hints(ctx)
        if ctx.hints:
            events.append(_ev("hints", f"{len(ctx.hints)} planning hint(s)", incident_id=incident_id, hints=ctx.hints))
        return {"ctx": ctx, "recurred": recurred, "notes": notes, "events": events, "held_back": held_back}

    async def _hints(self, ctx: ProposalContext) -> tuple[list[str], dict[str, str]]:
        if self.advisor is None:
            return [], {}
        try:
            hints, held_back = self.advisor.planning_hints(ctx.signature, {
                "namespace": ctx.namespace, "deployment": ctx.deployment,
                "version": await self._workload_version(ctx.namespace, ctx.deployment)})
            return [str(h) for h in hints], {str(k): str(v) for k, v in held_back.items()}
        except Exception:  # noqa: BLE001 - an add-on's fault must never stop a plan
            logger.exception("planning hints failed for %s", ctx.incident_id)
            return [], {}

    def _p_fan_out(self, s: _PlanState):
        if not self.proposers:
            return "fence"
        return [Send("propose", {"idx": i, "ctx": s["ctx"]}) for i in range(len(self.proposers))]

    async def _p_propose(self, payload: dict) -> dict:
        proposer = self.proposers[payload["idx"]]
        try:
            return {"candidates": await proposer.propose(payload["ctx"])}
        except Exception as exc:
            logger.warning("proposer %s failed: %s", proposer.name, exc)
            return {"notes": [f"{proposer.name} proposer failed: {error_words(exc)}"]}

    async def _p_fence(self, s: _PlanState) -> dict:
        ctx: ProposalContext = s["ctx"]
        by_class = {r.fix_class: r for r in ctx.recalled}
        kept: dict[str, Proposal] = {}
        blocked: list[dict] = []
        suppressed: list[dict] = []
        cache: dict[str, list[str] | None] = {ctx.entity_id: ctx.observable_metrics}

        for pr in s.get("candidates", []):
            c = pr.contract
            refused = await self._prepare_actions(c)
            problems = self.policy.violations(c, allowed_targets={ctx.deployment}) + refused
            for ent, metric in c.observed_metrics():
                if metric == HEALTH and hasattr(self.executor, "health"):
                    continue  # read from the workload itself, when it runs
                if ent not in cache:
                    cache[ent] = await self._observable(ent)
                known = cache[ent]
                if known is not None and metric not in known:
                    problems.append(f"metric '{metric}' is not observed for '{ent}': fix would be unverifiable")
            if problems:
                blocked.append({"contract": c.model_dump(mode="json"), "reasons": problems})
                continue
            rec = by_class.get(c.fix_class)
            if rec and rec.suppressed:
                suppressed.append({
                    "fix_class": c.fix_class,
                    "reason": f"tried {rec.attempts}x on similar incidents and never confirmed "
                              f"({rec.refuted} refuted, {rec.aborted} aborted)",
                })
                continue
            held_back = (s.get("held_back") or {}).get(c.fix_class)
            if held_back:
                suppressed.append({"fix_class": c.fix_class, "reason": held_back})
                continue
            pr.score = self._blend(pr, rec)
            other = kept.get(c.fix_class)
            if other is None:
                kept[c.fix_class] = pr
                continue
            # Same fix class from two sources: keep one, prefer the memory-proven contract, merge the why.
            winner, loser = (pr, other) if pr.score > other.score else (other, pr)
            if loser.contract.source == "memory" and winner.contract.source != "memory":
                winner, loser = loser, winner
            winner.score = max(winner.score, loser.score)
            winner.reasons = winner.reasons + [r for r in loser.reasons if r not in winner.reasons]
            kept[c.fix_class] = winner
        return {"kept": list(kept.values()), "blocked": blocked, "suppressed": suppressed}

    async def _prepare_actions(self, contract: FixContract) -> list[str]:
        """Let the executor pin each change to what is in the cluster now (which revision, what it does); what it
        cannot do safely is why the proposal is blocked."""
        prepare = getattr(self.executor, "prepare_action", None)
        if prepare is None:
            return []
        problems = []
        for i, a in enumerate(contract.actions):
            if a.kind not in AUTOMATABLE_KINDS:
                continue
            try:
                contract.actions[i] = await prepare(a)
            except Exception as exc:  # noqa: BLE001 - not safe to do is a reason, never a crash
                problems.append(f"{a.kind.value}: {error_words(exc)}")
        return problems

    async def _p_persist(self, s: _PlanState) -> dict:
        ctx: ProposalContext = s["ctx"]
        proposals = learn_order(sorted(s.get("kept", []), key=lambda p: p.score, reverse=True),
                                {r.fix_class: r for r in ctx.recalled})
        # Keep the exact prompt a model would have seen, so real outcomes can later be exported
        # as faithful training examples.
        from .model import ModelRequest, build_user_message

        context = build_user_message(ModelRequest(
            prediction=ctx.prediction, namespace=ctx.namespace, deployment=ctx.deployment,
            observable_metrics=ctx.observable_metrics or [], memory=[r.to_dict() for r in ctx.recalled],
            runbooks=ctx.runbooks, recent_logs=ctx.recent_logs, hints=ctx.hints,
        ))
        for pr in proposals:
            pr.backtest = self.memory.backtest(ctx.signature, pr.contract.fix_class)
            pr.autonomy = self.autonomy.decide(pr.contract, self.memory.class_stats(pr.contract.fix_class))
            self.memory.add_proposed(pr.contract)
            self.memory.annotate(pr.contract.id, "plan_context", context)
        plan = Plan(
            ctx.incident_id, ctx.signature, ctx.recalled, proposals,
            s.get("suppressed", []), s.get("blocked", []), s.get("notes", []), s.get("recurred", []),
            ctx.hints,
        )
        event = _ev(
            "plan",
            f"{len(proposals)} proposal(s), {len(plan.blocked)} blocked, {len(plan.suppressed)} suppressed",
            incident_id=ctx.incident_id, contracts=[p.contract.id for p in proposals],
        )
        return {"plan": plan, "events": [event]}

    @staticmethod
    def _blend(pr: Proposal, rec: RecalledFix | None) -> float:
        """Prior from the proposer, pulled toward empirical evidence as it accumulates."""
        if pr.contract.source == "memory" or rec is None or rec.attempts == 0:
            return pr.score
        if rec.attempts >= 3:
            return rec.score
        return round(0.5 * pr.score + 0.5 * rec.score, 4)

    async def plan(self, prediction: dict) -> Plan:
        await self.start()
        if not prediction.get("id"):
            raise HarnessError("prediction has no id")
        result: dict[str, Any] = {}
        async for _mode, chunk in self._plan_graph.astream(
            {"prediction": prediction}, stream_mode=["updates"]
        ):
            for update in (chunk or {}).values():
                if not isinstance(update, dict):
                    continue
                for event in update.get("events", []):
                    self._dispatch(event)
                if "plan" in update:
                    result["plan"] = update["plan"]
        return result["plan"]

    # ══════════════════════════════════════════════════════════════════════
    # fix graph
    # ══════════════════════════════════════════════════════════════════════

    def _build_fix_graph(self, saver):
        g = StateGraph(_FixState)
        for name, fn in [
            ("load", self._f_load), ("prepare", self._f_prepare), (AWAITING, self._f_await),
            ("baseline", self._f_baseline), ("apply", self._f_apply), ("observe", self._f_observe),
            ("wait", self._f_wait), ("rollback", self._f_rollback), ("finish", self._f_finish),
            ("canary_start", self._f_canary_start), ("canary_observe", self._f_canary_observe),
            ("canary_wait", self._f_wait), ("canary_end", self._f_canary_end),
            ("resolve", self._f_resolve), ("resolve_wait", self._f_wait),
        ]:
            g.add_node(name, fn)
        g.add_edge(START, "load")
        g.add_conditional_edges("load", lambda s: "finish" if s.get("outcome") else "prepare", ["finish", "prepare"])
        g.add_conditional_edges("prepare", self._r_after_prepare, ["finish", AWAITING, "canary_start", "baseline"])
        g.add_conditional_edges(AWAITING, self._r_after_decision, ["finish", AWAITING, "canary_start", "baseline"])
        g.add_conditional_edges("canary_start", lambda s: "canary_observe" if s.get("arms") else "finish",
                                ["canary_observe", "finish"])
        g.add_conditional_edges("canary_observe", lambda s: "canary_end" if s.get("canary_verdict") else "canary_wait",
                                ["canary_end", "canary_wait"])
        g.add_edge("canary_wait", "canary_observe")
        g.add_conditional_edges("canary_end", lambda s: "finish" if s.get("outcome") else "baseline",
                                ["finish", "baseline"])
        g.add_conditional_edges("baseline", lambda s: "finish" if s.get("result") else "apply", ["finish", "apply"])
        g.add_conditional_edges("apply", self._r_after_apply, ["finish", "rollback", "observe"])
        g.add_conditional_edges("observe", self._r_after_observe, ["wait", "rollback", "resolve", "finish"])
        g.add_conditional_edges("resolve", lambda s: "finish" if s.get("resolved") else "resolve_wait",
                                ["resolve_wait", "finish"])
        g.add_edge("resolve_wait", "resolve")
        g.add_edge("wait", "observe")
        g.add_edge("rollback", "finish")
        g.add_edge("finish", END)
        # The breakpoint is the human gate: state is checkpointed, then the run pauses until
        # `decide()` injects the decision with aupdate_state(as_node=...).
        return g.compile(checkpointer=saver, interrupt_before=[AWAITING], name="sniffdog-fix")

    # routing ----------------------------------------------------------------

    @staticmethod
    def _go(s: _FixState) -> str:
        """First step once a contract may run: the causal canary when one applies, else before/after."""
        return "canary_start" if s.get("design") else "baseline"

    @classmethod
    def _r_after_prepare(cls, s: _FixState) -> str:
        if s.get("outcome") or s.get("result"):
            return "finish"
        return AWAITING if s.get("needs_human") and not s.get("approved_by") else cls._go(s)

    @classmethod
    def _r_after_decision(cls, s: _FixState) -> str:
        if s.get("rejected"):
            return "finish"
        return cls._go(s) if s.get("approved_by") else AWAITING  # resumed without a decision: pause again

    @staticmethod
    def _r_after_apply(s: _FixState) -> str:
        if s.get("result"):  # claim lost: nothing was applied by this run, nothing to roll back
            return "finish"
        return "rollback" if s.get("outcome") else "observe"

    @staticmethod
    def _r_after_observe(s: _FixState) -> str:
        if not s.get("outcome"):
            return "wait"
        if s["outcome"] != Outcome.CONFIRMED.value:
            return "finish" if s.get("kept") else "rollback"
        return "resolve" if s.get("watch_next") else "finish"

    # nodes ------------------------------------------------------------------

    async def _f_load(self, s: _FixState) -> dict:
        att = self.memory.get_attempt(s["contract_id"])
        if att is None:
            raise NotRunnable(f"unknown contract {s['contract_id']}")
        contract = att.contract
        evidence = Evidence.SIMULATED if self.executor.simulated else Evidence.CANARY  # type: ignore[union-attr]
        prediction = self.memory.get_prediction(contract.incident_id)
        allowed = {deployment_name(prediction)} if prediction else None
        problems = self.policy.violations(contract, allowed_targets=allowed)
        if contract.needs_human_step:
            problems.append("contains a manual step the harness will not execute")
        update: dict = {"contract": contract.model_dump(mode="json"), "evidence": evidence.value}
        if problems:
            update.update(outcome=Outcome.BLOCKED.value, detail="; ".join(problems))
        return update

    async def _f_prepare(self, s: _FixState) -> dict:
        """Read-only: snapshot targets, server-side dry-run, decide whether a human is needed."""
        contract = FixContract.model_validate(s["contract"])
        ex = self.executor
        held = s.get("held") or {}  # a part of the pods has the change already: what it was before is known
        snapshots: dict[str, dict] = dict(held.get("snapshots") or {})
        events: list[dict] = []
        if s.get("force_before_after") and not held and (why := await self._wont_stick(contract)):
            return {"outcome": Outcome.BLOCKED.value, "detail": f"{why}. Nothing was changed."}
        # a fix of ours goes onto the workload itself once its copies have proven it: say now if it can't stay there. (Another
        # agent's goes into Git by a pull request, wherever its copies ran.)
        if contract.source != "agent" and not held and not s.get("dry_run_only") and (why := await self._git_puts_it_back(contract)):
            return {"outcome": Outcome.BLOCKED.value, "detail": f"{why}. Nothing was changed."}
        for i, a in enumerate(contract.actions):
            if a.kind not in AUTOMATABLE_KINDS or str(i) in snapshots:
                continue
            try:
                snapshots[str(i)] = await ex.snapshot(a)  # type: ignore[union-attr]
            except Exception as exc:
                return {"result": "held", "detail": f"cannot snapshot target: {error_words(exc)}"}
        for i, snap in snapshots.items():
            a = contract.actions[int(i)]
            res = await ex.dry_run(a, snap)  # type: ignore[union-attr]
            events.append(_ev("dry_run", res.detail, contract_id=contract.id, ok=res.ok, action=a.kind.value))
            if not res.ok:
                if s.get("dry_run_only"):
                    return {"result": "dry_run", "detail": f"dry-run failed: {res.detail}", "events": events}
                if no_right(res.detail):  # somebody else may have it, or this account tomorrow
                    return {"result": "held", "events": events, "decision_reasons": [NOT_NOW], "detail": f"{res.detail}. Nothing was started"}
                return {"outcome": Outcome.FAILED_TO_APPLY.value, "detail": f"dry-run failed: {res.detail}",
                        "events": events}
        # The undo path is verified *before* acting: an unverifiable rollback means no change.
        for i, snap in snapshots.items():
            a = contract.actions[int(i)]
            undo = await ex.dry_run_rollback(a, snap)  # type: ignore[union-attr]
            events.append(_ev("dry_run_rollback", undo.detail, contract_id=contract.id, ok=undo.ok,
                              action=a.kind.value))
            if not undo.ok:
                return {"result": "held", "detail": f"undo path not verifiable: {undo.detail}", "events": events}
        health_before = None
        if any(e.metric == HEALTH for e in contract.expectations):
            health_before, why = await self._judgeable_by_health(contract, snapshots)
            if why:
                return {"result": "held", "detail": why, "events": events}
        if s.get("force_before_after"):
            design, note = None, "verification: before/after (opted in: this test changes production)"
        else:
            try:
                design, note = await self._choose_design(contract, snapshots, s.get("copies"))
            except (WontStick, NoCopies) as exc:
                refused = isinstance(exc, NoCopies)
                why = f"the test copies were refused: {exc}" if refused else str(exc)
                if s.get("dry_run_only"):  # asking uses nothing up
                    return {"result": "dry_run", "detail": f"dry-run failed: {why}", "events": events}
                if refused:  # that may be different tomorrow, or for somebody else
                    return {"result": "held", "events": events, "decision_reasons": [NOT_NOW], "detail": f"{why}. Nothing was started"}
                return {"outcome": Outcome.BLOCKED.value, "events": events, "detail": f"{why}. Nothing was changed."}
        if not s.get("dry_run_only") and not s.get("force_before_after") and (more := self._more_than_told(contract, design, note)):
            return {"result": "held", "events": events, "detail": more}
        if s.get("on_part") and design != PART and not s.get("dry_run_only"):
            return {"outcome": Outcome.BLOCKED.value, "events": events, "detail": (
                "this can't be tried on a part of its pods any more: "
                f"{note.removeprefix('verification: ').removeprefix('before/after (').removesuffix(')')}. Nothing was changed.")}
        if design is not None and contract.health_only and health_before is not None:
            why = copy_cannot_show(health_before, restart=any(a.kind is ActionKind.RESTART_DEPLOYMENT
                                                              for a in contract.actions))
            if why:
                design, note = None, f"verification: before/after ({why})"
        events.append(_ev("verification", note, contract_id=contract.id, design=design))
        if contract.source == "agent" and (design is None or design == PART and not s.get("on_part")) \
                and not s.get("force_before_after") and not s.get("dry_run_only"):
            # another agent's fix changes production only when a person was told that it does
            return {"outcome": Outcome.BLOCKED.value, "events": events,
                    "detail": "can't test this safely on a copy: "
                              f"{note.removeprefix('verification: before/after (').removesuffix(')')}. "
                              "Production was not touched."}
        if s.get("dry_run_only"):
            return {"result": "dry_run", "detail": f"dry-run passed (change and rollback); {note}; nothing applied",
                    "snapshots": snapshots, "events": events}

        update: dict = {"snapshots": snapshots, "events": events, "design": design,
                        "case": await self._case(contract, snapshots, health_before)}
        if design == PART:
            update["part"] = await self.plan_part(contract)
        elif design is not None:
            update["copies"] = await self.plan_copies(contract)
        if health_before is not None:
            update["health_before"] = health_before
        if not s.get("approved_by"):
            decision = self.autonomy.decide(contract, self.memory.class_stats(contract.fix_class))
            # another agent's fix always needs a person, and so does every kind of change added since autonomy was; and whatever
            # the fix: without a person only a test on copies may start, never a change to the workload's own pods
            on_copies = design not in (None, PART)
            if decision.earned and on_copies and contract.source != "agent" and all(
                    a.self_approvable for a in contract.actions):
                update["approved_by"] = "autonomy:canary_auto"
            else:
                reasons = decision.reasons if on_copies or not decision.earned else [
                    "it changes the workload itself, and without a person only a test on copies may start"]
                update.update(needs_human=True, decision_reasons=reasons)
                self.memory.annotate(contract.id, "awaiting_approval", reasons)  # visible to the tracker
                events.append(_ev(
                    "awaiting_approval",
                    f"{contract.summary()} - awaiting human approval ({'; '.join(reasons)})",
                    contract_id=contract.id, incident_id=contract.incident_id, fix_class=contract.fix_class,
                ))
        return update

    # ── under which names the app's requests are counted ─────────────────

    async def read_from(self, contract: FixContract) -> dict:
        """How this fix's metrics are read: ``{metric: {"from": the name, "query": ...}}`` for those whose names depend on the app.
        Chosen once, on the workload as it runs, and kept with the fix: what is approved is what is measured."""
        ask = getattr(self.metrics, "reading", None)
        if ask is None:
            return {}
        known = self.memory.get_attempt(contract.id)
        if kept := ((known.detail or {}).get("read_from") if known else None):
            return kept
        found = await ask(contract.entity_id, [e.metric for e in contract.expectations] + [a.metric for a in contract.abort_if])
        if found and known is not None:
            self.memory.annotate(contract.id, "read_from", found)
        return found

    async def _read_alike(self, contract: FixContract, arms: dict | None = None, *, starting: bool = False) -> dict:
        """Both sides of a test, and the workload itself, are read the same way from here on, and from the place where the test began."""
        chosen = await self.read_from(contract)
        at, began = getattr(self.metrics, "at", ""), "" if starting else self._began_at(contract)
        if at and not began:
            self.memory.annotate(contract.id, "metrics_at", at)
        if pin := getattr(self.metrics, "read_alike", None):
            pin(self._sides(contract, arms), chosen, **({"began_at": began} if began else {}))
        return chosen

    def _began_at(self, contract: FixContract) -> str:
        """Where the numbers of this test come from; "" before it began."""
        known = self.memory.get_attempt(contract.id)
        return ((known.detail or {}).get("metrics_at") or "") if known else ""

    def _moved(self, contract: FixContract) -> str:
        """Why a test has no numbers any more: they come from somewhere else than when it began. "" when they do not."""
        at, began = getattr(self.metrics, "at", ""), self._began_at(contract)
        return f"the metrics came from {began} when the test began, and come from {at} now: the two are not compared" if at and began and at != began else ""

    @staticmethod
    def _sides(contract: FixContract, arms: dict | None) -> list[str]:
        copies = [arms[side]["entity"] for side in ("treatment", "control")] if arms and arms.get("design") != PART else []
        return [contract.entity_id, *copies]

    async def plan_copies(self, contract: FixContract) -> dict:
        """How many copies a side this claim needs, from how far apart the service's own pods have been.

        Decided before anyone approves (the copies take a share of live traffic) and kept with the fix, so what runs is
        what was approved. {"copies", "running", "share": the changed copies' part of the traffic, "spread": {metric:}}"""
        known = self.memory.get_attempt(contract.id)
        if kept := ((known.detail or {}).get("copies") if known else None):
            return kept
        cfg = self.causal or CausalConfig()
        source = next((a for a in contract.actions if a.kind in AUTOMATABLE_KINDS), None)
        running = 1
        if source is not None and hasattr(self.executor, "running"):
            running = await self.executor.running(source.namespace, source.target)  # type: ignore[union-attr]
        spread: dict[str, dict] = {}
        wanted = cfg.replicas or int((known.detail or {}).get("copies_wanted") or 0 if known else 0)  # a person asked for that many
        copies = max(wanted, 1)
        aged = choose_design(contract) == FRESH_VS_AGED  # the unchanged side is the pods already running: no copies of its own
        most = max(1, 2 * running // 3) if aged else MAX_COPIES  # so that the changed copies never take more than 40%
        learn = getattr(self.metrics, "known_spread", None)
        claims = [e for e in contract.expectations if e.metric != HEALTH]
        if learn is not None and claims and not contract.health_only and source is not None and self.executor is not None:
            entity, needed = self.executor.arm_entity(source.namespace, source.target), []  # type: ignore[union-attr]
            for e in claims:
                known = None  # only readable as a whole (or not at all just now): held to a typical service's pods
                if await self.metrics.read_pods(entity, e.metric):  # type: ignore[attr-defined]
                    known = await learn(entity, e.metric, warmup=cfg.warmup_seconds + 30.0,
                                        window=float(e.within_seconds + e.sustain_seconds))
                if known is not None:
                    spread[e.metric] = known.to_dict()
                needed.append(copies_needed(known, predicted_effect(e.comparator, e.value) or 0.15, running,
                                            metric=e.metric, alpha=cfg.alpha * (1 - cfg.trend_share), most=most))
            if needed and not wanted:
                copies = max(needed)
        fits, narrow = await self._room(contract) if copies > 1 else (None, "")
        if fits is None or fits >= copies:
            narrow = ""
        else:
            copies = max(fits, 1)
        plan = {"copies": copies, "running": running, "share": round(copies / (running + (1 if aged else 2) * copies), 3),
                "spread": spread, **({"against": "running"} if aged else {}), **({"narrow": narrow} if narrow else {})}
        self.memory.annotate(contract.id, "copies", plan)
        return plan

    async def _choose_design(self, contract: FixContract, snapshots: dict,
                             copies: dict | None = None) -> tuple[str | None, str]:
        """(design, human-readable note). Falls back to before/after, saying why, whenever a controlled
        canary cannot be run or measured; it never silently claims more evidence than it has."""
        ex = self.executor
        if self.causal is None or not hasattr(ex, "create_arms") or not hasattr(ex, "clone_blockers"):
            return None, "verification: before/after (causal canary disabled or unsupported by the executor)"
        design = choose_design(contract)
        if design is None and not contract.copy_testable:
            return None, "verification: before/after (this kind of change can't be tested on a copy)"
        if design is None:
            return None, ("verification: before/after (a capacity change alters every pod's load, so it cannot "
                          "be split between treatment and control)")
        if any(e.entity_id not in (None, contract.entity_id) for e in contract.expectations):
            return None, "verification: before/after (an expectation is on another workload; arms cannot isolate it)"
        source = next(a for a in contract.actions if a.kind in AUTOMATABLE_KINDS)
        probe = ex.arm_entity(source.namespace, source.target)  # type: ignore[union-attr]
        for e in contract.expectations:
            if e.metric != HEALTH and await self.metrics.read(probe, e.metric) is None:
                return None, (f"verification: before/after (no per-workload telemetry for '{e.metric}' on {probe}; "
                              "a causal canary needs per-arm metrics, e.g. SNIFFDOG_PROMETHEUS_URL)")
        blockers = await ex.clone_blockers(source.namespace, source.target)  # type: ignore[union-attr]
        if blockers:
            return await self._on_its_own_pods(
                contract, f"not safe to clone {kinds.where(source.namespace, source.target)}: {'; '.join(blockers)}")
        plan = copies or await self.plan_copies(contract)
        check = await ex.dry_run_arms(contract, snapshots, design, replicas=plan["copies"])  # type: ignore[union-attr]
        if not check.ok:
            if check.data.get("not_allowed"):  # nor would it let the workload itself have it
                raise WontStick(f"{kinds.where(source.namespace, source.target)} can't have this change: {check.detail}")
            if check.data.get("no_new_pod"):  # then no pod that runs may be taken away either
                raise WontStick(check.detail)
            if not check.data.get("no_room"):  # a right is missing, or a rule is in the way: no reason to change the workload itself
                raise NoCopies(check.detail)
            return await self._on_its_own_pods(contract, check.detail)
        arms = ex.planned_arms(contract, design)  # type: ignore[union-attr]
        many = f", {plan['copies']} copies a side" if plan["copies"] > 1 else ""
        return design, (f"verification: causal canary ({design}): {arms['treatment']['name']} (treatment) vs "
                        f"{arms['control']['name']} (control), same traffic{many}; original untouched until proven")

    def _more_than_told(self, contract: FixContract, design: str | None, note: str) -> str:
        """What a person approved is the most that may happen: why this run would go further than what they were told; "" when it
        does not. (``production_lines`` writes down what it told them.)"""
        att = self.memory.get_attempt(contract.id)
        told = ((att.detail or {}) if att else {}).get("told")
        reach = {PART: 1, WHOLE: 2}
        if not told or not contract.copy_testable or reach.get(design or WHOLE, 0) <= reach.get(told, 0):
            return ""
        why = note.removeprefix("verification: ").removeprefix("before/after (").removesuffix(")")
        return (f"what was approved is a test on {'some of its own pods' if told == PART else 'copies'}, and that can't be done any more: {why}. "
                "Nothing was changed. Approve it again to see what it would change now")

    async def _on_its_own_pods(self, contract: FixContract, why: str) -> tuple[str | None, str]:
        """(design, note) where there can be no copies: some of the workload's own pods first, or a check before and after."""
        if not self.can_do_parts():
            return None, f"verification: before/after ({why})"
        part = await self.plan_part(contract)
        if "refused" in part:
            raise WontStick(part["refused"])
        if "why_not" in part:
            return None, f"verification: before/after ({why}; {part['why_not']})"
        return PART, (f"verification: {part['size']} of its own {part['of']} pods first, next to {part['beside']} restarted "
                      f"as they are ({why})")

    async def _snapshots(self, contract: FixContract) -> dict[str, dict]:
        """What each action would change, as it is now."""
        return {str(i): await self.executor.snapshot(a) for i, a in enumerate(contract.actions)  # type: ignore[union-attr]
                if a.kind in AUTOMATABLE_KINDS}

    async def let_in(self, contract: FixContract) -> LetIn | None:
        """What the cluster says to copies with this change, asked before a person is. None: it can't be asked here (an account
        that may only read, or a change that no copy can test), and then it shows when the test starts."""
        ex, design = self.executor, choose_design(contract)
        if design is None or not hasattr(ex, "let_in"):
            return None
        try:
            snapshots = await self._snapshots(contract)
            said = await ex.let_in(contract, snapshots, design)  # type: ignore[union-attr]
        except Exception as exc:  # noqa: BLE001
            logger.info("could not ask the cluster about copies for %s: %s", contract.id, error_words(exc))
            return None
        fits, narrow = await self._room(contract) if said.ok else (None, "")
        return LetIn(False, f"there is no room for copies: {narrow}", room=False) if fits == 0 else said

    async def _room(self, contract: FixContract) -> tuple[int | None, str]:
        """How many copies a side the quotas of the namespace leave room for, and what is narrow there. None: no limit is known."""
        ask, design = getattr(self.executor, "room_for_copies", None), choose_design(contract)
        if ask is None or design is None:
            return None, ""
        try:
            return await ask(contract, await self._snapshots(contract), design)
        except Exception as exc:  # noqa: BLE001 - the copies that don't fit say so themselves
            logger.info("could not tell how much room there is for %s: %s", contract.id, error_words(exc))
            return None, ""

    def can_do_parts(self) -> bool:
        """Whether a change could go to a part of a workload's own pods first here."""
        return self.causal is not None and hasattr(self.executor, "plan_part") and hasattr(self.metrics, "read_levels")

    async def _git_puts_it_back(self, contract: FixContract) -> str | None:
        """Why what keeps the cluster like Git would undo this change, or None."""
        for hook in self.hooks:
            if (ask := getattr(hook, "refuses", None)) is not None and (why := await ask(contract)):
                return why
        return None

    async def _wont_stick(self, contract: FixContract) -> str | None:
        """Why a change to the workload itself would not last or not reach its pods, or None."""
        count, scale = getattr(self.executor, "scaled_by", None), next((a for a in contract.actions if a.kind is ActionKind.SCALE_DEPLOYMENT), None)
        if count is not None and scale is not None and (why := await count(scale)):
            return why
        if why := await self._git_puts_it_back(contract):
            return why
        changed = next((a for a in contract.actions if a.kind in AUTOMATABLE_KINDS and a.object_patch is None
                        and a.kind is not ActionKind.SCALE_DEPLOYMENT), None)
        if changed is None or not hasattr(self.executor, "stands_alone"):
            return None
        return await self.stands_alone(changed.namespace, changed.target)

    # ── Kubernetes health ────────────────────────────────────────────────

    async def _health(self, contract: FixContract, restarts_before: dict | None = None):
        """The health of the workload the contract changes; None when the executor cannot read it."""
        reader = getattr(self.executor, "health", None)
        action = next((a for a in contract.actions if a.kind in AUTOMATABLE_KINDS), None)
        if reader is None or action is None:
            return None
        service = next((a.service.name for a in contract.actions if a.service is not None), None)
        return await reader(action.namespace, action.target, service=service, restarts_before=restarts_before)

    async def _case(self, contract: FixContract, snapshots: dict, health: dict | None) -> dict:
        """The case in fixed words, as it is right before the test. It decides nothing, so it never costs a test."""
        try:
            now = None if health is not None else await self._health(contract)
            attempt = self.memory.get_attempt(contract.id)
            said = ((attempt.detail if attempt else None) or {}).get("reason") or ""
            return cases.describe(contract, snapshots, health or (now.to_dict() if now else None), said)
        except Exception as exc:  # noqa: BLE001
            logger.debug("no case for %s: %s", contract.id, exc)
            return {}

    async def _judgeable_by_health(self, contract: FixContract, snapshots: dict) -> tuple[dict | None, str]:
        """(health today, why health cannot judge this change). Health proves nothing where nothing is visibly wrong,
        or where the change would switch off what is being looked at."""
        for i, snap in snapshots.items():
            off = getattr(self.executor, "switches_off", lambda a, b: None)(contract.actions[int(i)], snap)
            if off:
                return None, f"health can't judge this change: {off}. Claim a metric instead; nothing was changed"
        now = await self._health(contract)
        if now is None:
            return None, "the workload's health can't be read from Kubernetes, so this can't be judged"
        if not now.problems:
            return None, ("Kubernetes shows nothing wrong with this workload, so its health can't tell whether the "
                          "change fixed anything: claim a metric instead")
        if watch_seconds(now.to_dict(), now) is None:
            return None, ("its containers restart too rarely to watch, so a quiet spell would show nothing. Claim a "
                          "metric instead; nothing was changed")
        if not now.declares_ports and any(a.service is not None and a.service.ports for a in contract.actions):
            return None, ("no container of this workload declares a port, so where the service would now send can't "
                          "be checked; nothing was changed")
        return now.to_dict(), ""

    async def _f_resolve(self, s: _FixState) -> dict:
        try:
            return await self._watch(s)
        except Exception as exc:  # noqa: BLE001 - the change is confirmed: a failed read must not undo or lose that
            logger.warning("could not watch %s after it was confirmed: %s", s.get("contract_id"), exc)
            detail = f"its state could not be checked after the change: {error_words(exc)}"
            return {"resolved": {"resolved": None, "detail": detail},
                    "events": [_ev("not_resolved", detail, contract_id=s.get("contract_id"))]}

    async def _watch(self, s: _FixState) -> dict:
        """A confirmed change is not yet a fixed problem: watch until the original trouble is gone, or say it is not."""
        contract = FixContract.model_validate(s["contract"])
        before, now = s["health_before"], self._clock()

        def said(resolved: bool | None, detail: str) -> dict:
            return {"resolved": {"resolved": resolved, "detail": detail},
                    "events": [_ev("resolved" if resolved else "not_resolved", detail, contract_id=contract.id)]}

        cured = any(e.metric == HEALTH or "restart" in e.metric or "oom" in e.metric for e in contract.expectations)
        if before.get("oom_killed") and not cured and (not before["problems"] or before.get("restart_only")):
            return said(None, "it had run out of memory within the day before, and that comes back only after a while, so the next hours "
                              "have to show that it has stopped")
        if not before["problems"]:
            return said(None, "nothing was visibly wrong in Kubernetes before the change, so it can't show that "
                              "anything is fixed")
        restarts_only = before.get("restart_only")
        if restarts_only and not cured:
            return said(None, f"what Kubernetes showed before were restarts ({'; '.join(before['problems'][:2])}), "
                              "and the change was judged on something else, so it can't show that they stopped")
        if not before.get("declares_ports") and any(a.service is not None and a.service.ports
                                                    for a in contract.actions):
            return said(None, "no container of this workload declares a port, so where the service now sends can't "
                              "be checked")
        started = s.get("resolve_t0") or now
        seen = await self._health(contract, restarts_before=before["restarts"])
        since = s.get("healthy_since")
        if seen is None or seen.problems:
            if now - started >= RESOLVE_TIMEOUT:
                return said(*((None, "its health could not be read after the change") if seen is None else
                              (False, f"still failing: {seen.words()}")))
            return {"resolve_t0": started, "healthy_since": None}
        since = now if since is None else since
        need = watch_seconds(before, seen)
        if need is None:
            return said(None, "its containers restart too rarely to watch, so a quiet spell shows nothing")
        if now - since < need:
            return {"resolve_t0": started, "healthy_since": since, "events": _begins(need, contract) if s.get("healthy_since") is None else []}
        if seen.dangling:
            return said(False, f"the workload is healthy, but {seen.dangling[0]}, so its callers may still be refused")
        if restarts_only and set(seen.restarts) <= set(before["restarts"]):
            return said(None, "no pod was replaced and the only trouble was restarts, so a quiet spell does not show "
                              "they stopped")
        for i, snap in (s.get("snapshots") or {}).items():
            off = getattr(self.executor, "switches_off", lambda a, b: None)(contract.actions[int(i)], snap)
            if off:
                return said(None, f"{off}, so Kubernetes health says nothing about whether it works")
        kinds = {a.kind for a in contract.actions if a.kind in AUTOMATABLE_KINDS}
        if kinds == {ActionKind.RESTART_DEPLOYMENT}:
            return said(None, "healthy after the restart, but a restart clears symptoms rather than causes: "
                              "the problem may return")
        errors = await self.metrics.read(contract.entity_id, "error_rate")
        if errors is not None and errors > ERROR_RATE_OK:
            return said(False, f"every pod is ready, but the error rate is still {errors:.3g}%")
        return said(True, f"healthy for {now - since:.0f}s: every pod ready, no new restarts, endpoints present "
                          f"(before: {'; '.join(before['problems'][:3])})")

    async def _f_canary_health(self, s: _FixState, contract: FixContract) -> dict:
        """One poll of a health comparison: the changed copy must be healthy and stay so while the unchanged one,
        given the same time, is not."""
        cfg: CausalConfig = self.causal  # type: ignore[assignment]
        arms, now = s["arms"], self._clock()
        read = self.executor.health  # type: ignore[union-attr]
        ns = arms["namespace"]
        changed = await read(ns, arms["treatment"]["name"], restarts_before={}, with_services=False)
        ready_at = s.get("canary_ready_at")
        if ready_at is None:
            if changed is not None and not changed.problems:
                return {"canary_ready_at": now, "events": [_ev("canary_ready", "the changed copy is healthy",
                                                               contract_id=contract.id)]}
            if now - s["canary_t0"] <= cfg.ready_timeout_seconds:
                return {}
            if changed is None:
                return {"canary_verdict": "inconclusive", "detail": "the copy's health could not be read"}
            ask = getattr(self.executor, "arm_troubles", None)
            why = (await ask(arms)).get("treatment") if ask is not None else None
            if why is not None and not why.own and not fails_the_same_way(changed, s.get("health_before") or {}):
                # no room, no node, no volume, a registry that is down: that says nothing about the change
                return {"canary_verdict": "inconclusive", "detail": f"the copy with the fix did not start: {why.words}"}
            return {"canary_verdict": REFUTED, "detail": (
                f"the copy with the change never became healthy: {why.words if why is not None else changed.words()}")}
        if changed is not None and changed.problems:
            return {"canary_verdict": REFUTED,
                    "detail": f"the copy with the change did not stay healthy: {changed.words()}"}
        broken, harm = await self._arms_harmed(contract, arms, now - ready_at, s.get("harm_since") or {})
        if harm:
            return {"canary_verdict": HARM, "detail": harm}
        before = s.get("health_before") or {}
        control = arms["control"]
        unchanged = await read(ns, control["name"], with_services=False,
                               restarts_before=None if control.get("existing") else {})
        # the unchanged copy has to keep failing the way the workload does: one bad moment proves nothing
        seen = dict(s.get("control_seen") or {"polls": 0, "same": 0, "healthy": False})
        seen["polls"] += 1
        if unchanged is not None and "first" not in seen:  # a fresh copy has no deaths from before the test
            seen["first"] = dict(unchanged.restarts) if control.get("existing") else {}
        same = unchanged is not None and fails_the_same_way(unchanged, before)
        seen["same"] += bool(same)
        seen["healthy"] = seen["healthy"] or (unchanged is not None and not unchanged.problems)
        soak = watch_seconds(before, changed)
        if soak is None:
            return {"canary_verdict": "inconclusive",
                    "detail": "the containers restart too rarely to watch, so this test cannot show anything"}
        if broken or now - ready_at < max(cfg.health_soak_seconds, soak):
            return {"control_seen": seen, "harm_since": broken}
        if changed is None or unchanged is None:
            return {"canary_verdict": "inconclusive", "detail": "a copy's health could not be read"}
        if judged_by_deaths(before):
            if deaths(unchanged, before, seen.get("first") or {}) < DEATHS_ON_COPY:
                return {"canary_verdict": "inconclusive", "detail": (
                    "the unchanged copy did not keep dying the way the workload does, so this test cannot show the "
                    "change made the difference")}
        elif seen["healthy"]:
            return {"canary_verdict": "inconclusive", "detail": (
                "the unchanged copy was healthy too, so this test cannot show the change made the difference")}
        elif not same or seen["same"] * 2 < seen["polls"]:
            return {"canary_verdict": "inconclusive", "detail": (
                "the unchanged copy did not keep failing the way the workload does, so this test cannot show the "
                "change made the difference")}
        return {"canary_verdict": CONFIRMED, "detail": (
            f"copy test on Kubernetes health: the copy with the change stayed healthy for {now - ready_at:.0f}s; "
            f"the unchanged copy did not ({unchanged.words()})")}

    async def _arms_harmed(self, contract: FixContract, arms: dict, serving: float,
                           since: dict) -> tuple[dict, str | None]:
        """The do-no-harm metrics, where they exist: is the changed copy clearly worse than the unchanged one?"""
        live = [ab for ab in contract.abort_if if serving >= ab.grace_seconds]
        if not live:
            return {}, None
        metrics = list(dict.fromkeys(ab.metric for ab in live))
        changed = {m: await self.metrics.read(arms["treatment"]["entity"], m) for m in metrics}
        unchanged = {m: await self.metrics.read(arms["control"]["entity"], m) for m in metrics}
        return lasting_harm(contract.model_copy(update={"abort_if": live}), since, changed, unchanged,
                            self._clock())

    async def _f_canary_start(self, s: _FixState) -> dict:
        contract = FixContract.model_validate(s["contract"])
        approved_by = s.get("approved_by")
        if not self.memory.claim(contract.id, approved_by):
            return {"result": "held", "detail": "another run already claimed this contract; nothing applied"}
        events = [_ev("approved", f"{contract.summary()} (approved by {approved_by}); starting causal canary",
                      contract_id=contract.id, fix_class=contract.fix_class, incident_id=contract.incident_id)]
        if s["design"] == PART:
            return await self._start_part(s, contract, events)
        try:
            cfg: CausalConfig = self.causal  # type: ignore[assignment]
            arms = await self.executor.create_arms(  # type: ignore[union-attr]
                contract, s["snapshots"], s["design"], replicas=(s.get("copies") or {}).get("copies") or 1,
                lifetime=cfg.ready_timeout_seconds + cfg.warmup_seconds + CLEANUP_GRACE + max(
                    (e.within_seconds + e.sustain_seconds for e in contract.expectations), default=0))
        except Exception as exc:
            cleanup, left = await self._remove_copies(self.executor.planned_arms(contract, s["design"]), contract.id)  # type: ignore[union-attr]
            return {"claimed": True, "outcome": Outcome.FAILED_TO_APPLY.value, "arms_deleted": True,
                    "detail": f"could not create canary arms: {error_words(exc)}{left and f'. {left}'}", "rollbacks": cleanup,
                    "events": events}
        events.append(_ev("canary_started", f"causal canary: {arms['treatment']['name']} vs {arms['control']['name']}",
                          contract_id=contract.id, design=s["design"], arms=arms))
        return {"claimed": True, "arms": arms, "canary_t0": self._clock(), "canary_ready_at": None,
                "control_seen": None,
                "series": {str(i): new_series() for i in range(len(contract.expectations))},
                "pods": {str(i): new_pods() for i in range(len(contract.expectations))}, "events": events}

    async def _remove_copies(self, arms: dict, contract_id: str) -> tuple[list[str], str]:
        """(what was done, a sentence about copies that are still there, "" for none). Those are kept in mind with the fix, and the
        next command on this machine that reaches the cluster tries again."""
        done, left = [], []
        for wait in (0.0, 2.0):  # a connection that broke may be back in a moment
            if wait:
                await self._sleep(wait)
            said = await self.executor.delete_arms(arms)  # type: ignore[union-attr]
            left = [line for line in said if line.startswith("could not")]
            done += [line for line in said if line not in left]
            if not left:
                self._still_there(contract_id, None)
                return done, ""
        ns, names = arms["namespace"], [a["name"] for a in (arms["treatment"], arms["control"]) if not a.get("existing")]
        self._still_there(contract_id, {k: arms[k] for k in ("namespace", "source", "treatment", "control", "timer") if arms.get(k)})
        by_itself = "The cluster removes them itself when their time is up" if arms.get("timer") else (
            f"Remove them with: kubectl -n {ns} delete deployment {' '.join(names)}")
        return [*done, *left], f"The test copies are still there ({left[0].partition(': ')[2] or left[0]}). {by_itself}"

    def _still_there(self, contract_id: str, arms: dict | None) -> None:
        att = self.memory.get_attempt(contract_id)
        if att is not None and (att.detail or {}).get("copies_left") != arms:
            self.memory.annotate(contract_id, "copies_left", arms)

    async def _started_apart(self, arms: dict) -> float:
        """By how many seconds the changed copies began before the unchanged ones; 0 when that can't be read."""
        ask = getattr(self.executor, "started_apart", None)
        try:
            return float(await ask(arms)) if ask is not None else 0.0
        except Exception as exc:  # noqa: BLE001 - the test goes on; a gap this leaves unseen is a short one
            logger.info("could not read when the copies started: %s", exc)
            return 0.0

    async def _not_ready(self, arms: dict, waited: float, cfg: CausalConfig) -> dict:
        """What it means that copies are still not ready; {} while it may still mean nothing.

        The unchanged side is the yardstick here too. Where it runs and the changed one can't, the change is the reason, and
        that is a result. Where neither runs, the cluster is the reason, and nothing is known about the change."""
        over = waited > cfg.ready_timeout_seconds
        ask = getattr(self.executor, "arm_troubles", None)
        if ask is None:
            why = getattr(self.executor, "arm_problem", None)
            problem = await why(arms) if over and why else None
            return {} if not over else {"canary_verdict": "inconclusive", "detail": (
                f"the fixed copy never started: {problem}" if problem
                else f"the copies were not ready within {cfg.ready_timeout_seconds:.0f}s")}
        if waited < min(TROUBLE_AFTER, cfg.ready_timeout_seconds):
            return {}
        up, found = await self.executor.arms_up(arms), await ask(arms)  # type: ignore[union-attr]
        changed, unchanged = found.get("treatment"), found.get("control")
        beside = arms["control"].get("existing") or up.get("control", 0) > 0  # the unchanged side serves
        if not up.get("treatment") and changed is not None and changed.own and beside:
            settled = changed.final or changed.stuck and waited >= min(cfg.patience_seconds, cfg.ready_timeout_seconds)
            if over or settled:
                return {"canary_verdict": REFUTED,
                        "detail": f"{NEVER[0] if changed.stuck else NEVER[1]}: {changed.words}, while the unchanged one did"}
        if not over and not (changed and unchanged and changed.final and unchanged.final):
            return {}
        if up.get("treatment") and unchanged is not None and unchanged.own:
            return {"canary_verdict": "inconclusive", "detail": (
                f"the copy with the fix runs and the unchanged one does not ({unchanged.words}), so nothing could be compared. If "
                "that is what the fix is for, claim the metric health")}
        trouble = changed or unchanged
        side = "no copy" if not up.get("treatment") and not up.get("control") and not arms["control"].get("existing") else (
            "the copy with the fix did not start" if not up.get("treatment") else "the unchanged copy did not start")
        side = "no copy could start" if side == "no copy" else side
        return {"canary_verdict": "inconclusive", "detail": (
            f"{side}: {trouble.words}" if trouble else f"the copies were not ready within {cfg.ready_timeout_seconds:.0f}s, and "
                                                       "Kubernetes does not say why")}

    async def _hand_back(self, arms: dict, contract_id: str) -> None:
        """Before the copies go: an autoscaler counts them among the workload's own pods, and may have taken some of those away
        while they helped out. Then one unchanged copy stays until they are back, for two minutes at most."""
        ask = getattr(self.executor, "short_of", None)
        missing = await ask(arms) if ask is not None and arms.get("stood") else 0
        if not missing:
            return
        # said now and not when this step is over
        self._emit("canary_leaving", f"{arms.get('source') or arms['control']['name']} has {missing} ready pods fewer than when the "
                   f"test began: one unchanged copy stays until they are back, {HAND_BACK / 60:.0f} minutes at most", contract_id=contract_id)
        try:
            await self.executor.thin_out(arms)  # type: ignore[union-attr]
            until = self._clock() + HAND_BACK
            while self._clock() < until and await ask(arms):  # type: ignore[misc]
                await self._sleep(HAND_BACK / 24)
        except Exception as exc:  # noqa: BLE001 - the copies are all taken away next, whatever happens here
            logger.info("could not keep a copy while the workload gets its pods back: %s", error_words(exc))

    async def _f_canary_observe(self, s: _FixState) -> dict:
        """One poll. After a long time without one, the result says that this computer slept or was cut off meanwhile."""
        now = self._clock()
        gap = now - (s.get("looked_at") or now)
        away = (s.get("away") or 0.0) + (gap if gap > max(AWAY, 10 * self.poll_interval) else 0.0)
        update = await self._look(s)
        if away and update.get("canary_verdict") == "inconclusive":
            update["detail"] = f"nobody looked for {dur(away)} during the test, because this computer slept or was cut off: {update['detail']}"
        return {**update, "looked_at": now, "away": away, **{k: s[k] for k in ("heard", "silent") if k in s}}

    def _listen(self, s: _FixState, contract: FixContract, answered: bool, now: float) -> None:
        """Say it once when nothing can be read any more, and once when it can again: the test itself goes on until its time is up."""
        if answered:
            if s.get("silent"):
                self._emit("heard_again", f"readings are back after {dur(now - s['heard'])}", contract_id=contract.id)
            s.update(heard=now, silent=False)
        elif not s.get("silent") and now - s.setdefault("heard", now) > max(SILENT, 5 * self.poll_interval):
            s["silent"] = True
            self._emit("silent", f"nothing could be read for {dur(now - s['heard'])}: the metrics store or the network does not answer. The "
                       "test goes on, and the copies are taken away when its time is up", contract_id=contract.id)

    async def _look(self, s: _FixState) -> dict:
        """One look at a controlled test: readiness, warm-up, then paired samples and a sequential verdict."""
        contract = FixContract.model_validate(s["contract"])
        if contract.health_only:
            return await self._f_canary_health(s, contract)
        cfg: CausalConfig = self.causal  # type: ignore[assignment]
        arms, now = s["arms"], self._clock()
        on_part = arms.get("design") == PART
        if on_part and s.get("canary_ready_at") is None:
            return await self._raise_part(s, contract)
        if on_part and (ended := await self._part_gone_wrong(s, contract)):
            return ended
        if s.get("canary_ready_at") is None:
            waited = now - s["canary_t0"]
            if await self.executor.arms_ready(arms):  # type: ignore[union-attr]
                return {"canary_ready_at": now, "older": await self._started_apart(arms),
                        "events": [_ev("canary_ready", "canary arms are serving traffic", contract_id=contract.id)]}
            if (arms.get("replicas") or 1) > 1 and waited > min(cfg.patience_seconds, cfg.ready_timeout_seconds) \
                    and await self.executor.arms_ready(arms, every=False):  # type: ignore[union-attr]
                return {"canary_ready_at": now, "older": await self._started_apart(arms), "events": [_ev(
                    "canary_ready", "not every copy could start (is there room, or a quota?): judging the ones that did",
                    contract_id=contract.id)]}
            return await self._not_ready(arms, waited, cfg)
        sampling = now - s["canary_ready_at"] - cfg.warmup_seconds
        if sampling < 0:
            return {}

        t_ent, c_ent = arms["treatment"]["entity"], arms["control"]["entity"]
        metrics = list(dict.fromkeys([e.metric for e in contract.expectations] + [a.metric for a in contract.abort_if]))
        read_from = await self._read_alike(contract, arms)
        if on_part:
            t_vals, c_vals = [await self._part_side(arms, role, metrics) for role in ("treatment", "control")]
        else:
            t_vals = {m: await self.metrics.read(t_ent, m) for m in metrics}
            c_vals = {m: await self.metrics.read(c_ent, m) for m in metrics}
        self._listen(s, contract, any(v is not None for v in (*t_vals.values(), *c_vals.values())), now)
        tick = ([{"t": round(sampling, 1), "treatment": t_vals, "control": c_vals}]
                if len(s.get("timeline", [])) < _MAX_TIMELINE else [])

        live = [ab for ab in contract.abort_if if sampling >= ab.grace_seconds]
        broken, harm = lasting_harm(contract.model_copy(update={"abort_if": live}), s.get("harm_since") or {},
                                    self._fair(contract, arms, t_vals, c_vals) if on_part else t_vals, c_vals, now)
        if harm:
            return {"timeline": tick, "canary_verdict": HARM, "detail": harm}

        series = {k: dict(v) for k, v in s["series"].items()}
        pods = deepcopy(s.get("pods") or {str(i): new_pods() for i in range(len(contract.expectations))})
        batch = cfg.batch_size(self.poll_interval)
        deadline = max(e.within_seconds + e.sustain_seconds for e in contract.expectations)
        looks = planned_looks(deadline, batch, self.poll_interval)
        known = (s.get("part" if on_part else "copies") or {}).get("spread") or {}
        by_pod = getattr(self.metrics, "read_pods", None)
        traffic = None
        if by_pod is not None:
            traffic = (await self.metrics.read_traffic(t_ent), await self.metrics.read_traffic(c_ent))  # type: ignore[attr-defined]

        copies = int(arms.get("replicas") or 1)
        beside = max(int((s.get("copies") or {}).get("running") or 1), 1) if arms["control"].get("existing") else copies

        def verdict(i: int, e, final: bool = False):
            """Pod by pod when the metric can be read that way: that is the evidence. Else each side as a whole, held to
            how much the pods of a typical service differ."""
            if (acc := pods[str(i)])["polls"] or on_part:  # pods of the workload itself are only ever judged one by one
                pace = max(self.poll_interval, sampling / max(acc["polls"], 1))  # a slow Prometheus makes a poll take longer
                acc["older"] = round((s.get("older") or 0.0) / max(pace, 1e-9), 2)
                return judge_pods(acc, e.comparator, e.value, cfg, metric=e.metric, batch_size=batch, looks=looks,
                                  prior=Spread.from_dict(known.get(e.metric)), final=final)
            j = judge(series[str(i)], e.comparator, e.value, cfg, final=final)
            return j if by_pod is None else held_to_pods(
                j, e.metric, max(predicted_effect(e.comparator, e.value), cfg.min_effect), cfg, copies, beside)

        def numbers(final: bool) -> dict | None:
            return pack(contract.expectations, pods, known, cfg, batch_size=batch, looks=looks, final=final,
                        every=self.poll_interval, lasted=sampling, read_from=read_from)

        judgements, off_the_scale = {}, dict(s.get("off_the_scale") or {})
        for i, e in enumerate(contract.expectations):
            t, c = t_vals.get(e.metric), c_vals.get(e.metric)
            ends = float((read_from.get(e.metric) or {}).get("ends") or 0.0)
            if ends and t is not None and c is not None and min(t, c) >= 0.999 * ends:
                # both sides are beyond the last bucket of the histogram: it says the same of both, however far apart they are
                off_the_scale[e.metric] = ends
                judgements[e.metric] = verdict(i, e)
                continue
            if t is not None and c is not None:
                add_pair(series[str(i)], t, c, batch)
            if by_pod is not None:
                add_pods(pods[str(i)], await by_pod(t_ent, e.metric), await by_pod(c_ent, e.metric), traffic)
            judgements[e.metric] = verdict(i, e)
        update: dict = {"series": series, "pods": pods, "timeline": tick, "harm_since": broken, "off_the_scale": off_the_scale,
                        "causal": {m: j.to_dict() for m, j in judgements.items()},
                        "measured": numbers(False)}
        summary = "; ".join(describe(m, j, cfg) for m, j in judgements.items())
        decisions = [j.decision for j in judgements.values()]
        sustain = max(e.sustain_seconds for e in contract.expectations)
        over = sampling >= deadline and HARM not in decisions and any(d != CONFIRMED for d in decisions)
        if over:  # the last look has the last word
            judgements = {e.metric: judgements[e.metric] if judgements[e.metric].decision == CONFIRMED
                          else verdict(i, e, final=True) for i, e in enumerate(contract.expectations)}
            decisions = [j.decision for j in judgements.values()]
            summary = "; ".join(describe(m, j, cfg) for m, j in judgements.items())
            update["causal"] = {m: j.to_dict() for m, j in judgements.items()}
            update["measured"] = numbers(True)
        if HARM in decisions:
            update.update(canary_verdict=HARM, detail=f"treatment is worse than control: {summary}")
        elif broken:
            pass  # it may be doing harm: the next readings say so, and until then nothing is proven
        elif all(d == CONFIRMED for d in decisions) and sampling >= sustain:
            update.update(canary_verdict=CONFIRMED, detail=f"causally confirmed: {summary}")
        elif REFUTED in decisions:
            update.update(canary_verdict=REFUTED, detail=(
                f"not proven by the {deadline}s deadline: {summary}" if over
                else f"refuted by the controlled comparison: {summary}"))
        elif sampling >= deadline and on_part and all(
                judgements[e.metric].decision == CONFIRMED or looks_better(
                    judgements[e.metric], max(predicted_effect(e.comparator, e.value), cfg.min_effect)) for e in contract.expectations):
            update.update(canary_verdict=IMPROVED, detail=f"better, and with so few pods that could be chance: {summary}")
        elif sampling >= deadline:
            no_data = all(series[str(i)]["n_obs"] == 0 and not pods[str(i)]["polls"]
                          for i in range(len(contract.expectations)))
            quiet = next(filter(None, (nothing_to_improve(e, judgements[e.metric]) for e in contract.expectations)), None)
            beyond = next((f"both sides were slower than this metric can show: its last bucket ends at {ends / 1000:g}s, so the test can't "
                           "compare them. Let the app's histogram go further" for ends in off_the_scale.values()), None)
            quiet = quiet or next((moved_words(m, j.effect, j.plain) for m, j in judgements.items()
                                   if on_part and j.reason in (MOVED, WITHIN_LUCK)), None)
            quiet = quiet or next((within_luck_words(m, j, s.get("copies") or {}) for m, j in judgements.items()
                                   if j.reason == WITHIN_LUCK), None)
            quiet = quiet or next((less_than_said_words(e, judgements[e.metric]) for e in contract.expectations
                                   if judgements[e.metric].reason == LESS_THAN_SAID), None)
            update.update(canary_verdict="inconclusive", detail=self._moved(contract) or (
                beyond if beyond and no_data else "no paired telemetry from the arms by the deadline" if no_data else quiet if quiet
                else f"{deadline} seconds were too short to compare the copies: give the test more time (within_seconds, 300 or more)"
                if deadline < 300 and all(j.reason == TOO_SHORT for j in judgements.values() if j.decision != CONFIRMED)
                else f"no clear answer within {deadline} seconds: {summary}"))
        return update

    async def _f_canary_end(self, s: _FixState) -> dict:
        """Remove the arms, then promote a causally confirmed fix or close out the attempt."""
        contract = FixContract.model_validate(s["contract"])
        evidence_read: dict = {}
        read = getattr(self.executor, "arm_evidence", None)
        if read is not None and s["canary_verdict"] not in (CONFIRMED, IMPROVED):  # a failed copy says why before it is gone
            try:
                evidence_read = await read(s["arms"])
            except Exception as exc:  # noqa: BLE001 - the clean-up matters more than the story
                logger.warning("could not read the failed copy of %s: %s", contract.id, exc)
        verdict, detail = s["canary_verdict"], s.get("detail", "")
        if s["arms"].get("design") == PART:
            mechanical = mechanical_metrics(contract)
            ended = await self._end_part(s, contract, evidence_read)
            ended["causal"] = {**s.get("causal", {}), "_mechanical": mechanical}
            ended["events"].append(_ev("canary_verdict", f"{verdict}: {detail}", contract_id=contract.id, verdict=verdict,
                                       causal=s.get("causal", {})))
            return ended
        await self._hand_back(s["arms"], contract.id)
        deleted, left = await self._remove_copies(s["arms"], contract.id)
        detail = f"{detail}. {left}" if left else detail
        events = [_ev("canary_cleanup", d, contract_id=contract.id) for d in deleted]
        evidence = Evidence.SIMULATED if self.executor.simulated else Evidence.CAUSAL  # type: ignore[union-attr]
        events.append(_ev("canary_verdict", f"{verdict}: {detail}", contract_id=contract.id, verdict=verdict,
                          causal=s.get("causal", {})))
        mechanical = mechanical_metrics(contract)
        if verdict == CONFIRMED and mechanical:
            detail += (f" [caveat: {', '.join(mechanical)} is moved by the change itself (e.g. % of a limit the fix "
                       "raises); restarts or OOM kills are the stronger outcome to predict]")
        update: dict = {"arms_deleted": True, "evidence": evidence.value, "causal_detail": detail,
                        "copy_evidence": evidence_read,
                        "rollbacks": deleted, "events": events,
                        "causal": {**s.get("causal", {}), "_mechanical": mechanical}}
        if verdict == CONFIRMED and contract.source == "agent":
            # the referee grades the canary; promotion to production is a separate, second approval
            update.update(outcome=Outcome.CONFIRMED.value,
                          detail=f"causal canary: {detail} (the deployment is not changed; promotion needs a second approval)")
            return update
        if verdict == CONFIRMED:
            update["causal_confirmed"] = True  # next: promote to the real workload, then check it before/after
            return update
        outcome = {REFUTED: Outcome.REFUTED, HARM: Outcome.ABORTED}.get(verdict, Outcome.INCONCLUSIVE)
        update.update(outcome=outcome.value, detail=f"causal canary: {detail} (original workload never changed)")
        return update

    async def _f_await(self, s: _FixState) -> dict:
        return {}  # pure breakpoint; the decision arrives through aupdate_state(as_node=AWAITING)

    async def _f_baseline(self, s: _FixState) -> dict:
        """Taken right before apply (not before approval) so a slow human never leaves it stale."""
        contract = FixContract.model_validate(s["contract"])
        baselines: dict[str, float] = {}
        # a fix that was compared with unchanged pods already only has to hold; any other must not win by the restart alone
        starts = None if s.get("compared") or s.get("held") or s.get("causal_confirmed") else await self._settled_starts(contract)
        health = await self._health(contract)
        await self._read_alike(contract, starting=True)
        if s.get("held"):  # what is visible now is the test's own part: the trouble it is about was read before that
            before = s["held"].get("health")
            health = Health(**before) if before else None
        for entity, metric in contract.observed_metrics():
            if metric == HEALTH:
                if health is None or not health.problems:
                    return {"result": "held", "detail": (
                        "the workload's health can't be read right before the change: not applying it"
                        if health is None else "nothing is visibly wrong any more, so nothing was changed")}
                baselines[f"{entity}|{metric}"] = len(health.problems)
                continue
            value = (s.get("baselines") or {}).get(f"{entity}|{metric}") if s.get("held") else None  # before any pod had it
            if value is None:
                value = await self.metrics.read(entity, metric)
            if value is None:
                return {"result": "held",
                        "detail": f"no live data for '{metric}' on '{entity}': refusing to apply an unverifiable fix"}
            baselines[f"{entity}|{metric}"] = value
        return {"baselines": baselines, "health_before": health.to_dict() if health else None, "starts": starts}

    async def _f_apply(self, s: _FixState) -> dict:
        contract = FixContract.model_validate(s["contract"])
        ex = self.executor
        approved_by = s.get("approved_by")
        held = s.get("held") or {}
        if not held and (why := await self._wont_stick(contract)):
            return {"outcome": Outcome.BLOCKED.value, "detail": f"not applied: {why}", "applied": []}
        if s.get("claimed"):  # the causal canary already claimed it; this is the promotion
            events = [_ev("promote", f"causally confirmed: applying {contract.summary()} to the workload",
                          contract_id=contract.id, fix_class=contract.fix_class, incident_id=contract.incident_id)]
        # Intent is durable before any change, and exactly one run can win the claim.
        elif not self.memory.claim(contract.id, approved_by):
            return {"result": "held", "detail": "another run already claimed this contract; nothing applied"}
        else:
            events = [_ev("approved", f"{contract.summary()} (approved by {approved_by})", contract_id=contract.id,
                          fix_class=contract.fix_class, incident_id=contract.incident_id)]
        # only now, so that whoever loses the claim changes nothing, and a run that dies here is settled at the next start
        for hook in () if held else self.hooks:  # e.g. pause GitOps self-heal so the change is not reverted mid-verification
            reason = await hook.before_apply(contract)
            if reason:
                return {"outcome": Outcome.BLOCKED.value, "detail": f"not applied: {reason}", "applied": [], "events": events}
        applied: list[int] = []
        if held:  # a part of its pods runs the change: the rest follows once the hold is off
            ok, words = await ex.release_part(held["arms"]["namespace"], held["arms"]["part"])  # type: ignore[union-attr]
            events.append(_ev("apply", words, contract_id=contract.id, ok=ok, action="release"))
            if not ok:  # changed by somebody else in this very moment: then the part has to go as well
                _, said, _ = await self._put_part_back(held["arms"]["namespace"], held["arms"]["part"])
                return {"applied": [], "failed_index": None, "outcome": Outcome.FAILED_TO_APPLY.value,
                        "snapshots": s["snapshots"], "detail": f"not shipped: {words}; {said}", "events": events}
            await self._disarm(held["arms"]["namespace"], held["arms"]["part"])
            applied = sorted(int(i) for i in s["snapshots"])
        for i_str, snap in () if held else sorted(s["snapshots"].items(), key=lambda kv: int(kv[0])):
            i, a = int(i_str), contract.actions[int(i_str)]
            res = await ex.apply(a, snap)  # type: ignore[union-attr]
            events.append(_ev("apply", res.detail, contract_id=contract.id, ok=res.ok, action=a.kind.value))
            if not res.ok:
                untouched = res.data.get("attempted") is False
                detail = res.detail
                if applied:  # an earlier part did reach the cluster: never read as "nothing was changed"
                    detail = detail.replace("; nothing was written",
                                            "; this part was not written, the parts before it were applied")
                elif untouched:
                    detail = f"{detail}; nothing was changed"
                return {"applied": applied, "failed_index": None if untouched else i,
                        "outcome": Outcome.FAILED_TO_APPLY.value, "snapshots": s["snapshots"],
                        "detail": detail, "events": events}
            applied.append(i)
        tries_before = None
        quota = next((a for a in contract.actions if a.kind is ActionKind.PATCH_QUOTA), None)
        if quota is not None and hasattr(ex, "retry_pods"):
            # a ReplicaSet refused for long waits many minutes before it tries again, raised quota or not
            tries_before = await ex.pod_attempts(quota.namespace, quota.target) or {}
            try:
                await ex.retry_pods(quota.namespace, quota.target)
            except Exception as exc:  # noqa: BLE001 - the change stands; the verdict says if nothing was tried
                logger.warning("could not ask for the pods of %s again: %s", quota.target, error_words(exc))
        for a in contract.actions:
            if a.kind is ActionKind.NOTIFY:
                events.append(_ev("notify", a.description or f"notify {a.target}", contract_id=contract.id,
                                  target=a.target))
        return {
            "applied": applied,
            "snapshots": s["snapshots"],  # with what the server returned for each write
            "tries_before": tries_before,
            "t0": self._clock(),
            "rolling": {"since": self._clock(), "moved": self._clock(), "far": -1, "patience": ROLLING_PATIENCE + await self._slow(
                *one)} if (one := self._one_by_one(contract)) else None,
            "exp": [{"since": None, "done": False, "last": None} for _ in contract.expectations],
            "live_harm_since": {},
            "events": events,
        }

    async def _f_observe(self, s: _FixState) -> dict:
        freed = await self._unstick(FixContract.model_validate(s["contract"]))
        await self._read_alike(FixContract.model_validate(s["contract"]))
        update = await self._observe(s)
        if freed:
            update["events"] = [*freed, *update.get("events", [])]
        if s.get("tries_before") is None or update.get("outcome") not in (
                Outcome.REFUTED.value, Outcome.INCONCLUSIVE.value):
            return update
        contract = FixContract.model_validate(s["contract"])
        i, quota = next((i, a) for i, a in enumerate(contract.actions) if a.kind is ActionKind.PATCH_QUOTA)
        if await self._tried(quota, s["tries_before"]):
            return update
        was = ", ".join(f"{k} {v}" for k, v in s["snapshots"][str(i)]["was"]["hard"].items())
        update.update(outcome=Outcome.INCONCLUSIVE.value, kept=True, detail=(
            "not shown: no pod has been tried since the quota was raised, as far as can be seen (the cluster waits "
            "longer between tries the longer it has been refusing). The change stays; look again in about 20 minutes, "
            f"or put {was} back by hand"))
        return update

    async def _tried(self, action: Action, before: dict) -> bool:
        """Whether a pod was created or refused since ``before``. What can't be read shows nothing."""
        now = await self.executor.pod_attempts(action.namespace, action.target)  # type: ignore[union-attr]
        if not now or not before:
            return False
        return bool(set(now["pods"]) - set(before["pods"])) or any(
            before["refused"].get(k) != v for k, v in now["refused"].items())

    async def _observe(self, s: _FixState) -> dict:
        """One verdict poll. State carries the per-expectation progress, so every tick is checkpointed."""
        contract = FixContract.model_validate(s["contract"])
        baselines = s["baselines"]
        exps = contract.expectations
        states = [dict(x) for x in s["exp"]]
        now = self._clock()
        elapsed = now - s["t0"]
        values: dict[str, float | None] = {}

        def ent(entity: str | None) -> str:
            return entity or contract.entity_id

        def tick() -> list[dict]:
            if len(s.get("timeline", [])) >= _MAX_TIMELINE:
                return []
            return [{"t": round(elapsed, 1), "values": dict(values)}]

        before = s.get("health_before")
        health = await self._health(contract, restarts_before=before["restarts"]) if before else None
        watch = watch_seconds(before, health) if before else SOAK_SECONDS
        if watch is None and any(e.metric == HEALTH for e in exps):
            return {"exp": states, "timeline": tick(), "outcome": Outcome.INCONCLUSIVE.value,
                    "detail": "its containers restart too rarely to watch, so a quiet spell shows nothing"}

        def needed(e) -> float:  # health is only said to hold after it was watched long enough
            return max(e.sustain_seconds, watch) if e.metric == HEALTH else e.sustain_seconds

        hard_cap = max(e.within_seconds + needed(e) for e in exps) + 2 * self.poll_interval
        if self.health_abort and before and health is not None:
            known = set(before["broken"]) | ({"CrashLoopBackOff"} if before.get("dying") else set())
            new = sorted(set(health.broken) - known)
            gone = before["available"] > 0 and health.available == 0 and elapsed >= NO_POD_GRACE
            if (new and elapsed >= ABORT_GRACE) or gone:
                what = f"pods are now in {', '.join(new)}" if new else "no pod is available any more"
                return {"exp": states, "timeline": tick(), "outcome": Outcome.ABORTED.value,
                        "detail": f"it got worse {elapsed:.0f}s after the change: {what}"}

        broken: dict[str, float] = {}
        for ab in contract.abort_if:
            if elapsed < ab.grace_seconds:
                continue
            v = await self.metrics.read(ent(ab.entity_id), ab.metric)
            values[ab.metric] = v
            kept, harmful = broken_since(ab, s.get("live_harm_since") or {}, v,
                                         baselines.get(f"{ent(ab.entity_id)}|{ab.metric}"), now)
            broken.update(kept)
            if harmful:
                return {"exp": states, "timeline": tick(), "outcome": Outcome.ABORTED.value,
                        "detail": f"{harm_words(ab.metric, v, baselines.get(f'{ent(ab.entity_id)}|{ab.metric}'), 'before it')}, "
                                  f"{elapsed:.0f} seconds after it began"}

        rolled: dict = {}
        if s.get("rolling"):
            left, ended = await self._rolled(contract, s["rolling"], now)
            rolled = {"rolling": left, **ended, **({"t0": now} if left is None else {})}  # the claim's time starts here
        begins: list[dict] = []
        for e, st in zip(exps, states):
            if st["done"] or rolled:
                continue
            if e.metric == HEALTH:
                v = None if health is None else float(len(health.problems))
            else:
                v = await self.metrics.read(ent(e.entity_id), e.metric)
            values[e.metric] = v
            st["last"] = v
            better = v is not None and holds(e.comparator, e.value, v, baselines.get(f"{ent(e.entity_id)}|{e.metric}"))
            st.pop("young", None)
            if better and s.get("starts") and e.metric in MOVES_AFTER_START:
                st["young"], st["then"] = await self._beats_last_start(contract, e, s["starts"], v)
                better = st["young"] == BETTER or st["young"] == NOT_KNOWN and e.metric not in SHOWS_AGE
            if better:
                if st["since"] is None:
                    st["since"] = now
                    begins = begins or (_begins(needed(e), contract) if e.metric == HEALTH else [])
                if now - st["since"] >= needed(e):
                    st["done"] = True
            else:
                st["since"] = None

        update: dict = {"exp": states, "timeline": tick(), "live_harm_since": broken, "events": begins}
        if broken:  # it may be doing harm: the next readings say so, and until then nothing is confirmed
            return update
        if s.get("rolling"):
            return {**update, **rolled}
        if all(st["done"] for st in states):
            judged_on_health = any(e.metric == HEALTH for e in exps)
            if (judged_on_health and before and before.get("restart_only") and health is not None
                    and set(health.restarts) <= set(before["restarts"])):
                update.update(outcome=Outcome.INCONCLUSIVE.value, detail=(
                    "no pod was replaced and the only trouble was restarts, so a quiet spell does not show they "
                    "stopped"))
                return update
            update.update(outcome=Outcome.CONFIRMED.value, whole=self._whole(contract, states, baselines),
                          detail=f"{'what was predicted' if len(exps) == 1 else f'all {len(exps)} predictions'} held, looked at for "
                                 f"{f'{elapsed / 60:.0f} minutes' if elapsed >= 120 else f'{elapsed:.0f} seconds'}",
                          healthy_since=next((st["since"] for e, st in zip(exps, states) if e.metric == HEALTH), None))
            if before is not None:
                # recorded now: stopping during the watch that follows must not undo a change that was confirmed
                self._record(contract, Outcome.CONFIRMED, Evidence(s["evidence"]), update["detail"],
                             baselines=baselines, approved_by=s.get("approved_by"), watching=True, whole=update["whole"])
                update["watch_next"] = True
            return update
        for e, st in zip(exps, states):
            if not st["done"] and elapsed >= e.within_seconds and st["since"] is None:
                called, update["whole"] = e.metric.replace("_", " "), self._whole(contract, states, baselines)
                if st["last"] is None:
                    update.update(outcome=Outcome.INCONCLUSIVE.value, detail=(
                        f"no telemetry for '{e.metric}' at the {e.within_seconds}s deadline: cannot conclude"))
                elif st.get("young") == NOT_KNOWN:
                    update.update(outcome=Outcome.INCONCLUSIVE.value, detail=(
                        f"{called} is lower, as it is after every restart, and what it read after the last one is not known"))
                elif st.get("young") == NOT_YET:
                    update.update(outcome=Outcome.INCONCLUSIVE.value, detail=(
                        f"after {e.within_seconds}s not all of its pods had run the change for a minute"))
                elif st.get("young") == NOT_BETTER:
                    update.update(outcome=Outcome.REFUTED.value, detail=(
                        f"{called} is better than right before ({st['last']:g}), but not better than at the same age after the last "
                        f"restart ({st['then']:g}): it was the restart, not the change"))
                else:
                    update.update(outcome=Outcome.REFUTED.value, detail=(
                        f"still not healthy after {e.within_seconds}s: {health.words()}"
                        if e.metric == HEALTH and health is not None else
                        f"'{e.metric}' {e.comparator.value} {e.value:g} not met within {e.within_seconds}s "
                        f"(last value {st['last']:g})"))
                return update
        if elapsed > hard_cap:
            update.update(outcome=Outcome.INCONCLUSIVE.value, detail=f"observation exceeded its {hard_cap:.0f}s cap")
        return update

    @staticmethod
    def _whole(contract: FixContract, states: list[dict], baselines: dict) -> dict:
        """What the first claim's metric read right before the change, after it, and at the same age after the last restart."""
        e, st = contract.expectations[0], states[0]
        return {"metric": e.metric, "before": baselines.get(f"{e.entity_id or contract.entity_id}|{e.metric}"), "after": st["last"],
                "then": st.get("then"), "restart_only": st.get("young") == NOT_BETTER}

    async def _f_wait(self, s: _FixState) -> dict:
        await self._sleep(self.poll_interval)
        return {}

    async def _f_rollback(self, s: _FixState) -> dict:
        contract = FixContract.model_validate(s["contract"])
        targets = list(s.get("applied", []))
        if s.get("failed_index") is not None:
            targets.append(s["failed_index"])  # a failed apply may still have partly landed
        out, events = await self._rollback_actions(contract, targets, s["snapshots"])
        return {"rollbacks": out, "events": events, "undo_failed": _not_undone(events)}

    async def _rollback_actions(
        self, contract: FixContract, indices: list[int], snapshots: dict
    ) -> tuple[list[str], list[dict]]:
        out: list[str] = []
        events: list[dict] = []
        for i in reversed(indices):
            a = contract.actions[i]
            try:
                res = await self.executor.rollback(a, snapshots[str(i)])  # type: ignore[union-attr]
                out.append(res.detail)
                events.append(_ev("rollback", res.detail, contract_id=contract.id, ok=res.ok, action=a.kind.value))
            except Exception as exc:
                out.append(f"rollback of {a.kind.value} raised: {error_words(exc)}")
                events.append(_ev("rollback", out[-1], contract_id=contract.id, ok=False, action=a.kind.value))
                logger.exception("rollback failed for %s", contract.id)
        if indices and not _not_undone(events):
            events += await self._until_it_took(contract)
        return out, events

    async def _unstick(self, contract: FixContract, *patience: float) -> list[dict]:
        """A StatefulSet waits for a pod that is broken before it replaces any, that very pod included: neither a change
        nor its undo reaches it until the pod is deleted. Whatever could not be deleted now is tried at the next look."""
        free, events = getattr(self.executor, "unstick", None), []
        if free is None:
            return []
        for ns, target in dict.fromkeys((a.namespace, a.target) for a in contract.actions if a.kind in AUTOMATABLE_KINDS):
            try:
                gone = await free(ns, target, *patience)
            except Exception as exc:  # noqa: BLE001
                logger.log(logging.INFO if getattr(exc, "status", None) == 404 else logging.WARNING,  # it is asked at every look
                           "could not free %s: %s", kinds.where(ns, target), error_words(exc))
                continue
            events += [_ev("pod_replaced", f"{pod} was broken and held the {kinds.noun(target)} up: deleted, so that it "
                                           "comes back with the version it should run", contract_id=contract.id)
                       for pod in gone]
        return events

    async def _until_it_took(self, contract: FixContract) -> list[dict]:
        """After an undo: see a StatefulSet through until every pod is meant to run what it says again. The other kinds
        replace a broken pod by themselves."""
        look, events = getattr(self.executor, "rollout", None), []
        for ns, target in dict.fromkeys((a.namespace, a.target) for a in contract.actions if a.kind in AUTOMATABLE_KINDS):
            if look is None or kinds.split(target)[0] != kinds.STATEFULSET:
                continue
            lasts = UNDO_WATCH + await self._slow(ns, target)
            for _ in range(max(1, int(lasts / max(self.poll_interval, 0.001)))):
                events += await self._unstick(contract, 0.0)  # what is broken now runs the version that was taken back
                seen = await look(ns, target)
                if seen and seen["updated"] >= seen["of"]:
                    break
                await self._sleep(self.poll_interval)
        return events

    async def _slow(self, ns: str, target: str) -> float:
        """How many seconds more one of its pods may take to come up, because its owner says so."""
        look = getattr(self.executor, "starts_within", None)
        return await look(ns, target) if look is not None else 0.0

    def _one_by_one(self, contract: FixContract) -> tuple[str, str] | None:
        """(namespace, workload) of a StatefulSet or DaemonSet this changes. While such a rollout goes on, one of its pods
        after the other is missing and the rest are a mix of both versions, so what they read together says nothing yet."""
        if not hasattr(self.executor, "rollout"):
            return None
        return next(((a.namespace, a.target) for a in contract.actions
                     if a.kind in AUTOMATABLE_KINDS and kinds.split(a.target)[0] != kinds.DEPLOYMENT), None)

    async def _rolled(self, contract: FixContract, rolling: dict, now: float) -> tuple[dict | None, dict]:
        """(what to remember of the rollout, None once every pod runs the change; how it ended when it did not get there)."""
        ns, target = self._one_by_one(contract) or ("", "")
        seen = await self.executor.rollout(ns, target)  # type: ignore[union-attr]
        if seen and min(seen["updated"], seen["available"]) >= seen["of"]:
            return None, {}
        far = seen["updated"] + seen["available"] if seen else rolling["far"]
        rolling = {**rolling, "far": far, "moved": now if far != rolling["far"] else rolling["moved"]}
        pods = f"{seen['updated']} of {seen['of']} pods run the change" if seen else "how far it is can't be read"
        if now - rolling["moved"] >= (patience := rolling.get("patience") or ROLLING_PATIENCE):
            return rolling, {"outcome": Outcome.INCONCLUSIVE.value, "detail": (
                f"the rollout got stuck: {pods}, and nothing has moved for {patience / 60:.0f} minutes")}
        if now - rolling["since"] >= ROLLING_LONGEST:
            return rolling, {"outcome": Outcome.INCONCLUSIVE.value, "kept": True, "detail": (
                f"it is still rolling out after {ROLLING_LONGEST / 60:.0f} minutes ({pods}) and has done no harm so far. It "
                "goes on by itself; look again when it is through")}
        return rolling, {}

    async def _f_finish(self, s: _FixState) -> dict:
        contract = FixContract.model_validate(s["contract"])
        if unpin := getattr(self.metrics, "read_alike", None):
            unpin(self._sides(contract, s.get("arms")), None)
        result = s.get("result", "")
        detail = s.get("detail", "")
        if result == "held":  # temporary blocker: nothing applied, proposal stays available
            self.memory.annotate(contract.id, "held", detail)
            return {"events": [_ev("held", detail, contract_id=contract.id, incident_id=contract.incident_id)]}
        if result == "dry_run":
            self.memory.annotate(contract.id, "dry_run", {"ok": detail.startswith("dry-run passed"), "detail": detail})
            return {}

        if s.get("rejected"):
            outcome, detail = Outcome.REJECTED, f"rejected by {s.get('rejected_by') or 'a human'}: {s['rejected']}"
        else:
            outcome = Outcome(s["outcome"])
        if s.get("causal_confirmed"):  # both stages: the controlled comparison, then the full rollout
            how = "not promoted: " if "nothing was written" in detail else "promoted, then "
            first = "causal canary" if s.get("design") != PART else "on a part of the pods"
            detail = f"{first}: {s.get('causal_detail', '')}; {how}{detail}"
        failed = s.get("undo_failed") or ""
        if failed:  # never let an outcome that "rolls back" be read as if it had
            detail = f"{detail}. NOT UNDONE: {failed}. Check the cluster by hand"
        evidence = Evidence(s["evidence"])
        resolved = s.get("resolved") if outcome is Outcome.CONFIRMED else None
        self._record(contract, outcome, evidence, detail, baselines=s.get("baselines"),
                     timeline=s.get("timeline"), rollbacks=s.get("rollbacks"), approved_by=s.get("approved_by"),
                     causal=s.get("causal"), measured=s.get("measured"),
                     tested=(s.get("arms") or {}).get("tested"), workload_version=await self._version_after(contract), resolved=resolved,
                     copy_evidence=s.get("copy_evidence"), undo_failed=failed, part=s.get("part_info"), whole=s.get("whole"),
                     watching=False if s.get("watch_next") else None, kept=bool(s.get("kept")))
        events = [self._verdict_event(contract, outcome, evidence, detail)]
        if failed:
            events.append(_ev("needs_attention", detail, contract_id=contract.id, incident_id=contract.incident_id))
        events += await self._tell_hooks(contract, outcome, evidence, detail)
        update: dict = {"result": "recorded", "detail": detail, "events": events}
        if outcome is not Outcome.CONFIRMED:
            update["next_candidates"] = [
                a.contract.id for a in self.memory.attempts_for_incident(contract.incident_id)
                if a.status == "proposed" and a.contract.id != contract.id
            ]
        return update

    # helpers ----------------------------------------------------------------

    async def _tell_hooks(self, contract: FixContract, outcome: Outcome, evidence: Evidence, detail: str) -> list[dict]:
        """How it ended, for every hook: e.g. to open a GitOps PR for a confirmed fix, or to give self-heal back."""
        events = []
        for hook in self.hooks:
            try:
                note = await hook.after_verdict(contract, outcome, evidence, detail)
                if note:
                    events.append(_ev(note.get("type", "hook"), note.get("content", ""), contract_id=contract.id,
                                      **{k: v for k, v in note.items() if k not in ("type", "content")}))
            except Exception:  # a failed side-effect must never lose the verdict
                logger.exception("after_verdict hook %r failed for %s", hook, contract.id)
        return events

    async def _workload_version(self, namespace: str, name: str) -> str | None:
        reader = getattr(self.executor, "workload_version", None)
        if reader is None:
            return None
        try:
            return await reader(namespace, name)
        except Exception as exc:  # noqa: BLE001 - a missing tag must never cost a verdict or a plan
            logger.debug("no version for %s/%s: %s", namespace, name, exc)
            return None

    async def _version_after(self, contract: FixContract) -> str | None:
        """What the fix's workload runs once the attempt is over: the fixed version if the fix was kept."""
        if not contract.actions:
            return None
        return await self._workload_version(contract.actions[0].namespace, contract.actions[0].target)

    def _record(self, contract, outcome, evidence, detail, *, baselines=None, timeline=None, rollbacks=None,
                approved_by=None, causal=None, measured=None, tested=None, workload_version=None, resolved=None, copy_evidence=None,
                undo_failed="", watching=None, kept=False, part=None, whole=None) -> None:
        record = {"detail": detail, "baselines": baselines or {}, "timeline": timeline or [],
                  "rollbacks": rollbacks or []}
        if watching is not None:
            record["watching"] = watching
        if causal:
            record["causal"] = causal  # effect sizes and confidence bounds per metric
        if causal and measured:
            record["measured"] = measured  # what those were computed from, so that anyone can do it again
        if causal and tested:
            record["tested"] = tested  # the fingerprint of the pods it was proven with (workload.pods_version)
        if workload_version:
            record["workload_version"] = workload_version
        if resolved:
            record["resolved"] = resolved  # apart from the outcome: whether the original trouble is gone
        if undo_failed:
            record["undo_failed"] = undo_failed
        if kept:
            record["kept"] = True  # still applied, although nothing was shown
        if whole:
            record["whole"] = whole  # what was read before and after a change to all pods at once
        if part:
            record["part"] = part  # which of its own pods it was tested on, and whether they still have the change
        if copy_evidence:
            record["copy_evidence"] = copy_evidence  # for the next proposal; never put on a receipt
        self.memory.record_outcome(contract.id, outcome, evidence, record, approved_by=approved_by)

    @staticmethod
    def _verdict_event(contract, outcome, evidence, detail) -> dict:
        return _ev(
            "verdict", f"{outcome.value}: {detail}",
            contract_id=contract.id, incident_id=contract.incident_id, outcome=outcome.value,
            evidence=evidence.value, fix_class=contract.fix_class, source=contract.source,
            source_ref=contract.source_ref,
        )

    def _recursion_limit(self, contract: FixContract) -> int:
        longest = max(e.within_seconds + e.sustain_seconds for e in contract.expectations)
        if self.causal is not None:  # the canary phase polls too: readiness, warm-up, then its own deadline
            longest += longest + self.causal.ready_timeout_seconds + self.causal.warmup_seconds
        longest += RESOLVE_TIMEOUT + 2 * MAX_WATCH  # the longer watch for restarts, before and after confirming
        longest += 2 * WINDOW_SECONDS  # a possible harm at the deadline is watched until it is one or is not
        longest += ROLLING_LONGEST if self._one_by_one(contract) else 0
        longest += 2 * ROLLING_LONGEST if self.can_do_parts() else 0  # a part goes up, and back, one pod after the other
        ticks = int(longest / max(self.poll_interval, 0.001)) + 3
        return 2 * ticks + 60  # LangGraph's default of 25 steps would kill a long observation

    @staticmethod
    def _config(thread_id: str, limit: int = 100) -> dict:
        return {"configurable": {"thread_id": thread_id}, "recursion_limit": limit}

    # ── public execution API ─────────────────────────────────────────────

    async def execute(
        self, contract_id: str, *, approved_by: str | None = None, dry_run_only: bool = False,
        force_before_after: bool = False, on_part: bool = False, held: dict | None = None, compared: bool = False,
    ) -> RunReport:
        """Run a contract.

        Returns ``status="awaiting_approval"`` (and persists the pause) when a human must decide;
        call :meth:`decide`, or ``execute`` again with ``approved_by``, to continue. ``on_part``: whoever approved it knows
        that some of the workload's own pods get the change first. ``held``: they have it already (:meth:`held_part`).
        ``compared``: this change was compared with unchanged pods before, so here it only has to hold.
        """
        await self.start()
        if self.executor is None:
            raise NoExecutor("no executor configured: plan-only mode")
        att = self.memory.get_attempt(contract_id)
        if att is None:
            raise NotRunnable(f"unknown contract {contract_id}")

        if dry_run_only:
            thread = f"{contract_id}:dry-{uuid.uuid4().hex[:8]}"  # own thread: no state leaks into the real run
        else:
            thread = f"{contract_id}:run"
            state = await self._fix_graph.aget_state(self._config(thread))
            if state.values:
                if state.next:  # paused at the approval breakpoint
                    if approved_by:
                        return await self.decide(contract_id, approved_by=approved_by)
                    return self._report(state)
                if att.status != "proposed":
                    raise NotRunnable(f"contract {contract_id} already ran")
                # the earlier run ended without applying anything (held for lack of telemetry, blocked by
                # policy): nothing happened, so the contract may be tried again from a clean thread
                await self._fix_graph.checkpointer.adelete_thread(thread)
            if att.status != "proposed":
                raise NotRunnable(f"contract {contract_id} is already {att.status}")

        inputs = {"contract_id": contract_id, "approved_by": approved_by, "dry_run_only": dry_run_only,
                  "force_before_after": force_before_after, "on_part": on_part, "compared": compared}
        if held:
            inputs |= {"held": {k: held.get(k) for k in ("arms", "snapshots", "health")}, "baselines": held.get("baselines") or {}}
        return await self._drive(inputs, thread, limit=self._recursion_limit(att.contract))

    async def decide(
        self,
        contract_id: str,
        *,
        approved_by: str | None = None,
        reject_reason: str | None = None,
        decided_by: str | None = None,
    ) -> RunReport:
        """Resolve a paused contract: approve (continue to canary) or reject (recorded, never applied)."""
        await self.start()
        thread = f"{contract_id}:run"
        config = self._config(thread)
        state = await self._fix_graph.aget_state(config)
        if not state.next:
            raise NotRunnable(f"contract {contract_id} has no pending decision")
        if bool(approved_by) == bool(reject_reason):
            raise HarnessError("provide exactly one of approved_by or reject_reason")
        paused = state.values or {}
        if approved_by and (att := self.memory.get_attempt(contract_id)) and self._more_than_told(att.contract, paused.get("design"), ""):
            # it was looked at when it paused, and what the person has read since is less: look again
            await self._fix_graph.checkpointer.adelete_thread(thread)
            return await self.execute(contract_id, approved_by=approved_by)
        values = (
            {"approved_by": approved_by} if approved_by
            else {"rejected": reject_reason, "rejected_by": decided_by}
        )
        await self._fix_graph.aupdate_state(config, values, as_node=AWAITING)
        att = self.memory.get_attempt(contract_id)
        return await self._drive(None, thread, limit=self._recursion_limit(att.contract))  # type: ignore[union-attr]

    async def pending_decision(self, contract_id: str) -> dict | None:
        """Why this contract is waiting on a human, or None."""
        await self.start()
        state = await self._fix_graph.aget_state(self._config(f"{contract_id}:run"))
        if not state.next:
            return None
        return {"reasons": state.values.get("decision_reasons", []), "contract": state.values.get("contract")}

    async def _drive(self, inputs: dict | None, thread: str, *, limit: int) -> RunReport:
        config = self._config(thread, limit)
        try:
            await self._stream(self._fix_graph, inputs, config)
        except asyncio.CancelledError:
            await asyncio.shield(self._settle(thread, "cancelled while observing; rolled back"))
            raise
        except Exception as exc:
            await self._settle(thread, f"harness error: {error_words(exc)}; rolled back")
            raise
        return self._report(await self._fix_graph.aget_state(config))

    def _report(self, state) -> RunReport:
        v = state.values
        contract_id = v.get("contract_id", "")
        evidence = Evidence(v["evidence"]) if v.get("evidence") else None
        ex = self.executor.name if self.executor else "none"
        if state.next:
            return RunReport(contract_id, None, evidence, ex, "awaiting human approval",
                             status="awaiting_approval", reasons=v.get("decision_reasons", []))
        result = v.get("result", "")
        if result == "dry_run":
            return RunReport(contract_id, None, evidence, ex, v.get("detail", ""), status="dry_run")
        if result == "held":
            return RunReport(contract_id, Outcome.BLOCKED, evidence, ex, v.get("detail", ""), status="held", reasons=v.get("decision_reasons") or [])
        outcome = Outcome.REJECTED if v.get("rejected") else Outcome(v["outcome"])
        undo_failed = v.get("undo_failed") or ""
        resolved = (v.get("resolved") or {}) if outcome is Outcome.CONFIRMED else {}
        detail = v.get("detail", "")
        if v.get("rejected"):
            detail = f"rejected by {v.get('rejected_by') or 'a human'}: {v['rejected']}"
        if undo_failed and "NOT UNDONE" not in detail:
            detail = f"{detail}. NOT UNDONE: {undo_failed}. Check the cluster by hand"
        return RunReport(
            contract_id, outcome, evidence, ex, detail,
            baselines=v.get("baselines", {}), timeline=v.get("timeline", []),
            rollbacks=v.get("rollbacks", []), next_candidates=v.get("next_candidates", []),
            resolved=resolved.get("resolved"), resolved_detail=resolved.get("detail", ""),
            copy_evidence=v.get("copy_evidence") or {}, tested_on_copy=v.get("design") not in (None, PART),
            part=v.get("part_info") or {}, case=self._case_report(v),
        )

    @staticmethod
    def _case_report(v: dict) -> dict:
        metric = (((v.get("contract") or {}).get("expectations") or [{}])[0]).get("metric") or ""
        return cases.finished(v.get("case"), metric, ((v.get("causal") or {}).get(metric) or {}).get("effect"))

    # ── outcomes the harness did not run itself ─────────────────────────

    async def record_human_outcome(
        self,
        prediction: dict,
        runbook: dict,
        *,
        success: bool,
        verified_by: str,
        note: str = "",
    ) -> str | None:
        """An operator applied ``runbook`` themselves and attested the result.

        Stored as a normal attempt with ``evidence="human"``: it feeds memory (so recommendation-only
        deployments still learn) but is distinguishable from, and weaker than, a telemetry-verified
        canary. Returns the contract id, or None when this incident already has a finished harness
        attempt (so a click cannot double-count a canary) or no verifiable contract can be derived.
        """
        await self.start()
        incident_id = prediction.get("id") or ""
        if any(a.status == "finished" for a in self.memory.attempts_for_incident(incident_id)):
            return None
        signature, _ = self.memory.record_incident(prediction)
        ctx = ProposalContext(
            prediction=prediction, signature=signature, recalled=[], incident_id=incident_id,
            entity_id=prediction.get("entity_id", ""), namespace=incident_namespace(prediction, self.namespace),
            deployment=deployment_name(prediction),
            observable_metrics=await self._observable(prediction.get("entity_id", "")), memory=self.memory,
        )
        from .proposers import RunbookProposer

        proposals = await RunbookProposer([runbook]).propose(ctx)
        if not proposals:
            return None
        contract = proposals[0].contract
        self.memory.add_proposed(contract)
        outcome = Outcome.CONFIRMED if success else Outcome.REFUTED
        self.memory.record_outcome(
            contract.id, outcome, Evidence.HUMAN,
            {"detail": note or ("operator attested recovery" if success else "operator reported no recovery"),
             "verified_by": verified_by},
            approved_by=verified_by,
        )
        self._emit("human_outcome", f"{outcome.value} (operator-attested) for {contract.fix_class}",
                   contract_id=contract.id, incident_id=incident_id, outcome=outcome.value,
                   evidence=Evidence.HUMAN.value, fix_class=contract.fix_class)
        return contract.id

    # ── recovery ─────────────────────────────────────────────────────────

    async def _settle(self, thread: str, reason: str) -> None:
        """Roll back and close out an attempt whose run died without finishing."""
        contract_id = thread.rsplit(":", 1)[0]
        att = self.memory.get_attempt(contract_id)
        if att is None or self.executor is None:
            return
        if att.status == "finished" and att.detail.get("watching"):
            await self._close_watch(thread, att)
        if att.status != "running":
            return  # nothing was applied, or it already finished
        state = await self._fix_graph.aget_state(self._config(thread))
        values = state.values or {}
        snapshots = values.get("snapshots") or {}
        evidence = Evidence.SIMULATED if self.executor.simulated else Evidence.CANARY
        contract = att.contract
        rollbacks: list[str] = []
        still_there = ""
        on_part = values.get("design") == PART
        if part := await self._part_still_up(values):
            ok, words, state = await self._put_part_back(part["namespace"], part["part"])
            then = "The timer there puts it back" if state == "elsewhere" and part.get("armed") else "Check the cluster by hand"
            detail = f"{reason.split(';')[0]}; {words}" if ok else f"{reason.split(';')[0]}; NOT UNDONE: {words}. {then}"
            self._record(contract, Outcome.INCONCLUSIVE, evidence, detail, rollbacks=[words], approved_by=att.approved_by,
                         undo_failed="" if ok else words)
            for event in [self._verdict_event(contract, Outcome.INCONCLUSIVE, evidence, detail),
                          *await self._tell_hooks(contract, Outcome.INCONCLUSIVE, evidence, detail)]:
                self._dispatch(event)
            return
        if (clock := att.detail.get("part_timer")) and not values.get("causal_confirmed"):
            # it died right after it had set the clock in the cluster, and before anything was changed
            await self._disarm(clock["namespace"], clock)
        if values.get("design") and not on_part and not values.get("arms_deleted") and hasattr(self.executor, "delete_arms"):
            # names are deterministic, so arms are found even if the crash hit mid-creation
            arms = values.get("arms") or self.executor.planned_arms(contract, values["design"])
            done, still_there = await self._remove_copies(arms, contract.id)
            rollbacks += done
        if values.get("design") and not values.get("causal_confirmed"):
            # died during the controlled canary: the original workload was never changed
            detail = f"{reason.split(';')[0]}; " + (
                "nothing was changed yet" if on_part else f"original workload untouched. {still_there}" if still_there else
                "canary arms removed, original workload untouched")
        elif snapshots:
            undone, events = await self._rollback_actions(contract, sorted(int(k) for k in snapshots), snapshots)
            rollbacks += undone
            for e in events:
                self._dispatch(e)
            failed = _not_undone(events)
            detail = reason if not failed else f"{reason.split(';')[0]}; NOT UNDONE: {failed}. Check the cluster by hand"
        else:
            detail = f"{reason.split(';')[0]}; no checkpoint to roll back from - verify the workload manually"
            self._emit("needs_attention", detail, contract_id=contract.id, incident_id=contract.incident_id)
        self._record(contract, Outcome.INCONCLUSIVE, evidence, detail, rollbacks=rollbacks,
                     approved_by=att.approved_by)
        for event in [self._verdict_event(contract, Outcome.INCONCLUSIVE, evidence, detail),
                      *await self._tell_hooks(contract, Outcome.INCONCLUSIVE, evidence, detail)]:
            self._dispatch(event)

    async def _close_watch(self, thread: str, att) -> None:
        """The watch after a confirmed change was stopped: the change stays, and the verdict is reported as it would
        have been, saying nothing about whether the trouble is gone."""
        values = (await self._fix_graph.aget_state(self._config(thread))).values or {}
        # the record was written before the watch began; a checkpoint may be a step behind it
        values = {"detail": att.detail.get("detail", ""), **values,
                  "contract": att.contract.model_dump(mode="json"), "outcome": Outcome.CONFIRMED.value,
                  "evidence": att.evidence.value, "approved_by": att.approved_by, "watch_next": True}
        for event in (await self._f_finish(values)).get("events", []):
            self._dispatch(event)

    async def recover_inflight(self, leave: Container[str] = ()) -> list[str]:
        """Call at startup: roll back any canary a previous process left applied and unfinished, and remove copies that could not be
        removed then. ``leave``: those that ran on another cluster than the one that is connected."""
        await self.start()
        for contract_id in self.memory.watching_attempts():
            if contract_id not in leave:
                await self._settle(f"{contract_id}:run", "process restarted")
        recovered = []
        for contract_id in self.memory.running_attempts():
            if contract_id not in leave:
                await self._settle(f"{contract_id}:run", "process restarted mid-canary; change rolled back")
                recovered.append(contract_id)
        for contract_id, arms in self.memory.copies_left().items():
            if contract_id not in leave and contract_id not in recovered and hasattr(self.executor, "delete_arms"):
                await self._remove_copies(arms, contract_id)
        return recovered

    # ── autonomous convenience ───────────────────────────────────────────

    async def run(
        self,
        prediction: dict,
        approve: Callable[[Proposal], Awaitable[str | None]] | None = None,
        *,
        max_attempts: int = 3,
    ) -> tuple[Plan, list[RunReport]]:
        """Plan, then try proposals in rank order until one is confirmed.

        ``approve`` returns the approver's name, or None to stop (awaiting a human).
        """
        plan = await self.plan(prediction)
        reports: list[RunReport] = []
        for pr in plan.proposals[:max_attempts]:
            approver = await approve(pr) if approve else None
            report = await self.execute(pr.contract.id, approved_by=approver)
            reports.append(report)
            if report.status == "awaiting_approval" or report.outcome is Outcome.CONFIRMED:
                break
        return plan, reports

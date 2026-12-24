"""The fix loop's way through a change on a part of the workload's own pods (see ``parts``).

It runs in the same steps as a test on copies, with these differences: the "copies" are pods of the workload itself, so a
person has to agree that production changes; each pod of a StatefulSet or a DaemonSet is compared with its own past; and at
the end nothing is thrown away. A part that helped stays where it is for a while, so that shipping it only lets the rest
follow. Everything else goes back at once, and the timer in the cluster sees to that if this machine can't.
"""

from __future__ import annotations

import logging
import time

from . import kinds, undo
from .causal import CONFIRMED, HARM, MOVED, REFUTED, TWO_ARM, CausalConfig, choose_design, new_pods, new_series, predicted_effect
from .contract import AUTOMATABLE_KINDS, HEALTH, ActionKind, Comparator, Evidence, FixContract, Outcome
from .copies import NOT_NOW, NoCopies
from .masking import error_words
from .parts import BESIDE, CHANGED, MOST, NoPart, WontStick, read_mark
from .prometheus import pods_entity
from .spread import MAX_COPIES, copies_needed, own_past
from .wording import part_lines

logger = logging.getLogger(__name__)

PART = "part_first"  # the third design beside causal.TWO_ARM and causal.FRESH_VS_AGED
WHOLE = "whole"  # no test design: the change goes to all of the workload's pods, checked before and after
IMPROVED = "improved"  # better every way it was looked at, and too few pods to rule out chance
HOLD_SECONDS = 3600.0  # so long a part that helped stays, waiting to be shipped
SLACK_SECONDS = 600.0  # what the timer in the cluster allows beyond the time a step should take
TRIAL_SECONDS = 240.0  # how long the timer in the cluster has to show that it can run there
BACK_SECONDS = 600.0  # how long the way back is watched
AWAY_SECONDS = 180.0  # how long it is tried while the cluster does not answer
FORGET_SECONDS = 7 * 86_400.0  # after so long nobody looks any more whether a part went back when its time was up
SUMS = frozenset({"memory_working_set", "restart_count", "readiness_failures", "requests_per_second"})  # over all pods read


def _ev(kind: str, content: str, **metadata) -> dict:
    return {"type": kind, "content": content, "metadata": metadata}


class PartRun:
    """What ``FixHarness`` does where a change goes to a part of the pods first."""

    # ── before anyone is asked ───────────────────────────────────────────

    async def plan_part(self, contract: FixContract) -> dict:
        """How this change could be tried on a part of the workload's own pods: ``{"of", "size", "beside", "changed",
        "unchanged", "spread", "back_alone", "kind", ...}``. Or ``{"why_not": ...}`` where one group of its pods can't be compared
        with another: then it can only be changed as a whole and checked before and after. Or ``{"refused": ...}`` where a
        change would not last. Kept with the fix once it is a plan, so what runs is what was approved."""
        known = self.memory.get_attempt(contract.id)
        if kept := ((known.detail or {}).get("part_plan") if known else None):
            # its timer could not run here, and has another image since: that deserves another try
            again = "no_timer" in kept and kept["no_timer"]["image"] != undo.kubectl_image("")
            return {k: v for k, v in {**kept, **kept["no_timer"]["told"]}.items() if k not in ("no_timer", "missing")} if again else kept
        ex, cfg = self.executor, self.causal or CausalConfig()
        source = next(a for a in contract.actions if a.kind in AUTOMATABLE_KINDS)
        ns, target = source.namespace, source.target
        if why := await self.stands_alone(ns, target):
            return {"refused": why}
        try:
            if choose_design(contract) != TWO_ARM:
                raise NoPart("this change is about all of its pods at once")
            if any(e.metric == HEALTH for e in contract.expectations):
                raise NoPart("whether a workload is healthy shows on all of its pods together")
            if any(e.entity_id not in (None, contract.entity_id) for e in contract.expectations):
                raise NoPart("the claim is about another workload")
            entity, running, wanted, spreads = ex.arm_entity(ns, target), await ex.running(ns, target), 1, {}
            for e in contract.expectations:
                if not await self.metrics.read_pods(entity, e.metric):
                    raise NoPart(f"its {e.metric.replace('_', ' ')} can't be read pod by pod")
                spread = await self._part_spread(kinds.split(target)[0], entity, e, cfg)
                if spread is not None:
                    spreads[e.metric] = spread.to_dict()
                wanted = max(wanted, copies_needed(
                    spread, predicted_effect(e.comparator, e.value) or 0.15, running, metric=e.metric,
                    alpha=cfg.alpha * (1 - cfg.trend_share), most=max(1, min(MAX_COPIES, running // MOST))))
            chosen = await ex.plan_part(ns, target, wanted, await self._change(contract))
        except NoPart as exc:
            return {"why_not": str(exc)}
        except WontStick as exc:
            return {"refused": str(exc)}
        alone, missing = await ex.goes_back_alone(ns, target)
        out = {**chosen.to_dict(), "kind": kinds.split(target)[0], "name": kinds.plain(target), "namespace": ns,
               "stays": chosen.stays and alone and not self._from_git(contract),
               "spread": spreads, "back_alone": alone, **({"missing": missing} if missing else {})}
        if known is not None:
            self.memory.annotate(contract.id, "part_plan", out)
        return out

    async def _change(self, contract: FixContract):
        """What makes the new pod template from the old one. None when that can't be told now: the dry run says why."""
        ex = self.executor
        try:
            snaps = {str(i): await ex.snapshot(a) for i, a in enumerate(contract.actions) if a.kind in AUTOMATABLE_KINDS}
        except Exception as exc:  # noqa: BLE001
            logger.info("could not read what %s would change: %s", contract.id, error_words(exc))
            return None
        return lambda template: ex.changed_template(contract, snaps, template)

    async def stands_alone(self, ns: str, target: str) -> str | None:
        """Why a change to this workload would not last or not arrive, or None. What a test that is over has left on it is taken
        off first: it stands in nobody's way."""
        await self._clear_mark(ns, target)
        return await self.executor.stands_alone(ns, target)

    async def _clear_mark(self, ns: str, target: str) -> None:
        look = getattr(self.executor, "mark_on", None)
        try:
            mark = await look(ns, target) if look is not None else ""
        except Exception as exc:  # noqa: BLE001 - whoever reads the workload next says what is wrong with it
            logger.info("could not look for a mark on %s: %s", kinds.where(ns, target), error_words(exc))
            return
        if not mark:
            return
        whose, until = read_mark(mark)
        attempt = self.memory.get_attempt(whose)
        if attempt is None and await self.executor.cluster_time() < until or attempt is not None and attempt.status == "running":
            return  # another computer's test, or another program's: still going on, as far as can be told from here
        if attempt is not None and await self.held_part(whose) is not None:
            return  # it waits to be shipped
        try:
            await self.start()
            values = (await self._fix_graph.aget_state(self._config(f"{whose}:run"))).values or {} if attempt is not None else {}
            if record := (values.get("arms") or {}).get("part"):
                done, words, _ = await self.executor.put_part_back(ns, record)
                if done:
                    await self._disarm(ns, record)
                logger.info("a test that is over had left something: %s", words)
            await self.executor.strip_mark(ns, target, mark)
        except Exception as exc:  # noqa: BLE001 - then the mark is still there, and whoever asks hears of it
            logger.warning("could not take the mark of a test that is over off %s: %s", kinds.where(ns, target), error_words(exc))

    async def _part_spread(self, kind: str, entity: str, e, cfg: CausalConfig):
        if kind == kinds.DEPLOYMENT:  # its pods are interchangeable: compared as copies are
            return await self.metrics.known_spread(entity, e.metric, warmup=cfg.warmup_seconds + 30.0,
                                                   window=float(e.within_seconds + e.sustain_seconds))
        return own_past(e.metric, await self.metrics.known_drift(entity, e.metric))

    async def production_lines(self, contract: FixContract) -> list[str]:
        """What saying yes to this fix changes in production, read from the cluster as it is now, one thing a line. Empty
        when it is tried on copies first."""
        ex = self.executor
        source = next((a for a in contract.actions if a.kind in AUTOMATABLE_KINDS), None)
        if ex is None or source is None:
            return []
        if source.kind is ActionKind.SCALE_DEPLOYMENT and (why := await self._wont_stick(contract)):
            return [f"It can't be tried here: {why}."]
        try:
            snapshots = {str(i): await ex.snapshot(a) for i, a in enumerate(contract.actions) if a.kind in AUTOMATABLE_KINDS}
            design, note = await self._choose_design(contract, snapshots)
        except WontStick as exc:
            return [f"It can't be tried here: {exc}."]
        except NoCopies as exc:
            return [f"It can't be tested here now, and nothing would start: the test copies are refused ({exc})."]
        except Exception as exc:  # noqa: BLE001 - whoever asks says the general rule instead
            logger.info("could not tell how %s would run: %s", contract.id, error_words(exc))
            return []
        self.memory.annotate(contract.id, "told", design or WHOLE)  # what somebody approves is the most that may happen
        if design == PART:
            return part_lines(await self.plan_part(contract), follows=contract.source != "agent")
        if design is not None:
            return []
        why = note.removeprefix("verification: before/after (").removesuffix(")")
        return [f"This changes the {kinds.noun(source.target)} {source.namespace}/{kinds.plain(source.target)} itself, all of its pods: "
                f"{why}.", "It is checked before and after, and undone if it does not help."]

    # ── on its way up ────────────────────────────────────────────────────

    async def _start_part(self, s: dict, contract: FixContract, events: list[dict]) -> dict:
        """Everything read and checked, and the clock in the cluster set, which has shown there that it can put the part back. The
        first write comes with the next step, when all of this has been kept."""
        ex = self.executor
        source = next(a for a in contract.actions if a.kind in AUTOMATABLE_KINDS)
        ns, target, plan = source.namespace, source.target, s["part"]
        entity = ex.arm_entity(ns, target)
        names = list(dict.fromkeys([e.metric for e in contract.expectations] + [a.metric for a in contract.abort_if]))
        record, armed = {}, False
        if left := (self.memory.get_attempt(contract.id).detail or {}).get("part_timer"):  # of a start that was put off
            await self._disarm(left["namespace"], left)
        try:
            record = await ex.prepare_part(
                ns, target, plan, lambda template: ex.changed_template(contract, s["snapshots"], template), mark=contract.id,
                timer=undo.new_id(), until=lambda patience: time.time() + HOLD_SECONDS + SLACK_SECONDS + self._part_lasts(
                    contract, {"plan": plan, "patience": patience}))
            if plan.get("back_alone"):  # else they were told that it only goes back from here
                # known before it is made: should this program die in the next moment, the clock is found and taken away again
                self.memory.annotate(contract.id, "part_timer", {"namespace": ns, "timer": record["timer"]})
                armed, why = await ex.arm_part(ns, record, time.time() + self._part_lasts(contract, record))
                if armed and (cannot := await self._timer_fails(ns, record)):
                    await self._disarm(ns, record)
                    return self._put_off(contract, plan, cannot, events)
        except Exception as exc:  # noqa: BLE001
            await self._disarm(ns, record)
            return {"claimed": True, "arms_deleted": True, "outcome": Outcome.FAILED_TO_APPLY.value, "events": events,
                    "detail": f"not applied: {error_words(exc)}; nothing was written"}
        if not armed and plan.get("back_alone"):  # the person was told that it goes back by itself
            await self._disarm(ns, record)
            return {"claimed": True, "arms_deleted": True, "outcome": Outcome.FAILED_TO_APPLY.value, "events": events,
                    "detail": f"not applied: the timer that puts it back could not be set in the cluster ({why}); nothing was written"}
        for hook in self.hooks:  # what keeps the cluster like Git would put the change back in the middle of the test
            if reason := await hook.before_apply(contract):
                await self._disarm(ns, record)
                return {"claimed": True, "arms_deleted": True, "outcome": Outcome.BLOCKED.value, "events": events,
                        "detail": f"not applied: {reason}"}
        await self._read_alike(contract, starting=True)  # what a pod was before is read as it will be during the test
        levels = {m: await self.metrics.read_levels(entity, m) for m in names} if record["kind"] != kinds.DEPLOYMENT else {}
        side = {"name": target, "existing": True}
        arms = {"design": PART, "namespace": ns, "source": target, "replicas": plan["size"], "part": record, "armed": armed,
                "treatment": {**side, "entity": pods_entity(ns, [])}, "control": {**side, "entity": pods_entity(ns, [])},
                "levels": levels, "tested": ex.part_fingerprint(record)}
        first = f"{plan['size']} of the {plan['of']} pods of {kinds.where(ns, target)}"
        events.append(_ev("part_started", f"{first} get the change first; {plan['beside']} others are restarted as they are",
                          contract_id=contract.id, design=PART))
        now, health = self._clock(), await self._health(contract)
        return {"claimed": True, "arms": arms, "canary_t0": now, "canary_ready_at": None, "part_moved": now, "events": events,
                "part_health": health.to_dict() if health else None,
                "baselines": {f"{contract.entity_id}|{m}": v for m in names if (v := await self.metrics.read(entity, m)) is not None},
                "series": {str(i): new_series() for i in range(len(contract.expectations))},
                "pods": {str(i): new_pods() for i in range(len(contract.expectations))}}

    async def _timer_fails(self, ns: str, record: dict) -> str:
        """Why the timer can't run in this cluster; "" once it has shown that it can. Asked before anything is changed: whoever is
        told that a change goes back by itself has to be able to count on it."""
        began = self._clock()
        while (waited := self._clock() - began) < TRIAL_SECONDS:
            state, why = await self.executor.timer_runs(ns, record, waited)
            if state != undo.CHECKING:
                return "" if state == undo.PROVEN else why
            await self._sleep(min(self.poll_interval, 3.0))
        return f"it has not run within {TRIAL_SECONDS / 60:.0f} minutes"

    def _put_off(self, contract: FixContract, plan: dict, why: str, events: list[dict]) -> dict:
        """Nothing was changed, and the fix still waits. Whoever says yes once more hears how it is here: without the timer."""
        said = f"the timer that would put it back can't run in this cluster: {why}"
        told = {k: plan.get(k) for k in ("back_alone", "stays")}
        self.memory.annotate(contract.id, "part_plan", {
            **plan, "back_alone": False, "stays": False, "missing": said, "no_timer": {
                "image": undo.kubectl_image(""), "told": told}})
        self.memory.put_off(contract.id)
        return {"result": "held", "events": events, "decision_reasons": [NOT_NOW], "detail": f"{said}. Nothing was started"}

    async def _disarm(self, ns: str, record: dict) -> None:
        """Take away what there is of the timer. What can't be reached now is gone when its last job has run."""
        for wait in (0.0, 2.0, 5.0) if record.get("timer") else ():
            if wait:
                await self._sleep(wait)
            try:
                return await self.executor.disarm_part(ns, record)
            except Exception as exc:  # noqa: BLE001
                logger.info("could not take the timer away: %s", error_words(exc))

    def _part_lasts(self, contract: FixContract, record: dict | None = None) -> float:
        """How long a part may be up at most, from now on; with ``record``, from before its first pod is replaced."""
        cfg = self.causal or CausalConfig()
        test = cfg.warmup_seconds + max(e.within_seconds + e.sustain_seconds for e in contract.expectations) + SLACK_SECONDS
        return test + (record["patience"] * (record["plan"]["size"] + record["plan"]["beside"]) if record else 0.0)

    async def _raise_part(self, s: dict, contract: FixContract) -> dict:
        """One look at a part on its way up."""
        arms, now = {**s["arms"]}, self._clock()
        record, ns = {**arms["part"], "steps": list(arms["part"]["steps"]), "pods": dict(arms["part"]["pods"])}, arms["namespace"]
        arms["part"], before = record, (list(record["steps"]), record.get("begun"))
        if ended := await self._part_gone_wrong(s, contract, coming_up=True):
            return ended
        try:
            up = await self.executor.advance_part(ns, record)
        except WontStick as exc:
            return {"arms": arms, "canary_verdict": "inconclusive", "detail": str(exc)}
        except Exception as exc:  # noqa: BLE001 - the API server may be away for a moment; patience has its end
            logger.warning("could not take the next step of the part test: %s", error_words(exc))
            up = False
        if up:
            for role, side in (("treatment", CHANGED), ("control", BESIDE)):
                arms[role] = {**arms[role], "entity": pods_entity(ns, [p["pod"] for p in record["pods"][side]])}
            await self._reschedule(ns, record, self._part_lasts(contract))
            return {"arms": arms, "canary_ready_at": now, "older": await self._part_apart(ns, record),
                    "pods": self._with_past(s["pods"], arms, contract), "events": [_ev(
                        "canary_ready", f"{_names(record, CHANGED)} with the change and {_names(record, BESIDE)} as before are ready",
                        contract_id=contract.id, arms={role: {"entity": arms[role]["entity"], "pods": len(record["pods"][side])}
                                                       for role, side in (("treatment", CHANGED), ("control", BESIDE))})]}
        running = await self._part_running(ns, record)
        moved = now if before != (record["steps"], record.get("begun")) or running != s.get("part_running") else s["part_moved"]
        said = record.get("waits") or (await self._part_trouble(ns, record) if now - moved > undo.STUCK_SECONDS else "")
        if now - moved > (undo.STUCK_SECONDS * 2 if " is in " in said else record["patience"]):
            return {"arms": arms, "canary_verdict": "inconclusive", "detail": (
                f"it had to wait for too long: {said}" if record.get("waits") else
                f"it did not come up: {said or 'its pods did not become ready in time'}")}
        return {"arms": arms, "part_moved": moved, "part_running": running}

    async def _part_running(self, ns: str, record: dict) -> str:
        """Which pods are there and ready, in one text: when it changes, the part got further."""
        try:
            pods = await self.executor._pods(ns, await self.executor._workload(ns, kinds.target(record["kind"], record["name"])))
        except Exception:  # noqa: BLE001
            return ""
        return " ".join(sorted(f"{p['metadata'].get('uid')}{'+' if kinds.is_ready(p) else '-'}" for p in pods))

    async def _part_trouble(self, ns: str, record: dict) -> str:
        try:
            return await self.executor.part_trouble(ns, record)
        except Exception as exc:  # noqa: BLE001
            return error_words(exc)

    async def _part_apart(self, ns: str, record: dict) -> float:
        try:
            return float(await self.executor.part_apart(ns, record))
        except Exception as exc:  # noqa: BLE001 - the test goes on; both groups were started one right after the other
            logger.info("could not read when the pods started: %s", error_words(exc))
            return 0.0

    async def _reschedule(self, ns: str, record: dict, seconds: float) -> bool:
        try:
            return bool(await self.executor.reschedule_part(ns, record, time.time() + seconds))
        except Exception as exc:  # noqa: BLE001
            logger.info("could not move the timer in the cluster: %s", error_words(exc))
            return False

    @staticmethod
    def _with_past(pods: dict, arms: dict, contract: FixContract) -> dict:
        """The readings to be, with what each pod read before the test. Pods that are all alike have no past of their own."""
        if arms["part"]["kind"] == kinds.DEPLOYMENT:
            return pods
        out = {}
        for i, e in enumerate(contract.expectations):
            levels = arms["levels"].get(e.metric) or {}
            out[str(i)] = {**pods[str(i)], "before": {
                side: {p["pod"]: levels[p["was"]] for p in arms["part"]["pods"][step] if p["was"] in levels}
                for side, step in (("changed", CHANGED), ("unchanged", BESIDE))}}
        return out

    # ── while it is compared ─────────────────────────────────────────────

    async def _part_gone_wrong(self, s: dict, contract: FixContract, coming_up: bool = False) -> dict | None:
        """What ends a test on a part at once: somebody changed the workload, more pods got the change than anybody agreed to, or
        the changed ones broke. ``coming_up``: not all of its pods run yet, and one that doesn't come up has its own time."""
        arms = s["arms"]
        record, where = arms["part"], kinds.where(arms["namespace"], arms["source"])
        try:
            seen = await self.executor.look_at_part(arms["namespace"], record)
        except Exception as exc:  # noqa: BLE001 - not readable just now
            logger.info("could not look at the part: %s", error_words(exc))
            return None
        if said := _what_happened(seen, record, where, coming_up):
            return {"canary_verdict": "inconclusive", "detail": said}
        if seen[CHANGED] and not seen[BESIDE] and not coming_up:
            return {"canary_verdict": HARM, "detail": f"{'; '.join(seen[CHANGED][:2])} since it has the change"}
        return None

    async def _part_side(self, arms: dict, role: str, metrics: list[str]) -> dict[str, float | None]:
        """One side's values, per pod where the metric adds pods up: the two groups need not be of the same size."""
        entity, n = arms[role]["entity"], len(arms["part"]["pods"][CHANGED if role == "treatment" else BESIDE])
        out = {}
        for m in metrics:
            value = await self.metrics.read(entity, m)
            out[m] = value / n if value is not None and m in SUMS and n else value
        return out

    @staticmethod
    def _fair(contract: FixContract, arms: dict, changed: dict, unchanged: dict) -> dict:
        """The changed side's values for the do-no-harm conditions. A pod that has always been slower than the others is not
        slowed down by the change: it is worse only when it is worse than the others and worse than it was next to them."""
        out = dict(changed)
        if arms["part"]["kind"] == kinds.DEPLOYMENT:
            return out
        for ab in contract.abort_if:
            levels = arms["levels"].get(ab.metric) or {}
            t, c = (_mean([levels[p["was"]] for p in arms["part"]["pods"][step] if p["was"] in levels]) for step in (CHANGED, BESIDE))
            value = changed.get(ab.metric)
            if value is None or not t or not c:
                continue
            expected = value * c / t
            out[ab.metric] = min(value, expected) if ab.comparator in (Comparator.RISE_PCT, Comparator.GT, Comparator.GE) else max(
                value, expected)
        return out

    # ── and then ─────────────────────────────────────────────────────────

    async def _end_part(self, s: dict, contract: FixContract, evidence_read: dict) -> dict:
        """Hold it, let the rest follow, or put it back; and say which."""
        arms, verdict, detail = s["arms"], s["canary_verdict"], s.get("detail", "")
        record, ns = arms["part"], arms["namespace"]
        good = verdict in (CONFIRMED, IMPROVED)
        plan = record["plan"]
        pods = f"{plan['size']} of {plan['of']} pods"
        update: dict = {"copy_evidence": evidence_read, "causal_detail": detail,
                        "evidence": (Evidence.CANARY if verdict == IMPROVED else Evidence.CAUSAL).value}
        about = {"kind": record["kind"], "name": record["name"], "of": plan["of"], "size": plan["size"], "beside": plan["beside"],
                 "changed": [p["pod"] for p in record["pods"][CHANGED]] or plan["changed"],
                 "unchanged": [p["pod"] for p in record["pods"][BESIDE]] or plan["unchanged"], "back_alone": arms["armed"]}
        events: list[dict] = []
        if good and contract.source != "agent":  # one yes was for all of it: the rest follows now
            return {**update, "causal_confirmed": True,
                    "held": {"arms": arms, "snapshots": s["snapshots"], "health": s.get("part_health")},
                    "part_info": {**about, "state": "shipped"}, "events": events}
        if good and await self._hold(contract, arms):
            until = time.time() + HOLD_SECONDS
            events.append(_ev("part_held", f"the change stays on {_names(record, CHANGED)} for {undo.human_duration(HOLD_SECONDS)}",
                              contract_id=contract.id))
            return {**update, "outcome": Outcome.CONFIRMED.value, "events": events, "arms_deleted": True,
                    "part_info": {**about, "state": "held", "until": until},
                    "detail": f"{'proven' if verdict == CONFIRMED else 'improved'} on {pods}: {detail}"}
        ok, words, state = await self._put_part_back(ns, record)
        events.append(_ev("canary_cleanup", words, contract_id=contract.id, ok=ok))
        outcome = (Outcome.CONFIRMED if good else
                   {REFUTED: Outcome.REFUTED, HARM: Outcome.ABORTED}.get(verdict, Outcome.INCONCLUSIVE))
        said = {CONFIRMED: f"proven on {pods}: ", IMPROVED: f"improved on {pods}: "}.get(verdict, f"on {pods}: ")
        return {**update, "outcome": outcome.value, "detail": f"{said}{detail}", "rollbacks": [words], "events": events,
                "arms_deleted": True, "undo_failed": "" if ok else words,
                "part_info": {**about, "state": state}}

    async def _hold(self, contract: FixContract, arms: dict) -> bool:
        """Leave a part that helped where it is for a while, so that shipping it only lets the rest follow. Only where that ends
        by itself, and at once when somebody else changes the workload: nobody's rollout waits for this one."""
        record, ns = arms["part"], arms["namespace"]
        if not arms["armed"] or not record["plan"].get("stays", True) or self._from_git(contract):
            return False
        try:
            seen = await self.executor.look_at_part(ns, record)
            if not seen["ours"] or not await self._reschedule(ns, record, HOLD_SECONDS):
                return False
            await self.executor.guard_part(ns, record, seen["generation"], HOLD_SECONDS + SLACK_SECONDS)
            return True
        except Exception as exc:  # noqa: BLE001 - then it goes back now, and shipping it is a rollout like any other
            logger.info("the part can't be left where it is: %s", error_words(exc))
            return False

    def _from_git(self, contract: FixContract) -> bool:
        """Whether this workload is shipped through its repository: then nothing is left in the cluster to be shipped."""
        return any(hook.manages(contract) for hook in self.hooks if hasattr(hook, "manages"))

    async def _put_part_back(self, ns: str, record: dict) -> tuple[bool, str, str]:
        """Everything as it was, and seen through until the pods run it. The timer in the cluster stays until then. (done, in
        words, what became of it)."""
        for left in reversed(range(max(1, int(AWAY_SECONDS / max(self.poll_interval, 0.001))))):
            ok, words, state = await self.executor.put_part_back(ns, record)
            if ok or state != "away" or not left:
                break
            await self._sleep(self.poll_interval)  # a connection that broke may be back in a moment
        if not ok:
            timer = record.get("owner") and state in ("away", "stuck")
            also = "; the timer in the cluster tries it too when its time is up" if timer else ""
            return False, f"{words}{also}", "elsewhere" if state == "elsewhere" else "stuck"
        lasts = max(BACK_SECONDS, 2 * record.get("patience", 0.0) * record["plan"]["size"])
        for _ in range(max(1, int(lasts / max(self.poll_interval, 0.001)))):
            try:
                if state in ("gone", "again") or await self.executor.part_is_back(ns, record):
                    break
            except Exception as exc:  # noqa: BLE001
                logger.info("could not see whether the part is back: %s", error_words(exc))
            await self._sleep(self.poll_interval)
        else:
            said = await self._part_trouble(ns, record)
            return False, f"{words}, but not all of its pods are ready again{': ' + said if said else ''}", "stuck"
        await self._disarm(ns, record)
        return True, words, state

    async def _part_still_up(self, values: dict) -> dict | None:
        """The part an interrupted run may have left on its pods. Whatever the run had written, the cluster says whether
        the change is still held there; once it has been let through to all pods, it is undone like any other."""
        arms = values.get("arms") if values.get("design") == PART else (values.get("held") or {}).get("arms")
        if not arms or values.get("arms_deleted"):
            return None
        if not (values.get("causal_confirmed") or values.get("held")):
            return arms
        try:
            return arms if (await self.executor.look_at_part(arms["namespace"], arms["part"]))["ours"] else None
        except Exception as exc:  # noqa: BLE001 - then the plain undo tries, and says what it could not do
            logger.warning("could not look at the part an interrupted run left: %s", error_words(exc))
            return None

    # ── a part that waits to be shipped ──────────────────────────────────

    async def held_part(self, contract_id: str) -> dict | None:
        """What a part that is still held needs to be shipped or put back: ``{"arms", "snapshots", "baselines", "health"}``.
        None when nothing is held, or no longer the way the test left it."""
        attempt = self.memory.get_attempt(contract_id)
        info = ((attempt.detail or {}).get("part") if attempt else None) or {}
        if info.get("state") != "held":
            return None
        await self.start()
        values = (await self._fix_graph.aget_state(self._config(f"{contract_id}:run"))).values or {}
        if not values.get("arms"):
            return None
        ns, record = values["arms"]["namespace"], values["arms"]["part"]
        try:
            seen = await self.executor.look_at_part(ns, record)
        except Exception as exc:  # noqa: BLE001 - away, or another cluster than the one of the test: nothing is known then
            logger.info("could not look at the held part: %s", error_words(exc))
            return None
        if seen["ours"] and not seen["more"]:
            return {"arms": values["arms"], "snapshots": values.get("snapshots") or {}, "baselines": values.get("baselines") or {},
                    "health": values.get("part_health")}
        ok, words, state = await self._put_part_back(ns, record)  # its time was up, or somebody has changed it: nothing may be left
        self.note_part(contract_id, state=state, **({} if ok else {"note": words}))
        return None

    def note_part(self, contract_id: str, **changed) -> None:
        attempt = self.memory.get_attempt(contract_id)
        if attempt is not None:
            self.memory.annotate(contract_id, "part", {**((attempt.detail or {}).get("part") or {}), **changed})

    async def drop_part(self, contract_id: str) -> str:
        """Put a held part back now, because somebody said no to shipping it. What was done, in words; "" when nothing was
        held."""
        held = await self.held_part(contract_id)
        if held is None:
            return ""
        ok, words, state = await self._put_part_back(held["arms"]["namespace"], held["arms"]["part"])
        self.note_part(contract_id, state=state, **({} if ok else {"note": words}))
        return words if ok else f"NOT UNDONE: {words}. Check the cluster by hand"

    async def settle_held(self) -> list[tuple[str, str]]:
        """Look after the parts whose time was up. The timer in the cluster has put them back; where it could not (no image, no
        room for its pod), this does. [(contract, what was done here)]."""
        out = []
        for contract_id in self.memory.held_parts():
            attempt = self.memory.get_attempt(contract_id)
            late = time.time() - float((((attempt.detail or {}).get("part") or {}) if attempt else {}).get("until") or 0)
            if late > SLACK_SECONDS:
                if words := await self.drop_part(contract_id):
                    out.append((contract_id, words))
                else:  # done by the timer; or its cluster is not the one that is connected here, and that can wait
                    info = (self.memory.get_attempt(contract_id).detail or {}).get("part") or {}
                    if info.get("state") == "held":
                        self.note_part(contract_id, looked=time.time(), **({"state": "due"} if late > FORGET_SECONDS else {}))
        return out


def _what_happened(seen: dict, record: dict, where: str, coming_up: bool) -> str:
    """What has come between a test and its workload (see ``PartsOnCluster.look_at_part``), and who did it only where that is
    known; "" when nothing has."""
    of, so = record["plan"]["of"], "so this says nothing about the change"
    also = f"{', '.join(seen['more'][:3])} got the change too"
    if seen["gone"]:
        return f"{where} was deleted while the test ran"
    if seen["again"]:
        return f"{where} was deleted and made again while the test ran, {so}"
    if seen["by_timer"]:
        return f"its time was up, and the timer in the cluster has put it back, {so}"
    if seen["back"]:
        return f"{where} was put back as it was while the test ran, and not by this test, {so}"
    if seen["ours"] and seen["more"]:
        return (f"{also}, and that is more than was agreed to: " + (
            "a node has joined, or one of the pods was started again" if record["kind"] == kinds.DAEMONSET else "it runs more pods now"))
    if seen["of"] != of and (coming_up or record["kind"] == kinds.STATEFULSET):
        return f"{where} runs {seen['of']} pods now and not {of} as when the test began, {so}"
    if not seen["ours"]:
        return f"{where} was changed by something else while the test ran, {so}" + (f"; {also}" if seen["more"] else "")
    if seen["lost"]:
        return (f"{', '.join(seen['lost'][:3])} was replaced by something else while the test ran, so the two groups can't be "
                "compared any more")
    return ""


def moved_words(metric: str, effect: float | None, plain: float | None) -> str:
    """Why a change that looks better one way is not called better."""
    return (f"its {metric.replace('_', ' ')} got {(effect or 0) * 100:.0f}% better than it used to be, but not better than on the pods "
            f"beside it ({(plain or 0) * 100:+.0f}%). Which pod does most of the work may have changed when they restarted, so this "
            "can't show that the change did it")


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _names(record: dict, step: str) -> str:
    names = [p["pod"] for p in record["pods"][step]]
    return ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")


__all__ = ["HOLD_SECONDS", "IMPROVED", "MOVED", "PART", "PartRun", "moved_words"]

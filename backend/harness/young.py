"""What a pod reads right after it has started says little about the change that restarted it.

A change to all pods of a workload at once leaves no unchanged pod to compare with: what the workload read before is all there
is. But a pod that has just started has not filled its caches yet. On real pods of two production clusters, a pod in the first
minutes after a release used at least 15% less memory than one had right before in 81% of releases, whatever was released.
Compared with what a pod read at the same age after the release before, that was 17%, and compared both ways 15%.

So where a change restarts the pods, their memory and CPU have to be better than right before the change, and better than they
were at the same age after their last start. If Prometheus does not know that start any more, lower memory shows nothing. That
is said before anything is changed.
"""

from __future__ import annotations

import logging

from .contract import ActionKind, FixContract, holds
from .masking import error_words

logger = logging.getLogger(__name__)

SHOWS_AGE = frozenset({"memory_usage", "memory_working_set"})  # lower after every start
MOVES_AFTER_START = SHOWS_AGE | {"cpu_usage"}
# the changes that replace pods for another reason than to have them replaced
REPLACES = frozenset({ActionKind.PATCH_MEMORY_LIMIT, ActionKind.PATCH_CONTAINER, ActionKind.ROLLBACK_DEPLOYMENT,
                      ActionKind.PATCH_SCHEDULING, ActionKind.PATCH_CONFIGMAP})
YOUNG = 60.0  # seconds: younger than this a pod reads anything, and no test looks

BETTER, NOT_BETTER, NOT_KNOWN, NOT_YET = "better", "not better", "not known", "not yet"


class YoungPods:
    """What ``FixHarness`` does where a change restarts every pod of a workload."""

    async def _by_its_clock(self) -> float:
        """The time of day in the cluster, which its pods' starts are written down in."""
        clock = getattr(self.executor, "cluster_time", None)
        return await clock(self._wall()) if clock is not None else self._wall()

    async def _starts(self, contract: FixContract) -> dict[str, float] | None:
        """{pod: when it began to run}, right before a change that restarts them all. None where that is of no interest:
        nothing is claimed that a restart moves, the pods are not replaced, or none of them runs."""
        look, action = getattr(self.executor, "started", None), next((a for a in contract.actions if a.kind in REPLACES), None)
        if look is None or action is None or not hasattr(self.metrics, "read_pods_ago") or not any(
                e.metric in MOVES_AFTER_START and e.entity_id in (None, contract.entity_id) for e in contract.expectations):
            return None
        try:
            return await look(action.namespace, action.target) or None
        except Exception as exc:  # noqa: BLE001
            logger.info("could not read when the pods started: %s", error_words(exc))
            return None

    async def _settled_starts(self, contract: FixContract) -> dict[str, float] | None:
        """``_starts``, once every pod is old enough to be measured by."""
        starts = await self._starts(contract)
        left = YOUNG - (await self._by_its_clock() - max(starts.values())) if starts else 0.0
        if left <= 0:
            return starts
        left = min(left, YOUNG)
        self._emit("settling", f"a pod has only just started, and what it uses says nothing yet: waiting {left:.0f}s before the change",
                   contract_id=contract.id, incident_id=contract.incident_id)
        await self._sleep(left)
        return await self._starts(contract)

    async def _beats_last_start(self, contract: FixContract, e, starts: dict[str, float], value: float) -> tuple[str, float | None]:
        """Whether a reading is also better than the workload's was when its pods were last as old as they are now, and what
        that was, in the metric's own unit."""
        action = next(a for a in contract.actions if a.kind in REPLACES)
        entity = e.entity_id or contract.entity_id
        try:
            now = await self.executor.started(action.namespace, action.target)
            if not now or any(began <= starts.get(pod, 0.0) + 1.0 for pod, began in now.items()):
                return NOT_YET, None  # some still run what they ran before
            began = sum(now.values()) / len(now)
            old = await self._by_its_clock() - began
            if old < YOUNG:
                return NOT_YET, None  # in its first seconds a pod reads anything
            level = _mean((await self.metrics.read_pods(entity, e.metric)).values())
            then, younger = [], False
            for pod, start in starts.items():
                if old >= began - start:
                    younger = True  # it was replaced before it got as old as the new ones are now
                elif (read := (await self.metrics.read_pods_ago(entity, e.metric, began - start)).get(pod)) is not None:
                    then.append(read)
        except Exception as exc:  # noqa: BLE001 - not readable just now: the next look tries again
            logger.info("could not compare with the last start: %s", error_words(exc))
            return NOT_KNOWN, None
        if not then or not level:
            return (BETTER if younger else NOT_KNOWN), None  # then right before the change is the fair measure
        was = value * _mean(then) / level
        better = holds(e.comparator, e.value, value, was) if e.comparator.is_relative else not holds(e.comparator, e.value, was, None)
        return (BETTER if better else NOT_BETTER), was

    async def shows_nothing(self, contract: FixContract) -> str:
        """Why changing the whole workload could not show what this fix claims, or "". Asked before anything is changed."""
        starts = await self._starts(contract)
        for e in contract.expectations if starts else []:
            if e.metric not in SHOWS_AGE:
                continue
            entity = e.entity_id or contract.entity_id
            try:
                for pod, start in starts.items():
                    age = await self._by_its_clock() - start
                    if age <= e.within_seconds or (await self.metrics.read_pods_ago(entity, e.metric, age - YOUNG)).get(pod) is not None:
                        return ""
            except Exception as exc:  # noqa: BLE001 - then trying shows it
                logger.info("could not look for the last start: %s", error_words(exc))
                return ""
            return (f"{e.metric.replace('_', ' ').capitalize()} is lower after every restart, and Prometheus has no reading from after "
                    "the last one to compare with, so this claim can't be checked")
        return ""


def _mean(values) -> float:
    values = list(values)
    return sum(values) / len(values) if values else 0.0

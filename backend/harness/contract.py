"""Fix contracts: the unit of work in the Sniffdog harness.

A fix is not a patch, it is a falsifiable experiment. A contract states what we
believe is wrong (hypothesis), what we will change (actions), and what the
telemetry must do afterwards (expectations, with deadlines).  If the telemetry
does not follow the prediction the hypothesis is refuted and the change is rolled
back, so every attempt produces a labelled outcome the memory can learn from.

The pydantic models double as the JSON schema a fine-tuned model is constrained
to when it proposes fixes (see ``ModelProposalSet``).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from enum import Enum
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.alias_generators import to_camel


class ActionKind(str, Enum):
    RESTART_DEPLOYMENT = "restart_deployment"
    SCALE_DEPLOYMENT = "scale_deployment"
    PATCH_MEMORY_LIMIT = "patch_memory_limit"
    PATCH_CONTAINER = "patch_container"  # another agent's change: image / env / resources of one container
    ROLLBACK_DEPLOYMENT = "rollback_deployment"  # back to an earlier revision's pod template
    PATCH_SCHEDULING = "patch_scheduling"  # nodeSelector / tolerations / affinity
    PATCH_STRATEGY = "patch_strategy"  # how a rollout replaces pods
    PATCH_SERVICE = "patch_service"  # the selector or target ports of the workload's Service
    PATCH_CONFIGMAP = "patch_configmap"  # entries of a ConfigMap only this workload reads
    PATCH_NETWORKPOLICY = "patch_networkpolicy"  # the rules of a policy that selects only this workload
    PATCH_QUOTA = "patch_quota"  # raise a limit of the namespace's ResourceQuota
    NOTIFY = "notify"
    MANUAL = "manual"  # needs a human; the harness will not execute it


# the changes fix memory may approve on its own when autonomy is configured; everything else always needs a person
SELF_APPROVABLE_KINDS = frozenset(
    {ActionKind.RESTART_DEPLOYMENT, ActionKind.SCALE_DEPLOYMENT, ActionKind.PATCH_MEMORY_LIMIT,
     ActionKind.PATCH_CONTAINER, ActionKind.NOTIFY}
)
AUTOMATABLE_KINDS = frozenset(
    {ActionKind.RESTART_DEPLOYMENT, ActionKind.SCALE_DEPLOYMENT, ActionKind.PATCH_MEMORY_LIMIT,
     ActionKind.PATCH_CONTAINER, ActionKind.ROLLBACK_DEPLOYMENT, ActionKind.PATCH_SCHEDULING,
     ActionKind.PATCH_STRATEGY, ActionKind.PATCH_SERVICE, ActionKind.PATCH_CONFIGMAP, ActionKind.PATCH_NETWORKPOLICY,
     ActionKind.PATCH_QUOTA}
)
# changes that cannot be put on a copy first: they are applied, checked, and undone when they do not help
COPY_UNTESTABLE_KINDS = frozenset({ActionKind.PATCH_STRATEGY, ActionKind.PATCH_SERVICE, ActionKind.PATCH_CONFIGMAP,
                                   ActionKind.PATCH_NETWORKPOLICY, ActionKind.PATCH_QUOTA})

HEALTH = "health"  # not a metric series: whether the workload is healthy, as the Kubernetes API says
HEALTH_SUSTAIN = 60
_QUANTITY = re.compile(r"^[0-9]+(\.[0-9]+)?(m|Mi|Gi|Ki)?$")


class _Typed(BaseModel):
    # either spelling is understood: an agent reads objects as Kubernetes writes them (matchLabels, ipBlock)
    model_config = ConfigDict(extra="forbid", alias_generator=to_camel, populate_by_name=True)


class HttpGet(_Typed):
    """A probe against the pod itself. There is deliberately no ``host``: a probe is made by the node."""

    path: str = Field(default="/", max_length=1024)
    port: int | str
    scheme: Literal["HTTP", "HTTPS"] = "HTTP"


class Probe(_Typed):
    exec: list[str] | None = Field(default=None, min_length=1, max_length=50)
    http_get: HttpGet | None = None
    tcp_port: int | str | None = None
    grpc_port: int | None = None
    initial_delay_seconds: int | None = Field(default=None, ge=0, le=3600)
    period_seconds: int | None = Field(default=None, ge=1, le=3600)
    timeout_seconds: int | None = Field(default=None, ge=1, le=300)
    failure_threshold: int | None = Field(default=None, ge=1, le=100)
    success_threshold: int | None = Field(default=None, ge=1, le=100)

    @model_validator(mode="before")
    @classmethod
    def _as_kubernetes_writes_it(cls, data):
        if isinstance(data, dict):
            data = dict(data)
            if isinstance(data.get("exec"), dict):
                data["exec"] = data["exec"].get("command")
            for theirs, ours in (("tcpSocket", "tcp_port"), ("grpc", "grpc_port")):
                if isinstance(data.get(theirs), dict):
                    data[ours] = data.pop(theirs).get("port")
        return data

    @model_validator(mode="after")
    def _one_handler(self) -> "Probe":
        if sum(x is not None for x in (self.exec, self.http_get, self.tcp_port, self.grpc_port)) != 1:
            raise ValueError("a probe needs exactly one of exec, http_get, tcp_port or grpc_port")
        return self

    def spec(self) -> dict:
        """The probe as the Kubernetes API takes it."""
        if self.exec is not None:
            out: dict = {"exec": {"command": list(self.exec)}}
        elif self.http_get is not None:
            get = self.http_get
            out = {"httpGet": {"path": get.path, "port": get.port,
                               **({"scheme": get.scheme} if get.scheme != "HTTP" else {})}}
        elif self.tcp_port is not None:
            out = {"tcpSocket": {"port": self.tcp_port}}
        else:
            out = {"grpc": {"port": self.grpc_port}}
        for name, key in (("initial_delay_seconds", "initialDelaySeconds"), ("period_seconds", "periodSeconds"),
                          ("timeout_seconds", "timeoutSeconds"), ("failure_threshold", "failureThreshold"),
                          ("success_threshold", "successThreshold")):
            if getattr(self, name) is not None:
                out[key] = getattr(self, name)
        return out


class Toleration(_Typed):
    key: str | None = Field(default=None, max_length=317)
    operator: Literal["Equal", "Exists"] = "Equal"
    value: str | None = Field(default=None, max_length=63)
    effect: Literal["NoSchedule", "PreferNoSchedule", "NoExecute"] | None = None
    toleration_seconds: int | None = Field(default=None, ge=0)

    def spec(self) -> dict:
        out = {"key": self.key, "operator": self.operator, "value": self.value, "effect": self.effect,
               "tolerationSeconds": self.toleration_seconds}
        return {k: v for k, v in out.items() if v is not None}


_AFFINITY = frozenset({"nodeAffinity", "podAffinity", "podAntiAffinity"})


class SchedulingPatch(_Typed):
    """Where the pods may run. Left out means unchanged."""

    node_selector: dict[str, str | None] = Field(default_factory=dict)  # None removes that label
    tolerations: list[Toleration] | None = Field(default=None, max_length=20)  # the whole list; [] removes them
    affinity: dict | None = None  # the whole affinity; {} removes it

    @model_validator(mode="after")
    def _check(self) -> "SchedulingPatch":
        if not self.node_selector and self.tolerations is None and self.affinity is None:
            raise ValueError("the scheduling change changes nothing: give node_selector, tolerations or affinity")
        if self.affinity and set(self.affinity) - _AFFINITY:
            raise ValueError(f"affinity takes {', '.join(sorted(_AFFINITY))}")
        return self


class StrategyPatch(_Typed):
    type: Literal["RollingUpdate", "Recreate"]
    max_surge: int | str | None = None
    max_unavailable: int | str | None = None

    @field_validator("max_surge", "max_unavailable", mode="after")
    @classmethod
    def _number(cls, v):
        """The server takes "25%" as text, but a plain count only as a number."""
        return int(v) if isinstance(v, str) and v.isdigit() else v

    @model_validator(mode="after")
    def _check(self) -> "StrategyPatch":
        values = (self.max_surge, self.max_unavailable)
        if self.type == "Recreate" and any(v is not None for v in values):
            raise ValueError("Recreate takes no max_surge or max_unavailable")
        for v in values:
            if v is not None and not re.fullmatch(r"\d{1,4}%?", str(v)):
                raise ValueError(f"'{v}' is not a number of pods or a percentage")
        if all(v is not None and str(v).rstrip("%") == "0" for v in values):
            raise ValueError("max_surge and max_unavailable cannot both be 0")
        return self

    def spec(self) -> dict:
        if self.type == "Recreate":
            return {"type": "Recreate"}
        rolling = {k: v for k, v in (("maxSurge", self.max_surge), ("maxUnavailable", self.max_unavailable))
                   if v is not None}
        return {"type": "RollingUpdate", **({"rollingUpdate": rolling} if rolling else {})}


class PortTarget(_Typed):
    """Where one existing port of a Service sends its traffic."""

    port: int = Field(ge=1, le=65535)
    target_port: int | str
    protocol: Literal["TCP", "UDP", "SCTP"] | None = None  # needed where two protocols share the number


class ServicePatch(_Typed):
    """The selector (replaced as a whole) or the target of existing ports. Never its type or what it exposes."""

    name: str = Field(min_length=1, max_length=63)
    selector: dict[str, str] | None = Field(default=None, min_length=1)
    ports: list[PortTarget] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def _check(self) -> "ServicePatch":
        if self.selector is None and not self.ports:
            raise ValueError("the service change changes nothing: give selector or ports")
        for p in self.ports:
            if isinstance(p.target_port, int) and not 1 <= p.target_port <= 65535:
                raise ValueError("target_port must be a port number or a port's name")
        return self


class ConfigMapPatch(_Typed):
    name: str = Field(min_length=1, max_length=253)
    data: dict[str, str | None] = Field(min_length=1, max_length=20)  # None removes the entry
    restart: bool | None = None  # restart the pods so they read it; None: when they read it as settings


class LabelSelector(_Typed):
    match_labels: dict[str, str] | None = None
    match_expressions: list[dict] | None = None


class IpBlock(_Typed):
    cidr: str
    except_: list[str] | None = Field(default=None, alias="except")


class Peer(_Typed):
    pod_selector: LabelSelector | None = None
    namespace_selector: LabelSelector | None = None
    ip_block: IpBlock | None = None


class PolicyPort(_Typed):
    port: int | str | None = None
    protocol: Literal["TCP", "UDP", "SCTP"] | None = None
    end_port: int | None = None


class IngressRule(_Typed):
    from_: list[Peer] | None = Field(default=None, alias="from")
    ports: list[PolicyPort] | None = None


class EgressRule(_Typed):
    to: list[Peer] | None = None
    ports: list[PolicyPort] | None = None


class NetworkPolicyPatch(_Typed):
    """The rules of one direction or both, each replaced as a whole. Which pods it selects is never changed."""

    name: str = Field(min_length=1, max_length=253)
    ingress: list[IngressRule] | None = Field(default=None, max_length=20)
    egress: list[EgressRule] | None = Field(default=None, max_length=20)

    @model_validator(mode="after")
    def _check(self) -> "NetworkPolicyPatch":
        if self.ingress is None and self.egress is None:
            raise ValueError("the policy change changes nothing: give ingress or egress")
        return self

    def spec_values(self) -> dict:
        """The rules as the Kubernetes API takes them."""
        return {name: [r.model_dump(by_alias=True, exclude_none=True) for r in rules]
                for name, rules in (("ingress", self.ingress), ("egress", self.egress)) if rules is not None}


_HARD = re.compile(r"^[0-9]+(\.[0-9]+)?(m|k|M|G|T|Ki|Mi|Gi|Ti)?$")


class QuotaPatch(_Typed):
    name: str = Field(min_length=1, max_length=253)
    hard: dict[str, str] = Field(min_length=1, max_length=10)

    @model_validator(mode="after")
    def _check(self) -> "QuotaPatch":
        for key, value in self.hard.items():
            if not _HARD.match(value):
                raise ValueError(f"hard.{key}='{value}' is not a Kubernetes quantity")
        return self


class ContainerPatch(BaseModel):
    """What may change in one container: its image, env vars (None = unset), requests/limits, command, args and
    probes."""

    container: str = Field(min_length=1, max_length=63)
    image: str | None = None
    env: dict[str, str | None] = Field(default_factory=dict)
    resources: dict[Literal["requests", "limits"], dict[Literal["cpu", "memory"], str]] = Field(default_factory=dict)
    command: list[str] | None = Field(default=None, max_length=100)  # None: unchanged; []: the image's own
    args: list[str] | None = Field(default=None, max_length=100)
    probes: dict[Literal["readiness", "liveness", "startup"], Probe | None] = Field(default_factory=dict)

    @property
    def beyond_git(self) -> bool:
        """Whether it changes something the GitOps writer does not know how to write."""
        return self.command is not None or self.args is not None or bool(self.probes)

    @model_validator(mode="after")
    def _check(self) -> "ContainerPatch":
        if not (self.image or self.env or any(self.resources.values()) or self.beyond_git):
            raise ValueError(f"the patch for container '{self.container}' changes nothing: give image, env, resources, "
                             "command, args or probes")
        for section, values in self.resources.items():
            for name, qty in values.items():
                if not _QUANTITY.match(qty):
                    raise ValueError(f"resources.{section}.{name}='{qty}' is not a Kubernetes quantity (e.g. 512Mi, 250m)")
        return self


class Action(BaseModel):
    kind: ActionKind
    target: str = Field(min_length=1, max_length=253, description="Deployment name (or channel for notify)")
    namespace: str = "default"
    params: dict[str, int | float | str | bool] = Field(default_factory=dict)
    description: str = ""
    container_patch: ContainerPatch | None = None
    scheduling: SchedulingPatch | None = None
    strategy: StrategyPatch | None = None
    service: ServicePatch | None = None
    configmap: ConfigMapPatch | None = None
    network_policy: NetworkPolicyPatch | None = None
    quota: QuotaPatch | None = None

    @property
    def object_patch(self) -> ServicePatch | ConfigMapPatch | NetworkPolicyPatch | QuotaPatch | None:
        """The change to an object beside the Deployment; ``target`` stays the workload it is made for."""
        return self.service or self.configmap or self.network_policy or self.quota

    @property
    def self_approvable(self) -> bool:
        """Whether earned autonomy may run it without a person."""
        return self.kind in SELF_APPROVABLE_KINDS and not (self.container_patch and self.container_patch.beyond_git)

    @model_validator(mode="after")
    def _check_params(self) -> "Action":
        p = self.params
        for kind, name in ((ActionKind.PATCH_CONTAINER, "container_patch"), (ActionKind.PATCH_SCHEDULING, "scheduling"),
                           (ActionKind.PATCH_STRATEGY, "strategy"), (ActionKind.PATCH_SERVICE, "service"),
                           (ActionKind.PATCH_CONFIGMAP, "configmap"),
                           (ActionKind.PATCH_NETWORKPOLICY, "network_policy"), (ActionKind.PATCH_QUOTA, "quota")):
            if (self.kind is kind) != (getattr(self, name) is not None):
                raise ValueError(f"{kind.value} needs {name}, and only {kind.value} may have one")
        if self.kind is ActionKind.SCALE_DEPLOYMENT:
            has_delta, has_abs = "delta" in p, "replicas" in p
            if has_delta == has_abs:
                raise ValueError("scale_deployment needs exactly one of params.delta or params.replicas")
            key = "delta" if has_delta else "replicas"
            if isinstance(p[key], bool) or not isinstance(p[key], int):
                raise ValueError(f"params.{key} must be an integer")
            if key == "replicas" and p[key] < 0:
                raise ValueError("params.replicas must be >= 0")
        elif self.kind is ActionKind.ROLLBACK_DEPLOYMENT:
            for key in ("revision", "from_revision"):
                if key in p and (isinstance(p[key], bool) or not isinstance(p[key], int) or p[key] < 1):
                    raise ValueError(f"params.{key} must be a revision number (1 or more)")
        elif self.kind is ActionKind.PATCH_MEMORY_LIMIT:
            pct = p.get("increase_pct")
            if isinstance(pct, bool) or not isinstance(pct, (int, float)) or not 0 < pct <= 100:
                raise ValueError("patch_memory_limit needs params.increase_pct in (0, 100]")
        return self


class Comparator(str, Enum):
    LT = "lt"
    LE = "le"
    GT = "gt"
    GE = "ge"
    DROP_PCT = "drop_pct"  # fell by >= value % relative to the pre-fix baseline
    RISE_PCT = "rise_pct"  # rose by >= value % relative to the pre-fix baseline

    @property
    def is_relative(self) -> bool:
        return self in (Comparator.DROP_PCT, Comparator.RISE_PCT)


def holds(comparator: Comparator, value: float, observed: float, baseline: float | None) -> bool:
    """Does ``observed`` satisfy ``comparator value`` (relative ones vs. ``baseline``)?"""
    if comparator is Comparator.LT:
        return observed < value
    if comparator is Comparator.LE:
        return observed <= value
    if comparator is Comparator.GT:
        return observed > value
    if comparator is Comparator.GE:
        return observed >= value
    if baseline is None:
        return False
    denom = max(abs(baseline), 1e-9)
    if comparator is Comparator.DROP_PCT:
        return (baseline - observed) / denom * 100.0 >= value
    return (observed - baseline) / denom * 100.0 >= value  # RISE_PCT


class Expectation(BaseModel):
    """A prediction the telemetry must satisfy for the hypothesis to stand."""

    metric: str = Field(min_length=1)
    comparator: Comparator
    value: float
    within_seconds: int = Field(ge=1, le=3600, description="Deadline for the condition to first hold")
    sustain_seconds: int = Field(default=0, ge=0, le=900, description="Then it must keep holding this long")
    entity_id: str | None = None  # defaults to the incident entity

    @model_validator(mode="after")
    def _health_means_healthy(self) -> "Expectation":
        if self.metric == HEALTH:  # the Kubernetes API's own view: healthy, and staying so
            self.comparator, self.value = Comparator.LE, 0
            self.sustain_seconds = max(self.sustain_seconds, HEALTH_SUSTAIN)
        return self


class AbortCondition(BaseModel):
    """If this becomes true after the grace period the change is rolled back immediately."""

    metric: str = Field(min_length=1)
    comparator: Comparator
    value: float
    grace_seconds: int = Field(default=0, ge=0, le=900)
    entity_id: str | None = None

    @model_validator(mode="after")
    def _not_health(self) -> "AbortCondition":
        if self.metric == HEALTH:
            raise ValueError("health is watched by itself: it is not an abort condition")
        return self


Source = Literal["memory", "runbook", "model", "human", "agent", "rule"]  # rule: a cluster check showed the repair
Risk = Literal["low", "medium", "high"]


class Outcome(str, Enum):
    CONFIRMED = "confirmed"  # expectations held: hypothesis supported
    REFUTED = "refuted"  # deadline passed with data and the expectation did not hold
    ABORTED = "aborted"  # abort condition tripped: the change made things worse
    INCONCLUSIVE = "inconclusive"  # telemetry vanished: nothing can be concluded
    BLOCKED = "blocked"  # policy / unverifiable / needs human, never applied
    FAILED_TO_APPLY = "failed_to_apply"
    REJECTED = "rejected"  # a human said no


# Outcomes that count as a real trial of the hypothesis (and so feed memory statistics).
TRIAL_OUTCOMES = frozenset({Outcome.CONFIRMED, Outcome.REFUTED, Outcome.ABORTED})


class Evidence(str, Enum):
    SIMULATED = "simulated"  # nothing real was changed; never counted as learning by default
    CANARY = "canary"  # a real change was applied and observed against real telemetry (before/after)
    CAUSAL = "causal"  # a controlled canary: treatment vs control arms under the same traffic
    HUMAN = "human"  # an operator applied the fix and attested recovery (no telemetry verdict)


REAL_EVIDENCE = frozenset({Evidence.CANARY, Evidence.CAUSAL})  # a real change judged on real telemetry


class FixContract(BaseModel):
    id: str = Field(default_factory=lambda: "fc_" + uuid.uuid4().hex[:12])
    incident_id: str = ""
    entity_id: str = ""
    failure_type: str = ""
    hypothesis: str = Field(min_length=3)
    rationale: str = ""
    source: Source = "runbook"
    source_ref: str = ""
    actions: list[Action] = Field(min_length=1, max_length=5)
    expectations: list[Expectation] = Field(min_length=1, max_length=5)
    abort_if: list[AbortCondition] = Field(default_factory=list, max_length=5)
    risk: Risk = "medium"
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    @model_validator(mode="after")
    def _rollback_alone(self) -> "FixContract":
        kinds = [a.kind for a in self.actions if a.kind in AUTOMATABLE_KINDS]
        if ActionKind.ROLLBACK_DEPLOYMENT in kinds and len(kinds) > 1:
            raise ValueError("a rollback replaces the whole pod template: propose it on its own")
        return self

    @model_validator(mode="after")
    def _one_claim_a_metric(self) -> "FixContract":
        names = [e.metric for e in self.expectations]
        if len(set(names)) < len(names):  # the verdict, the proof and the receipt are kept per metric: the second claim would be lost
            raise ValueError("two expectations about the same metric: put them in one, or pick the stricter")
        return self

    @property
    def fix_class(self) -> str:
        kinds = "+".join(sorted({a.kind.value for a in self.actions}))
        return f"{self.failure_type or 'unknown'}:{kinds}"

    @property
    def copy_testable(self) -> bool:
        """Whether every change can be tried on a copy before the workload itself is touched."""
        return not any(a.kind in COPY_UNTESTABLE_KINDS for a in self.actions)

    @property
    def health_only(self) -> bool:
        """Judged on Kubernetes health alone."""
        return all(e.metric == HEALTH for e in self.expectations)

    @property
    def needs_human_step(self) -> bool:
        return any(a.kind is ActionKind.MANUAL for a in self.actions)

    def observed_metrics(self) -> list[tuple[str, str]]:
        """Every (entity_id, metric) the verdict depends on."""
        seen: list[tuple[str, str]] = []
        for item in [*self.expectations, *self.abort_if]:
            key = (item.entity_id or self.entity_id, item.metric)
            if key not in seen:
                seen.append(key)
        return seen

    def summary(self) -> str:
        acts = ", ".join(f"{a.kind.value}({a.target})" for a in self.actions)
        exps = "; ".join(
            f"{e.metric} {e.comparator.value} {e.value:g} within {e.within_seconds}s" for e in self.expectations
        )
        return f"{acts} -> expect {exps}"


class ModelProposal(BaseModel):
    """What a model is asked to emit. Server-assigned fields (id, incident...) are excluded."""

    hypothesis: str = Field(min_length=3)
    rationale: str = ""
    actions: list[Action] = Field(min_length=1, max_length=5)
    expectations: list[Expectation] = Field(min_length=1, max_length=5)
    abort_if: list[AbortCondition] = Field(default_factory=list, max_length=5)
    risk: Risk = "medium"
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)

    def to_contract(self, *, incident_id: str, entity_id: str, failure_type: str, source_ref: str) -> FixContract:
        return FixContract(
            incident_id=incident_id,
            entity_id=entity_id,
            failure_type=failure_type,
            source="model",
            source_ref=source_ref,
            **self.model_dump(),
        )


class ModelProposalSet(BaseModel):
    proposals: list[ModelProposal] = Field(min_length=1, max_length=5)


def model_output_schema() -> dict:
    """JSON schema for constrained decoding (vLLM guided JSON / OpenAI json_schema)."""
    return ModelProposalSet.model_json_schema()

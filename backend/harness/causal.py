"""Causal verification of a fix: a controlled canary, judged sequentially.

A before/after check cannot tell "the fix worked" from "traffic dropped at 3am", an upstream
recovering, or a cache warming up. A causal canary runs the change on a *treatment* arm and
compares it with a *control* arm that serves the same traffic at the same time, so anything
that moves both arms cancels out of the comparison.

Designs (``choose_design``):

``two_arm``        Pod-template changes (e.g. a memory limit). Two fresh clone Deployments behind
                   the same Service labels: treatment (changed) and baseline (unchanged). Both are
                   fresh, so "pods were just restarted" cannot pass for "the change worked" (the
                   fresh-baseline practice from Kayenta's canary analysis).
``fresh_vs_aged``  Restarts. A fresh clone of the unchanged template vs the untouched existing pods:
                   "fresh vs aged" is exactly the restart hypothesis.
(none)             Capacity changes alter every pod's load, so they cannot be split between pods;
                   they keep the before/after check and are recorded as weaker evidence.

What counts as evidence: pods, not readings. Two pods of one version differ by themselves for as long as they live,
so a thousand readings from one pod are still one pod. When the metric can be read pod by pod, each pod's own average
is one observation and the two sides are compared as groups of pods (``judge_pods``), the way a trial that assigns
whole hospitals counts hospitals and not patients. The early looks are held to a stricter bar, so stopping early does
not inflate false confirmations. The test below is what remains when a side can only be read as a whole.

Test for a side read as a whole: per poll, the paired difference ``treatment - control`` is accumulated into batch means
(blunting the autocorrelation of rate()-smoothed series), and a normal-mixture confidence
sequence (Robbins 1970; Howard et al. 2021) bounds the mean difference. A confidence sequence is
valid at every look simultaneously, so the harness may judge after each poll and stop early
without inflating false confirmations, the "peeking" problem of fixed-sample canary checks. The
noise scale is a plug-in estimate with a floor, as in production sequential A/B testing.

A fix whose effect builds up (it stops a leak: the control keeps growing, the treatment stays flat) makes
the gap a trend, not a level, and a test of the mean gap over the window is both too noisy (the trend reads
as autocorrelation) and too pessimistic (the early gap is smaller than the gap now). So the verdict also
runs a growth test: a straight line is fitted to the gap and the benefit is read at the latest observation,
with a time-uniform interval (a Gaussian-mixture confidence ellipsoid for the line's two coefficients,
Abbasi-Yadkori et al. 2011). The two tests share the 5% error budget (``CausalConfig.trend_share``): a
confirmation, a refutation or a harm verdict needs one of them to be at its own stricter level. Under no
effect both arms have the same dynamics, so the gap has no level and no trend and neither test fires.

Everything here is pure and works on JSON-able dicts, so a verdict in progress lives in the
fix graph's checkpointed state and survives a restart.
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import asdict, dataclass

from .contract import AUTOMATABLE_KINDS, AbortCondition, ActionKind, Comparator, FixContract, holds
from .spread import Spread, early_alpha, half_width, pooled, tilt, typical_gap, unknown

TWO_ARM = "two_arm"
FRESH_VS_AGED = "fresh_vs_aged"

CONTINUE, CONFIRMED, REFUTED, HARM = "continue", "confirmed", "refuted", "harm"


@dataclass(frozen=True)
class CausalConfig:
    alpha: float = 0.05  # error rate of the confidence sequence, over the whole observation
    replicas: int = 0  # pods per arm; 0 = chosen from how much the service's own pods differ and what is claimed
    batch_seconds: float = 60.0  # polls are grouped into batches at least this long
    warmup_seconds: float = 30.0  # ignore start-up transients of fresh pods
    ready_timeout_seconds: float = 300.0
    patience_seconds: float = 120.0  # after this long the copies that did start are judged without the others
    health_soak_seconds: float = 90.0  # a health comparison: the changed copy stays healthy this long
    min_batches: int = 3
    harm_margin: float = 0.10  # treatment confidently >10% worse than control: abort
    min_effect: float = 0.02  # smallest relative benefit worth confirming when none is predicted
    noise_floor: float = 0.005  # relative noise floor: constant series must not look infinitely precise
    target_batches: int = 10  # the mixture boundary is tightest around this many batches
    trend_share: float = 0.4  # share of alpha spent on the growth test; the mean test keeps the rest

    def __post_init__(self) -> None:
        if not 0.0 < self.trend_share < 1.0:
            raise ValueError("trend_share must be between 0 and 1: both tests spend part of alpha")

    def batch_size(self, poll_interval: float) -> int:
        return max(1, math.ceil(self.batch_seconds / max(poll_interval, 1e-9)))


def choose_design(contract: FixContract) -> str | None:
    """Which controlled design can test this contract, or None when it is not splittable."""
    automatable = [a for a in contract.actions if a.kind in AUTOMATABLE_KINDS]
    kinds = {a.kind for a in automatable}
    if not kinds or ActionKind.SCALE_DEPLOYMENT in kinds or not contract.copy_testable:
        return None
    if len({(a.namespace, a.target) for a in automatable}) != 1:
        return None
    return FRESH_VS_AGED if kinds == {ActionKind.RESTART_DEPLOYMENT} else TWO_ARM


CLONE_SAFE_KEY = "sniffdog.io/clone-safe"  # operators can vouch for ("true") or forbid ("false") cloning

# A clone is only harmless for a stateless workload that answers requests. These rules are a heuristic: they
# catch the common shapes of a workload that does work on its own, and a workload with side effects that looks
# like a web service still passes. SNIFFDOG_CLONE=annotated turns the heuristic off: nothing is cloned unless
# its owner has annotated it clone-safe.
WORKER_WORDS = frozenset({"worker", "workers", "consumer", "consumers", "controller", "operator", "cron", "cronjob", "scheduler",
                          "sidekiq",
                          "celery", "beat", "queue", "queues", "job", "jobs", "batch", "resque", "rq", "dramatiq",
                          "subscriber", "poller", "daemon", "migrator", "migrate", "migrations"})
WORKER_COMMANDS = frozenset({"worker", "consumer", "sidekiq", "celery", "resque", "dramatiq", "scheduler", "beat"})
SIDE_PORTS = frozenset({"metrics", "metric", "prometheus", "prom", "monitoring", "telemetry", "health", "healthz",
                        "probe", "probes", "admin", "debug", "pprof", "status"})
_WORD = re.compile(r"[A-Za-z]+")


def clone_policy() -> str:
    """``auto`` (the heuristic decides) or ``annotated`` (only workloads annotated clone-safe=true are cloned)."""
    value = os.getenv("SNIFFDOG_CLONE", "auto").strip().lower()
    return "annotated" if value in ("annotated", "annotation", "opt-in", "optin", "strict") else "auto"


def _words(*texts) -> set[str]:
    return {w.lower() for t in texts if isinstance(t, str) for w in _WORD.findall(t)}


def _routes_requests(svc: dict) -> bool:
    """Does this Service send the workload requests, rather than only expose it for scraping or discovery?"""
    spec = svc.get("spec") or {}
    if str(spec.get("clusterIP") or "").lower() == "none":
        return False  # headless: discovery, not load balancing; arms would not share traffic evenly
    ports = spec.get("ports") or []
    return not ports or not all(str(p.get("name") or "").lower() in SIDE_PORTS for p in ports)


# volumes that each pod has to itself, or that nobody can write to; every other kind is storage that a copy would share
_OWN_VOLUMES = frozenset({"configMap", "downwardAPI", "emptyDir", "ephemeral", "image", "projected", "secret"})


def _shared_storage(volume: dict, pod: dict) -> str:
    """What a volume keeps on a node or a server for all pods at once, or "" when that can't be written to from here."""
    kind = next((k for k in volume if k != "name"), "")
    if not kind or kind in _OWN_VOLUMES or (volume[kind] or {}).get("readOnly"):
        return ""
    mounts = [m for c in (pod.get("initContainers") or []) + (pod.get("containers") or []) for m in c.get("volumeMounts") or []
              if m.get("name") == volume.get("name")]
    if all(m.get("readOnly") for m in mounts):  # certificates, the clock or a socket of its node, looked at only
        return ""
    at = volume[kind] or {}
    if kind == "hostPath":
        return f"the folder {at.get('path')} of its node"
    return f"{kind} storage" + (f" ({at['server']}:{at.get('path', '')})" if at.get("server") else f" ({at['driver']})" if at.get("driver") else "")


def clone_blockers(deployment: dict, services: list[dict]) -> list[str]:
    """Reasons a Deployment must NOT be cloned for a canary (empty list = safe to clone).

    A clone runs the real workload: for a queue consumer or job runner it would do real work too
    (double-processed messages, duplicate emails), and it would receive no comparable traffic.
    Inputs are API-shaped dicts (camelCase), so the rules are testable without a cluster.
    """
    meta = deployment.get("metadata") or {}
    flag = str((meta.get("annotations") or {}).get(CLONE_SAFE_KEY, "")).strip().lower()
    if flag in ("false", "no", "0"):
        return [f"annotated {CLONE_SAFE_KEY}=false"]
    spec = deployment.get("spec") or {}
    template = spec.get("template") or {}
    pod = template.get("spec") or {}
    labels = (template.get("metadata") or {}).get("labels") or {}

    problems: list[str] = []
    if (spec.get("replicas") or 0) < 1:
        problems.append("it has no running replicas")
    if pod.get("hostNetwork"):
        problems.append("it uses hostNetwork, so a clone would collide on the node's ports")
    for c in pod.get("containers") or []:
        if any(port.get("hostPort") for port in c.get("ports") or []):
            problems.append(f"container {c.get('name')} binds a hostPort")
    for v in pod.get("volumes") or []:
        claim = (v.get("persistentVolumeClaim") or {}).get("claimName")
        if claim:
            problems.append(f"it mounts the PersistentVolumeClaim {claim}, which a clone would share or contend for")
        elif where := _shared_storage(v, pod):
            problems.append(f"it writes to {where}, which a clone would share")
    if flag in ("true", "yes", "1"):
        return problems  # the operator vouches that it is a stateless, traffic-serving workload
    if clone_policy() == "annotated":
        return problems + [f"SNIFFDOG_CLONE=annotated and it is not annotated {CLONE_SAFE_KEY}=true"]
    if (spec.get("strategy") or {}).get("type") == "Recreate":
        problems.append("its strategy is Recreate: whoever set it up wants no two of it at the same time, and a copy would be a "
                        f"second one. Annotate {CLONE_SAFE_KEY}=true if it is safe")

    selecting = [
        svc for svc in services
        if (sel := (svc.get("spec") or {}).get("selector")) and all(labels.get(k) == v for k, v in sel.items())
    ]
    if not any(_routes_requests(svc) for svc in selecting):
        why = ("only a headless or metrics/health Service selects it" if selecting
               else "no Service routes traffic to it")
        problems.append(
            f"{why}, so it is probably a worker or consumer: a clone would do real work "
            f"(double-processing) and see no comparable traffic. Annotate {CLONE_SAFE_KEY}=true if it is safe")
    containers = pod.get("containers") or []
    hints = _words(meta.get("name"), labels.get("app.kubernetes.io/component"), labels.get("component"),
                   labels.get("role"), labels.get("tier"), *(c.get("name") for c in containers))
    # a command line is looser text (`--batch-size`, `--queue-depth`), so only the unmistakable words count there
    ran = _words(*(part for c in containers for part in (c.get("command") or []) + (c.get("args") or [])))
    looks = sorted((hints & WORKER_WORDS) | (ran & WORKER_COMMANDS))
    if looks:
        problems.append(
            f"its name, labels or command say '{looks[0]}', so it may do work on its own rather than answer "
            f"requests: a clone would do that work twice. Annotate {CLONE_SAFE_KEY}=true if it is safe")
    return problems


def arm_names(contract: FixContract) -> dict[str, str]:
    """Deterministic clone names, so a crashed run can always find and remove its arms.

    Pods of ``<dep>-sdt<id>`` are named ``<dep>-sdt<id>-<hash>-<suffix>``: three segments after
    ``<dep>-``, so the two-segment pod pattern that selects the original Deployment never matches them.
    """
    dep = next(a.target for a in contract.actions if a.kind in AUTOMATABLE_KINDS)
    short = contract.id.removeprefix("fc_")[:6]
    stem = dep[: 63 - len(short) - 4]
    return {"treatment": f"{stem}-sdt{short}", "baseline": f"{stem}-sdb{short}"}


# ── the sequential test ──────────────────────────────────────────────────────

def benefit_sign(comparator: Comparator) -> int:
    """+1 when the prediction says the metric should go up, -1 when it should go down."""
    return 1 if comparator in (Comparator.RISE_PCT, Comparator.GT, Comparator.GE) else -1


def predicted_effect(comparator: Comparator, value: float) -> float:
    """Relative benefit the contract predicts (0 when it predicts a level, not a change)."""
    return abs(value) / 100.0 if comparator.is_relative else 0.0


def confidence_radius(n: int, sigma: float, alpha: float, rho: float) -> float:
    """Half-width of a normal-mixture confidence sequence for the mean of n observations.

    P(exists n: |mean_n - mu| > radius_n) <= alpha, for sigma-sub-Gaussian observations.
    """
    v = n * sigma * sigma
    return math.sqrt(2.0 * (v + rho) * math.log(math.sqrt((v + rho) / rho) / alpha)) / n


def new_series() -> dict:
    # streaming sums of the paired differences d_t, enough for the mean, variance and lag-1 autocorrelation;
    # cov_t / cov_c are the co-moments of each arm with the observation index, enough for a fitted line
    return {"n_obs": 0, "s": 0.0, "ss": 0.0, "lag": 0.0, "first": None, "last": None,
            "t_sum": 0.0, "c_sum": 0.0, "pending": 0, "batches": 0, "cov_t": 0.0, "cov_c": 0.0}


def add_pair(series: dict, treatment: float, control: float, batch_size: int) -> None:
    d = treatment - control
    n0 = series["n_obs"]
    if n0 == 0:
        series.setdefault("cov_t", 0.0)
        series.setdefault("cov_c", 0.0)
    if "cov_t" in series:  # a series saved before the growth test existed has no line to extend: it stays level-only
        # Welford's update of sum((i - mean_i) * (y - mean_y)), with i the 0-based index of this observation
        lead = n0 - ((n0 - 1) / 2.0 if n0 else 0.0)
        series["cov_t"] += lead * (treatment - (series["t_sum"] + treatment) / (n0 + 1))
        series["cov_c"] += lead * (control - (series["c_sum"] + control) / (n0 + 1))
    if series["last"] is not None:
        series["lag"] += d * series["last"]
    else:
        series["first"] = d
    series["last"] = d
    series["s"] += d
    series["ss"] += d * d
    series["t_sum"] += treatment
    series["c_sum"] += control
    series["n_obs"] += 1
    series["pending"] += 1
    if series["pending"] >= batch_size:  # a batch is a "look": the cadence at which a verdict may be taken
        series["batches"] += 1
        series["pending"] = 0


def long_run_sd(series: dict) -> tuple[float, float]:
    """(sd of the differences inflated for autocorrelation, the autocorrelation used).

    Polled metrics are smoothed (rate windows, gauges that drift), so consecutive differences are
    correlated and their mean is noisier than an i.i.d. formula says. Under an AR(1) approximation
    the long-run variance is gamma0 * (1 + phi) / (1 - phi). phi is estimated from the data with a
    +2/sqrt(n) margin, so an early, noisy estimate errs towards caution.
    """
    n, s = series["n_obs"], series["s"]
    m = s / n
    gamma0 = max(series["ss"] / n - m * m, 0.0)
    if n < 3 or gamma0 == 0.0:
        return math.sqrt(gamma0), 0.0
    cross = series["lag"] - m * ((s - series["first"]) + (s - series["last"])) + (n - 1) * m * m
    phi_hat = cross / (n * gamma0)
    phi = min(0.97, max(0.0, phi_hat + 2.0 / math.sqrt(n)))
    return math.sqrt(gamma0 * (1 + phi) / (1 - phi)), phi


# ── the growth test: a line through the gap, read at the latest observation ──────────

TREND_PHI_MARGIN = 2.0  # phi gets + TREND_PHI_MARGIN / sqrt(n) + TREND_PHI_SMALL_N / n: residuals of a fitted line
TREND_PHI_SMALL_N = 6.0  # understate both the noise and its autocorrelation, most when the sample is short
TREND_PRIOR = 1.0  # prior precision of the mixture, in units of the target number of observations


def trend_radius(n: int, horizon: float, sigma: float, alpha: float, u0: float, u1: float) -> float:
    """Half-width of a time-uniform interval for u0*a + u1*b/horizon, the line d_i = a + b*i.

    Gaussian-mixture confidence ellipsoid for the two coefficients of a regression with sigma-sub-Gaussian noise
    (Abbasi-Yadkori, Pal & Szepesvari 2011, thm 1), projected on the direction u, so it holds at every n at once:
    P(exists n: |u'(theta_hat_n - theta)| > radius_n) <= alpha. The index is scaled by ``horizon`` (the number of
    observations the mixture is tuned for) so both coefficients have the same scale; the prior precision is
    TREND_PRIOR * horizon on each. The ridge bias is accounted for, so this is the OLS estimate's radius.
    """
    lam = TREND_PRIOR * horizon
    g00, g01 = float(n), n * (n - 1) / (2.0 * horizon)
    g11 = (n - 1) * n * (2 * n - 1) / (6.0 * horizon * horizon)
    det = g00 * g11 - g01 * g01
    if det <= 0:
        return math.inf
    w0, w1 = (g11 * u0 - g01 * u1) / det, (g00 * u1 - g01 * u0) / det  # G^-1 u
    spread = u0 * w0 + u1 * w1 + lam * (w0 * w0 + w1 * w1)  # u'G^-1 u + u'G^-1 (lam I) G^-1 u
    det_v = (g00 + lam) * (g11 + lam) - g01 * g01
    bound = math.sqrt(2.0 * math.log(math.sqrt(det_v) / lam / alpha))
    return sigma * bound * math.sqrt(spread)


def _line(series: dict, cfg: CausalConfig) -> dict | None:
    """Fit d_i = a + b*i by least squares from the streamed sums; None when the series cannot support a line.

    Returns the gap at the latest observation, the arms' fitted levels there, the slope, and the noise scale of
    the residuals: their sd, inflated for autocorrelation as in ``long_run_sd`` but with a larger margin.
    """
    n, batches = series["n_obs"], series["batches"]
    if "cov_t" not in series or n < 4 or batches < 2:
        return None
    s, m = series["s"], series["s"] / n
    mid = (n - 1) / 2.0
    sxx = n * (n * n - 1) / 12.0
    cov_d = series["cov_t"] - series["cov_c"]
    slope = cov_d / sxx
    gamma0 = max(series["ss"] / n - m * m, 0.0)
    rss = max(n * gamma0 - cov_d * cov_d / sxx, 0.0)
    # lag-1 products of the residuals r_i = (d_i - m) - slope * (i - mid), expanded over the streamed sums
    first, last = series["first"] - m, series["last"] - m
    dd = series["lag"] - m * ((s - series["first"]) + (s - series["last"])) + (n - 1) * m * m
    d_x_back = cov_d - first * (-mid) + first  # sum of delta_i * xc_{i-1}
    d_x_fwd = cov_d - last * mid - last  # sum of delta_{i-1} * xc_i
    xx = sxx - mid * mid - mid
    cross = dd - slope * (d_x_back + d_x_fwd) + slope * slope * xx
    phi_hat = cross / rss if rss > 0 else 0.0
    phi = min(0.97, max(0.0, phi_hat + TREND_PHI_MARGIN / math.sqrt(n) + TREND_PHI_SMALL_N / n))
    resid_var = rss / (n - 2)
    sd = math.sqrt(resid_var * (1 + phi) / (1 - phi))
    t_end = series["t_sum"] / n + series["cov_t"] / sxx * mid
    c_end = series["c_sum"] / n + series["cov_c"] / sxx * mid
    per_batch = max(1, round((n - series["pending"]) / batches))
    return {"n": n, "gap": t_end - c_end, "t_end": t_end, "c_end": c_end, "slope": slope, "sd": sd, "phi": phi,
            "horizon": float(cfg.target_batches * per_batch)}


@dataclass
class Judgement:
    decision: str
    batches: int
    effect: float | None = None  # relative benefit, point estimate (+ = better, in the predicted direction)
    lower: float | None = None
    upper: float | None = None
    treatment_level: float | None = None
    control_level: float | None = None
    reason: str = ""
    basis: str = "mean"  # "mean": the gap averaged over the window; "latest": the gap now, from the fitted line
    pods: list[int] | None = None  # [changed, unchanged] pods behind it; None: a side was read as a whole
    plain: float | None = None  # where each pod is compared with its own past: the same benefit straight from pod to pod
    spread: float | None = None  # how much this service's own pods differ, as this test learned it
    traffic: float | None = None  # how much more traffic a changed pod got than an unchanged one, when it matters

    def to_dict(self) -> dict:
        return asdict(self)


def judge(series: dict, comparator: Comparator, value: float, cfg: CausalConfig, final: bool = False) -> Judgement:
    """Decide whether the treatment arm causally beats control by the predicted amount.

    Two tests share ``cfg.alpha``. The mean test (the gap averaged over the window) has alpha * (1 - trend_share),
    the growth test (the gap now, read off a line fitted through the window) has alpha * trend_share, so a false
    verdict from either is within the 5% budget (union bound). Under no effect the gap has neither a level nor a
    trend, so both are valid nulls. A fix that builds up (it stops a leak) is confirmed by the growth test; the
    mean test cannot refute it while the growth test still allows the predicted benefit. A series saved before
    the growth test existed has no line to fit: it is judged by the mean test alone, at the full alpha.
    The ``lower`` / ``upper`` reported are 1 - alpha intervals; the verdict uses the stricter split ones.

    ``final`` is the look at the fix's own deadline. Before it, the growth test keeps the mean test from refuting
    (a fix that builds up starts with a small gap). At the deadline the prediction had its time: if the mean test
    rules the benefit out and the gap at the latest observation is below it too, the fix is not proven. This only
    adds refutations, so the 5% budget for a false "proven" is unchanged.
    """
    n_obs, n = series["n_obs"], series["batches"]
    if n_obs == 0:
        return Judgement(CONTINUE, 0, reason="no paired samples yet")
    t_level = series["t_sum"] / n_obs
    c_level = series["c_sum"] / n_obs
    if n < 2:
        return Judgement(CONTINUE, n, treatment_level=t_level, control_level=c_level,
                         reason=TOO_SHORT)
    if comparator is Comparator.DROP_PCT and series["c_sum"] == 0 and series["t_sum"] == 0:
        # neither copy showed any of it: nothing could fall, so there is nothing to confirm or to refute
        return Judgement(CONTINUE, n, treatment_level=0.0, control_level=0.0, reason="the unchanged copy showed none")
    capable = "cov_t" in series
    a_mean = cfg.alpha * (1 - cfg.trend_share) if capable else cfg.alpha
    a_line = cfg.alpha * cfg.trend_share
    scale = max(abs(c_level), 1e-9)
    mean_d = series["s"] / n_obs
    sd, _ = long_run_sd(series)
    sigma = max(sd, cfg.noise_floor * scale, 1e-12)
    per_batch = max(1, round(n_obs / n))  # the mixture is tuned to be tightest near target_batches looks
    rho = sigma * sigma * cfg.target_batches * per_batch
    sign = benefit_sign(comparator)
    effect = sign * mean_d / scale
    radius, radius_dec = (confidence_radius(n_obs, sigma, a, rho) for a in (cfg.alpha, a_mean))
    lower, upper = (sign * mean_d - radius) / scale, (sign * mean_d + radius) / scale
    lower_dec, upper_dec = (sign * mean_d - radius_dec) / scale, (sign * mean_d + radius_dec) / scale

    # the growth test, on the gap at the latest observation
    line = _line(series, cfg) if n >= cfg.min_batches else None
    grown = None  # (effect, lower, upper, lower_dec, upper_dec, growing)
    if line is not None:
        scale_l = max(abs(line["c_end"]), 0.1 * scale, 1e-9)
        sigma_l = max(line["sd"], cfg.noise_floor * scale_l, 1e-12)
        h, k = line["horizon"], line["n"]
        u1 = (k - 1) / h
        r, r_dec = (trend_radius(k, h, sigma_l, a, 1.0, u1) for a in (cfg.alpha, a_line))
        rb = trend_radius(k, h, sigma_l, cfg.alpha, 0.0, 1.0 / h)  # the slope's own interval
        g = sign * line["gap"]
        grown = (g / scale_l, (g - r) / scale_l, (g + r) / scale_l, (g - r_dec) / scale_l, (g + r_dec) / scale_l,
                 abs(line["slope"]) > rb)

    j = Judgement(CONTINUE, n, round(effect, 4), round(lower, 4), round(upper, 4), t_level, c_level)

    def use_line() -> None:
        j.effect, j.lower, j.upper, j.basis = (round(grown[0], 4), round(grown[1], 4), round(grown[2], 4), "latest")

    if upper_dec < -cfg.harm_margin:
        j.decision, j.reason = HARM, f"treatment is worse than control by more than {cfg.harm_margin:.0%}"
        return j
    if grown is not None and grown[4] < -cfg.harm_margin:
        j.decision, j.reason = HARM, f"treatment is worse than control by more than {cfg.harm_margin:.0%}"
        use_line()
        return j
    if n < cfg.min_batches:
        j.reason = TOO_SHORT
        return j
    needed = max(predicted_effect(comparator, value), cfg.min_effect)
    level_ok = comparator.is_relative or holds(comparator, value, t_level, None)
    by_mean = lower_dec > 0 and effect >= needed and level_ok
    by_line = (grown is not None and grown[3] > 0 and grown[0] >= needed
               and (comparator.is_relative or holds(comparator, value, line["t_end"], None)))
    if by_mean or by_line:
        j.decision, j.reason = CONFIRMED, "treatment beats control by the predicted amount"
        if by_line and (grown[5] or not by_mean):
            use_line()
        return j
    ruled_out = upper_dec < needed and (grown is None and not capable or grown is not None and grown[4] < needed)
    # a gap that already looks worse than the harm margin is left to the harm test (which labels it as such)
    # rather than closed as "not proven" a look or two before it can say so
    looks_harmful = effect < -cfg.harm_margin or (grown is not None and grown[0] < -cfg.harm_margin)
    if final and not ruled_out and upper_dec < needed and (grown is None or grown[0] < needed):
        ruled_out = True  # the deadline passed: neither the average nor the latest gap reached the prediction
    if ruled_out and not looks_harmful:
        j.decision, j.reason = REFUTED, f"the predicted benefit of {needed:.0%} is ruled out"
    else:
        j.reason = "not yet decisive"
    if grown is not None and grown[5]:
        use_line()
    return j


# ── pods are the sample ──────────────────────────────────────────────────────

ENOUGH_SEEN = 0.5  # a pod counts when it was read on at least this share of the polls its side had
TOO_SHORT = "not watched long enough yet"
FEWEST_POLLS = 6  # a test that is over is judged on at least so many readings of both sides, however short it was


def new_pods() -> dict:
    """What is kept per pod: [readings, mean, co-moment with the reading's index]. Small, JSON-able, and enough to
    repeat the whole verdict from it, which is what a receipt carries. ``older``: by how many readings the changed pods
    began before the unchanged ones (negative: after)."""
    return {"polls": 0, "older": 0.0, "changed": {}, "unchanged": {}, "traffic": {"changed": {}, "unchanged": {}}}


def _remember(side: dict, readings: dict[str, float]) -> None:
    for pod, value in readings.items():
        n, mean, cov = side.get(pod, (0, 0.0, 0.0))
        lead = n - ((n - 1) / 2.0 if n else 0.0)
        fresh = mean + (value - mean) / (n + 1)
        side[pod] = [n + 1, fresh, cov + lead * (value - fresh)]


def add_pods(acc: dict, changed: dict[str, float], unchanged: dict[str, float],
             traffic: tuple[dict[str, float], dict[str, float]] | None = None) -> None:
    """One poll of both sides, pod by pod. A poll that shows only one side is skipped: it compares nothing."""
    if not changed or not unchanged:
        return
    acc["polls"] += 1
    _remember(acc["changed"], changed)
    _remember(acc["unchanged"], unchanged)
    for name, seen in zip(("changed", "unchanged"), traffic or ({}, {})):
        _remember(acc["traffic"][name], seen)


def _slope(side: dict) -> float:
    """How fast a side's pods rise from one reading to the next, relative to their level."""
    seen = [(cov / (n * (n * n - 1) / 12.0), mean) for n, mean, cov in side.values() if n > 2]
    level = sum(m for _, m in seen)
    return sum(b for b, _ in seen) / level if seen and level > 0 else 0.0


def _levels(side: dict, latest: bool) -> list[float]:
    """Each pod's average, or where a line through its readings stands at the end. Pods seen too briefly are left out."""
    most = max((n for n, _, _ in side.values()), default=0)
    out = []
    for n, mean, cov in side.values():
        if n < max(2, ENOUGH_SEEN * most):
            continue
        out.append(mean + (cov / (n * (n * n - 1) / 12.0) * (n - 1) / 2.0 if latest and n > 2 else 0.0))
    return out


def _compare(changed: list[float], unchanged: list[float], prior: Spread, sign: int, given: tuple[float, float],
             alphas: tuple[float, float]) -> dict:
    """Two groups of pods: the benefit, its interval at each of the two error rates, and the spread behind them."""
    t, c = sum(changed) / len(changed), sum(unchanged) / len(unchanged)
    scale = max(abs(c), 1e-9)
    cv, df = pooled(prior, changed, unchanged)
    effect = sign * (t - c) / scale
    shown, bar = (half_width(cv, df, t, c, len(changed), len(unchanged), a) / scale for a in alphas)
    less, more = given  # what traffic and age alone explain, for and against the change: it counts for neither side
    return {"t": t, "c": c, "cv": cv, "effect": effect, "lower": effect - shown - less, "upper": effect + shown + more,
            "lower_dec": effect - bar - less, "upper_dec": effect + bar + more}


def against_itself(acc: dict) -> dict:
    """The same readings with every pod's own past as its measure: 1.0 is what this pod read before the test.

    For pods that differ for good. A StatefulSet's leader does more than its followers and a big node more than a small one,
    before a change and after it. A pod whose past is not known is left out. Traffic is measured the same way."""
    def scaled(side: dict, past: dict) -> dict:
        return {p: [n, mean / past[p], cov / past[p]] for p, (n, mean, cov) in side.items() if (past.get(p) or 0) > 0}

    before = acc["before"]
    past = before.get("traffic") or {}
    return {**acc, **{side: scaled(acc[side], before[side]) for side in ("changed", "unchanged")},
            "traffic": {side: scaled(acc["traffic"][side], past.get(side) or {}) for side in ("changed", "unchanged")}}


def judge_pods(acc: dict, comparator: Comparator, value: float, cfg: CausalConfig, *, metric: str = "",
               prior: Spread | None = None, batch_size: int = 1, looks: int = 5, final: bool = False) -> Judgement:
    """Decide whether the changed pods beat the unchanged ones by the predicted amount, counting pods.

    Pods that are interchangeable are compared as they are (``_judge_levels``). Pods that keep who they are, a
    StatefulSet's or a DaemonSet's, come with what each read before the test (``acc["before"]``): then each is compared with
    its own past, and the two sides have to differ in plain sight as well. Restarting a StatefulSet's leader hands its work
    to another pod, and the one that lost it looks better than it ever was without any change."""
    how = dict(metric=metric, prior=prior, batch_size=batch_size, looks=looks, final=final)
    if not acc.get("before") or not acc["polls"]:
        return _judge_levels(acc, comparator, value, cfg, **how)
    seen = against_itself(acc)
    known = bool(seen["changed"] and seen["unchanged"])
    if not known:  # none has a past worth the name, such as errors where there were none: only the plain comparison is left
        seen = {k: v for k, v in acc.items() if k != "before"} | {"traffic": {"changed": {}, "unchanged": {}}}
    ours = {side: {p: row for p, row in acc[side].items() if p in seen[side]} for side in ("changed", "unchanged")}
    t, c = (sum(levels) / len(levels) if (levels := _levels(ours[side], False)) else None for side in ("changed", "unchanged"))
    j = _judge_levels(seen, comparator, value, cfg, level=t, **how)
    if t is None or c is None or j.effect is None:
        return j
    j.treatment_level, j.control_level = t, c
    j.plain = round(benefit_sign(comparator) * (t - c) / max(abs(c), 1e-9), 4)
    needed = max(predicted_effect(comparator, value), cfg.min_effect)
    if j.decision == CONFIRMED and not known:
        j.decision, j.reason = CONTINUE, NO_PAST
    elif j.decision == CONFIRMED and j.plain < needed or j.decision == HARM and j.plain > -cfg.harm_margin:
        j.decision, j.reason = CONTINUE, MOVED
    return j


def _judge_levels(acc: dict, comparator: Comparator, value: float, cfg: CausalConfig, *, metric: str = "",
                  prior: Spread | None = None, batch_size: int = 1, looks: int = 5, final: bool = False,
                  level: float | None = None) -> Judgement:
    """Two groups of pods whose readings can be compared as they are. ``level``: what the changed ones read in the metric's
    own unit, where the readings are given as shares of something else.

    ``prior`` is how much this service's pods differed before the test, ``looks`` how many batches the test may take.
    As in ``judge``, two questions share the error budget: the average over the test, and the level at its end (a fix
    that stops a leak shows there first). Every early look must clear a higher bar (O'Brien and Fleming 1979), so the
    whole test, however often it is looked at, calls a change that did nothing proven at most ``alpha / 2`` of the
    time. A result the pods' own differences could explain is never proof, and never harm either.

    A new image can take a minute longer to arrive, and a cache that fills or a program that warms up then makes age look
    like an effect. So what the pods' ages explain (``older``) is not counted, for the change or against it."""
    n = acc["polls"] // max(1, batch_size)
    changed, unchanged = _levels(acc["changed"], False), _levels(acc["unchanged"], False)
    if not changed or not unchanged:
        return Judgement(CONTINUE, n, reason="no paired samples yet")
    counted = [len(changed), len(unchanged)]
    over = final and acc["polls"] >= FEWEST_POLLS  # a short test has few batches, and its pods are the evidence all the same
    if n < 2 and not over:
        return Judgement(CONTINUE, n, treatment_level=sum(changed) / len(changed),
                         control_level=sum(unchanged) / len(unchanged), reason=TOO_SHORT, pods=counted)
    if comparator is Comparator.DROP_PCT and not any(changed) and not any(unchanged):
        return Judgement(CONTINUE, n, treatment_level=0.0, control_level=0.0, reason="the unchanged copy showed none",
                         pods=counted)
    if prior is None or prior.df <= 0:
        prior = unknown(metric) if len(changed) + len(unchanged) < 3 else Spread(0.0, 0.0)
    fraction = 1.0 if final else min(1.0, n / max(looks, cfg.min_batches))
    sign = benefit_sign(comparator)
    uneven = tilt([v for _, v, _ in acc["traffic"]["changed"].values()],
                  [v for _, v, _ in acc["traffic"]["unchanged"].values()], metric)
    aged = max(abs(_slope(acc[side]) * (acc.get("older") or 0.0)) for side in ("changed", "unchanged"))
    given = (max(sign * uneven, 0.0) + aged, max(-sign * uneven, 0.0) + aged)
    a_mean, a_line = cfg.alpha * (1 - cfg.trend_share), cfg.alpha * cfg.trend_share
    mean = _compare(changed, unchanged, prior, sign, given,
                    (early_alpha(cfg.alpha, fraction), early_alpha(a_mean, fraction)))
    line = None
    if n >= cfg.min_batches:
        line = _compare(_levels(acc["changed"], True), _levels(acc["unchanged"], True), prior, sign, given,
                        (early_alpha(cfg.alpha, fraction), early_alpha(a_line, fraction)))
    j = Judgement(CONTINUE, n, pods=counted, spread=round(mean["cv"], 4), traffic=round(uneven, 4) if uneven else None)

    def show(r: dict, basis: str) -> None:
        j.effect, j.lower, j.upper = round(r["effect"], 4), round(r["lower"], 4), round(r["upper"], 4)
        j.treatment_level, j.control_level, j.basis = r["t"], r["c"], basis

    show(mean, "mean")
    if n < cfg.min_batches and not over:
        j.reason = TOO_SHORT
        return j
    needed = max(predicted_effect(comparator, value), cfg.min_effect)
    both = [(mean, "mean"), *([(line, "latest")] if line else [])]
    for r, basis in both:
        if r["upper_dec"] < -cfg.harm_margin:
            show(r, basis)
            j.decision, j.reason = HARM, f"the changed pods are worse by more than {cfg.harm_margin:.0%}"
            return j
    for r, basis in both:
        if (r["lower_dec"] > 0 and r["effect"] >= needed
                and (comparator.is_relative or holds(comparator, value, r["t"] if level is None else level, None))):
            show(r, basis)
            j.decision, j.reason = CONFIRMED, "the changed pods beat the unchanged ones by the predicted amount"
            return j
    best, basis = max(both, key=lambda p: p[0]["effect"])
    # a gap that already looks worse than the harm margin is left to the harm test (which labels it as such)
    # rather than closed as "not proven" a look or two before it can say so
    looks_harmful = any(r["effect"] < -cfg.harm_margin for r, _ in both)
    if not looks_harmful and (all(r["upper_dec"] < needed for r, _ in both) or (final and best["effect"] < needed / 2)):
        ruled_out = all(r["upper_dec"] < needed for r, _ in both)
        j.decision, j.reason = REFUTED, (f"the predicted benefit of {needed:.0%} is ruled out" if ruled_out else
                                         f"less than half of the predicted {needed:.0%} was seen")
        return j
    j.reason = "not yet decisive"
    if best["effect"] >= needed or best["lower_dec"] > 0:
        show(best, basis)
        j.reason = WITHIN_LUCK if best["effect"] >= needed else LESS_THAN_SAID
    return j


WITHIN_LUCK = "looks better, but the pods' own differences could explain it"
LESS_THAN_SAID = "better, but by less than was predicted"
MOVED = "changed against its own past, but not against the pods beside it"
NO_PAST = "looks better, but these pods have no past to compare with"


def looks_better(j: Judgement, needed: float) -> bool:
    """Whether a test that is over saw the predicted improvement every way it looked, without being able to rule out chance.
    On a part of a workload's own pods that is worth saying, as an improvement and never as proof."""
    return j.decision == CONTINUE and j.reason in (WITHIN_LUCK, NO_PAST) and (j.effect or 0.0) >= needed and (
        j.plain is None or j.plain >= needed)


def held_to_pods(j: Judgement, metric: str, needed: float, cfg: CausalConfig, changed: int, unchanged: int) -> Judgement:
    """A verdict on two sides that could only be read as a whole, held to what pods do by themselves: the interval is as
    much wider as two such groups of pods of a typical service would differ, and a verdict that needs it narrower is none."""
    if j.effect is None or j.lower is None or j.upper is None or not j.control_level:
        return j
    apart = typical_gap(metric, j.treatment_level or 0.0, j.control_level, changed, unchanged)
    j.lower = round(j.effect - math.hypot(j.effect - j.lower, apart), 4)
    j.upper = round(j.effect + math.hypot(j.upper - j.effect, apart), 4)
    if j.decision == CONFIRMED and j.lower <= 0:
        j.decision, j.reason = CONTINUE, WITHIN_LUCK
    elif j.decision == HARM and j.upper >= -cfg.harm_margin:
        j.decision, j.reason = CONTINUE, "looks worse, but the pods' own differences could explain it"
    elif j.decision == REFUTED and j.upper >= needed and j.effect >= needed / 2:
        j.decision, j.reason = CONTINUE, "not yet decisive"
    return j


# Error rate and latency are read over a two-minute window, and move by themselves: one slow request can lift the p99 for
# as long as it stays in the window. A rise counts from this size on (percentage points; milliseconds, or several times
# slower), and once it has outlasted the window. A clear jump in errors needs no such patience.
WOBBLE = {"error_rate": 1.0, "p99_latency": 50.0}
TIMES_SLOWER, SLOWER_BY = 3.0, 10.0
CLEAR_ERRORS = 5.0
CLEAR_SECONDS, WINDOW_SECONDS = 10.0, 130.0


def tripped(ab: AbortCondition, value: float | None, baseline: float | None) -> bool:
    """Whether this one reading breaks the condition, and by more than the metric moves on its own."""
    if value is None or not holds(ab.comparator, ab.value, value, baseline):
        return False
    if ab.comparator is not Comparator.RISE_PCT or ab.metric not in WOBBLE:
        return True
    rise = value - (baseline or 0.0)
    return rise >= WOBBLE[ab.metric] or (
        ab.metric == "p99_latency" and rise >= SLOWER_BY and value >= TIMES_SLOWER * (baseline or 0.0))


def nothing_to_improve(e, j: Judgement) -> str | None:
    """Why a test that ended without a verdict could not have had one: the unchanged copy never had the trouble."""
    if j.reason != "the unchanged copy showed none":
        return None
    what = {"restart_count": "did not restart", "error_rate": "had no errors"}.get(
        e.metric, f"showed no {e.metric.replace('_', ' ')}")
    instead = (" Judge it on what leads up to a crash (memory_usage for memory kills, error_rate), or test again while it crashes"
               if e.metric == "restart_count" else
               " Judge it on a measure that is not 0 now, or test again while the trouble is there")
    return (f"the unchanged copy {what} during the test either, so it cannot show whether the change helps."
            + instead)


def broken_since(ab: AbortCondition, since: dict, value: float | None, baseline: float | None,
                 now: float) -> tuple[dict, bool]:
    """Since when the condition has been broken without a break ({} when it is not), and whether that is harm by now.
    While it is broken nothing is decided: the next readings say whether it is harm."""
    if not tripped(ab, value, baseline):
        return {}, False
    key = f"{ab.entity_id or ''}|{ab.metric}|{ab.comparator.value}|{ab.value:g}"
    kept = {key: since.get(key, now)}
    # a clear jump has its own clock: a small rise before it says nothing about how long the jump has lasted
    clear = ab.metric == "error_rate" and (value or 0.0) - (baseline or 0.0) >= CLEAR_ERRORS
    if clear:
        kept[key + "|clear"] = since.get(key + "|clear", now)
    if ab.comparator is not Comparator.RISE_PCT or ab.metric not in WOBBLE:
        return kept, True
    return kept, (now - kept[key] >= WINDOW_SECONDS or clear and now - kept[key + "|clear"] >= CLEAR_SECONDS)


def lasting_harm(contract: FixContract, since: dict, treatment: dict, control: dict,
                 now: float) -> tuple[dict, str | None]:
    """The conditions the treatment arm breaks and since when, and the one it has broken for long enough to be harm."""
    from .wording import harm_words

    broken, harm = {}, None
    for ab in contract.abort_if:
        t, c = treatment.get(ab.metric), control.get(ab.metric)
        kept, harmful = broken_since(ab, since, t, c, now)
        broken.update(kept)
        if harmful and harm is None:
            harm = harm_words(ab.metric, t, c)
    return broken, harm


# Metrics an action moves by construction: raising a memory limit lowers "memory % of limit" whether or
# not the incident is fixed. A benefit on these is reported with a caveat, never as clean proof.


def mechanical_metrics(contract: FixContract) -> list[str]:
    from .wording import moved_by_itself

    return moved_by_itself(contract.model_dump(mode="json"))


def within_luck_words(metric: str, j: Judgement, copies: dict) -> str:
    """A better-looking result that pods of this service produce by themselves, and what would settle it."""
    from .spread import MAX_COPIES

    seen, asked = f"{(j.effect or 0) * 100:.0f}%", max(j.pods or [1])
    most = min(MAX_COPIES, int(copies.get("running") or 1) + 1)
    more = (f"Test it again on {most} copies a side to settle it" if asked < most else
            f"Only a difference above about {((j.effect or 0) - (j.lower or 0)) * 100:.0f}% can be told apart here")
    return (f"it looked {seen} better, but pods of this service differ by {(j.spread or 0) * 100:.0f}% between themselves, "
            f"and with {asked} {'copy' if asked == 1 else 'copies'} a side that could be chance. {more}")


def less_than_said_words(e, j: Judgement) -> str:
    """Better beyond what chance explains, and still short of the prediction: a person may well want it all the same."""
    return (f"it is better, but by less than was predicted: {(j.effect or 0) * 100:.0f}% "
            f"(95% interval {(j.lower or 0) * 100:.0f}% to {(j.upper or 0) * 100:.0f}%), where "
            f"{predicted_effect(e.comparator, e.value) * 100:.0f}% was. If that is worth having, submit it again and claim less")


def describe(metric: str, j: Judgement, cfg: CausalConfig) -> str:
    if j.effect is None:
        return f"{metric}: {j.reason}"
    level = (f", treatment {j.treatment_level:.3g} vs control {j.control_level:.3g}"
             if j.treatment_level is not None else "")
    when = " now" if j.basis == "latest" else ""  # a benefit that builds up is read at the latest look
    if j.plain is not None:
        when += f", each pod against its own past ({j.plain:+.1%} from pod to pod)"
    return (f"{metric}: benefit {j.effect:+.1%} vs control{when} "
            f"({1 - cfg.alpha:.0%} CS {j.lower:+.1%}..{j.upper:+.1%}, {j.batches} batches{level}"
            + (f", {j.pods[0]} changed and {j.pods[1]} unchanged pods)" if j.pods else ")"))

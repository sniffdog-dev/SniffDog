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

Test: per poll, the paired difference ``treatment - control`` is accumulated into batch means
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

TWO_ARM = "two_arm"
FRESH_VS_AGED = "fresh_vs_aged"

CONTINUE, CONFIRMED, REFUTED, HARM = "continue", "confirmed", "refuted", "harm"


@dataclass(frozen=True)
class CausalConfig:
    alpha: float = 0.05  # error rate of the confidence sequence, over the whole observation
    replicas: int = 1  # pods per arm
    batch_seconds: float = 60.0  # polls are grouped into batches at least this long
    warmup_seconds: float = 30.0  # ignore start-up transients of fresh pods
    ready_timeout_seconds: float = 300.0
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
WORKER_WORDS = frozenset({"worker", "workers", "consumer", "consumers", "cron", "cronjob", "scheduler", "sidekiq",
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
    if flag in ("true", "yes", "1"):
        return problems  # the operator vouches that it is a stateless, traffic-serving workload
    if clone_policy() == "annotated":
        return problems + [f"SNIFFDOG_CLONE=annotated and it is not annotated {CLONE_SAFE_KEY}=true"]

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
                         reason="collecting batches")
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
        j.reason = f"{n}/{cfg.min_batches} batches"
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
    instead = (" Judge a memory fix on memory_usage, which moves without a crash" if e.metric == "restart_count" else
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
    broken, harm = {}, None
    for ab in contract.abort_if:
        t, c = treatment.get(ab.metric), control.get(ab.metric)
        kept, harmful = broken_since(ab, since, t, c, now)
        broken.update(kept)
        if harmful and harm is None:
            harm = f"{ab.metric}={t:g} on the treatment arm ({ab.comparator.value} {ab.value:g} vs control {c})"
    return broken, harm


# Metrics an action moves by construction: raising a memory limit lowers "memory % of limit" whether or
# not the incident is fixed. A benefit on these is reported with a caveat, never as clean proof.


def mechanical_metrics(contract: FixContract) -> list[str]:
    from .wording import moved_by_itself

    return moved_by_itself(contract.model_dump(mode="json"))


def describe(metric: str, j: Judgement, cfg: CausalConfig) -> str:
    if j.effect is None:
        return f"{metric}: {j.reason}"
    level = (f", treatment {j.treatment_level:.3g} vs control {j.control_level:.3g}"
             if j.treatment_level is not None else "")
    when = " now" if j.basis == "latest" else ""  # a benefit that builds up is read at the latest look
    return (f"{metric}: benefit {j.effect:+.1%} vs control{when} "
            f"({1 - cfg.alpha:.0%} CS {j.lower:+.1%}..{j.upper:+.1%}, {j.batches} batches{level})")

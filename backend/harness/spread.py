"""How much the pods of one service differ by themselves, and what that does to a verdict.

Two pods of the same version, started together and serving the same traffic, still differ: one sits on a busier
machine, one got the heavier requests, one filled its cache in another order. That gap stays for as long as the
pods live, so watching longer does not average it out. A test that compares changed pods with unchanged ones and
ignores it will sooner or later praise a change that did nothing.

So before a test Sniffdog looks at how far apart this service's pods were the last times they started
(``Spread``) and chooses how many copies a side the claim needs (``copies_needed``). During the test it learns from
the copies themselves, and treats each pod as one observation (``pooled``, ``half_width``). Traffic that one side got
clearly more of is counted against the change (``tilt``). Everything here is pure: numbers in, numbers out.

The rules were chosen on identical pods of a large public production cluster (56 releases of 23 services): with the
copies chosen here, a change that did nothing was called proven in about 1% of tests, against up to 7% when one copy a
side was judged on its readings alone, and more of the real improvements were found.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from statistics import NormalDist

# The evidence of the pods that already run counts as at most this many pods: fresh copies are not quite like pods
# that have been up for days, so what the copies themselves show must be able to outweigh it.
PRIOR_DF = 6.0
SMALLEST_SPREAD = 0.01  # identical readings from two pods are a coincidence, not proof that pods never differ
FEWEST_COPIES, MAX_COPIES = 2, 5  # a side; one copy could not show that what was known about the pods is wrong
CONTRADICTED = 5.0  # the test's own pods differ this many times more (variance) than was known: then that is not used
LONE = 2.0  # one pod a side can't show that what was known is too little, so it is taken to be this many times as much
# Used only when nothing is known at all (one pod, no history): the pods of a typical service on a real production
# cluster differ by about this much, so an unknown service is not assumed to be better behaved than that.
UNKNOWN = {"memory_usage": 0.20, "memory_working_set": 0.20, "cpu_usage": 0.35, "cpu_throttled_pct": 0.50}
UNKNOWN_OTHER = 0.30
UNKNOWN_DF = 3.0
# How strongly a metric can follow the traffic a pod gets: 1 = twice the requests, twice the reading.
FOLLOWS_TRAFFIC = {"cpu_usage": 1.0, "cpu_throttled_pct": 1.0, "p99_latency": 1.0, "requests_per_second": 1.0,
                   "memory_usage": 0.5, "memory_working_set": 0.5}
LOOK_PENALTY = 1.065  # O'Brien-Fleming: the last of about ten looks needs this much more than a single look would
_NORMAL = NormalDist()


@dataclass(frozen=True)
class Spread:
    """The relative standard deviation between pods that should be alike."""

    cv: float
    df: float  # how much evidence is behind it: pods, less one for every moment they were compared at
    pods: int = 0
    known: bool = True  # False: nothing could be learned about this service, a typical one is assumed

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict | None) -> "Spread | None":
        return cls(**{k: d[k] for k in ("cv", "df", "pods", "known") if k in d}) if d else None


def unknown(metric: str) -> Spread:
    return Spread(UNKNOWN.get(metric, UNKNOWN_OTHER), UNKNOWN_DF, 0, known=False)


def learn(moments: list[dict[str, float]]) -> Spread | None:
    """The spread from what the pods of one service read at one or more moments ({pod: value} each).

    Pods are compared only with the pods beside them at the same moment, so a busy hour never counts as a
    difference between pods. The same pods seen again add little, so the evidence counts distinct pods."""
    dev, weight, pods = 0.0, 0.0, set()
    for values in moments:
        alive = {p: v for p, v in values.items() if v is not None and math.isfinite(v) and v >= 0}
        if len(alive) < 2:
            continue
        mean = sum(alive.values()) / len(alive)
        if mean <= 0:
            continue
        dev += sum((v / mean - 1.0) ** 2 for v in alive.values())
        weight += len(alive) - 1
        pods |= set(alive)
    if weight <= 0:
        return None
    return Spread(max(math.sqrt(dev / weight), SMALLEST_SPREAD), float(min(weight, max(len(pods) - 1, 1))), len(pods))


def own_past(metric: str, drift: Spread | None) -> Spread:
    """What is known beforehand of pods that are each compared with their own past: how far this workload's pods drifted
    apart by themselves from one day to the next, and what the pods of a typical service do, in equal parts.

    The drift alone would promise too much. It was seen on pods that kept running, and every pod of such a test has just been
    restarted. The typical service alone would find little on a workload of three pods. On real pods the two together called a
    change that did nothing proven in 1% to 2% of tests, whatever was done to them (see tests/test_part_judge.py)."""
    typical = unknown(metric)
    if drift is None:
        return typical
    df = min(drift.df, typical.df)
    return Spread(math.sqrt((typical.df * typical.cv ** 2 + df * drift.cv ** 2) / (typical.df + df)), typical.df + df,
                  drift.pods)


def _within(levels: list[float]) -> tuple[float, int]:
    """(sum of squared relative deviations, degrees of freedom) inside one side of a test."""
    if len(levels) < 2:
        return 0.0, 0
    mean = sum(levels) / len(levels)
    if mean == 0:
        return 0.0, len(levels) - 1  # they all read nothing: alike, as far as this shows
    return sum((v / mean - 1.0) ** 2 for v in levels), len(levels) - 1


def pooled(prior: Spread, changed: list[float], unchanged: list[float]) -> tuple[float, float]:
    """(relative spread between pods, degrees of freedom): what was known before, corrected by this test's own pods. When
    they contradict it (the copies differ far more than the service's pods used to), only they count."""
    weight = min(prior.df, PRIOR_DF)
    (s1, d1), (s2, d2) = _within(changed), _within(unchanged)
    if d1 + d2 and (s1 + s2) / (d1 + d2) > CONTRADICTED * prior.cv ** 2:
        weight = 0.0
    df = weight + d1 + d2
    cv = math.sqrt((weight * prior.cv ** 2 + s1 + s2) / df)
    return max(cv if d1 + d2 else LONE * cv, SMALLEST_SPREAD), df


def half_width(cv: float, df: float, changed: float, unchanged: float, n1: int, n2: int, alpha: float) -> float:
    """Half-width of the interval for the difference between two groups of pods, in the metric's own unit."""
    return t_quantile(1 - alpha / 2, df) * cv * math.sqrt(changed ** 2 / n1 + unchanged ** 2 / n2)


def early_alpha(alpha: float, fraction: float) -> float:
    """The error rate one look may use when ``fraction`` of the planned test is done, so that looking after every
    batch keeps the whole test within ``alpha``: almost nothing at first, nearly all of it at the end."""
    z = LOOK_PENALTY * _NORMAL.inv_cdf(1 - alpha / 2) / math.sqrt(max(min(fraction, 1.0), 1e-3))
    return max(2.0 * (1.0 - _NORMAL.cdf(z)), 1e-12)


def tilt(changed: list[float], unchanged: list[float], metric: str) -> float:
    """How much higher the changed side reads because it got more traffic (negative: lower, because it got less).

    Pods get uneven traffic by chance, and that is already part of how much they differ. This is for a side that got
    more or less as a group: a slower copy is sent fewer requests by many load balancers, and would look thriftier."""
    follows = FOLLOWS_TRAFFIC.get(metric, 0.0)
    if not follows or not changed or not unchanged:
        return 0.0
    t, c = sum(changed) / len(changed), sum(unchanged) / len(unchanged)
    if t <= 0 or c <= 0:
        return 0.0
    gap = t / c - 1.0
    (s1, d1), (s2, d2) = _within(changed), _within(unchanged)
    if d1 + d2 == 0:
        return follows * gap if abs(gap) > 0.10 else 0.0
    by_chance = t_quantile(0.9, d1 + d2) * math.sqrt((s1 + s2) / (d1 + d2) * (1 / len(changed) + 1 / len(unchanged)))
    return follows * gap if abs(gap) > max(by_chance, 0.05) else 0.0


def typical_gap(metric: str, changed: float, unchanged: float, n1: int, n2: int) -> float:
    """How far apart two groups of pods of a typical service would read by themselves (relative, 95%). For a metric that
    can only be read for a side as a whole: then nothing shows how much the pods of this one differ."""
    if not unchanged:
        return 0.0
    return 1.96 * unknown(metric).cv * math.sqrt((changed / unchanged) ** 2 / max(n1, 1) + 1 / max(n2, 1))


def copies_needed(spread: Spread | None, claim: float, running: int, *, metric: str = "", alpha: float = 0.03,
                  most: int = MAX_COPIES) -> int:
    """Copies a side with which an effect of ``claim`` (0.15 = 15%) can be told from the pods' own differences.

    At most one more than the service runs itself, so the changed copies never take more than 40% of its traffic.
    When even that is too few, it is what is used: a bigger effect than the claim can still be proven, and the
    verdict says so when it could not tell."""
    known = spread or unknown(metric)
    most = max(1, min(most, max(running, 1) + 1))
    for k in range(min(FEWEST_COPIES, most), most + 1):
        df = min(known.df, PRIOR_DF) + 2 * (k - 1)
        if half_width(known.cv, df, 1 - claim, 1.0, k, k, early_alpha(alpha, 1.0)) < claim:
            return k
    return most


# ── Student's t, without a statistics library ────────────────────────────────

def _beta_fraction(a: float, b: float, x: float) -> float:
    """The continued fraction of the incomplete beta function (Lentz's method)."""
    tiny = 1e-300
    c, d = 1.0, 1.0 - (a + b) * x / (a + 1.0)
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 300):
        for num in (m * (b - m) * x / ((a + 2 * m - 1) * (a + 2 * m)),
                    -(a + m) * (a + b + m) * x / ((a + 2 * m) * (a + 2 * m + 1))):
            d = 1.0 + num * d
            d = 1.0 / (d if abs(d) > tiny else tiny)
            c = 1.0 + num / c
            c = c if abs(c) > tiny else tiny
            h *= c * d
        if abs(c * d - 1.0) < 1e-12:
            break
    return h


def _inc_beta(a: float, b: float, x: float) -> float:
    if x <= 0 or x >= 1:
        return 0.0 if x <= 0 else 1.0
    front = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log1p(-x))
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _beta_fraction(a, b, x) / a
    return 1.0 - front * _beta_fraction(b, a, 1.0 - x) / b


def t_cdf(t: float, df: float) -> float:
    tail = 0.5 * _inc_beta(df / 2.0, 0.5, df / (df + t * t))
    return 1.0 - tail if t >= 0 else tail


_T: dict[tuple[float, float], float] = {}


def t_quantile(p: float, df: float) -> float:
    """The value a Student's t variable with ``df`` degrees of freedom stays below with probability ``p``."""
    df = max(float(df), 1.0)
    if p < 0.5:
        return -t_quantile(1.0 - p, df)
    key = (p, df)
    if key not in _T:
        low, high = 0.0, 1.0
        while t_cdf(high, df) < p and high < 1e6:
            high *= 2.0
        for _ in range(80):
            mid = (low + high) / 2.0
            low, high = (mid, high) if t_cdf(mid, df) < p else (low, mid)
        _T[key] = (low + high) / 2.0
    return _T[key]

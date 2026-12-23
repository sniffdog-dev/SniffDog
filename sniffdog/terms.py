"""The same trouble, said differently: Kubernetes writes `OOMKilled`, a person says "runs out of memory".

Two small tables, standard library only, so that every part of Sniffdog can use them, the guard included: which kind of
trouble a piece of text shows, and which words mean the same thing when notes are searched.
"""

from __future__ import annotations

import re

# trouble -> what Kubernetes, kubectl and programs print when it happens. Never a word a healthy description contains.
SIGNALS = {
    "memory": r"oom[- ]?kill|\boom\b|out of memory|killed for memory|memory kills?\b|exit(ed)?( code)?:?\W{1,3}137|memory leak",
    "crash": r"crash ?loop|keeps (crashing|restarting)|back-?off restarting|exit(ed)?( code)?:?\W{1,3}[1-9]\d?\b",
    "image": r"imagepullbackoff|errimagepull|invalidimagename|manifest unknown|pull access denied|manifest for .+ not found",
    "config": r"createcontainerconfigerror|(secret|configmap) \W{0,2}[\w.-]+\W{0,2} not found",
    "room": r"insufficient (cpu|memory)|unschedulable|failedscheduling|untolerated taint|exceeded quota",
    "disk": r"diskpressure|low on resource: ephemeral|no space left on device|\bevicted\b",
    "probe": r"(liveness|readiness|startup) probe failed",
    "cpu": r"cpu throttl|throttled by|is throttled",
    "dns": r"no such host|name resolution|servfail|nxdomain",
    "certificate": r"x509:|certificate (has )?expired",
    "network": r"connection refused|no endpoints|i/o timeout|network is unreachable",
    "storage": r"multi-attach|failedmount|failedattachvolume|unbound immediate persistentvolumeclaim|failedbinding",
    "webhook": r"failed calling webhook|admission webhook .+ denied",
}
_SIGNALS = {k: re.compile(v, re.I) for k, v in SIGNALS.items()}
# what a fix was for, when only the measure it was judged on says so
METRICS = {"memory_usage": "memory", "memory_working_set": "memory", "cpu_throttled_pct": "cpu", "readiness_failures": "probe"}
WORDS = {"memory": "memory kills", "crash": "crashes", "image": "an image that could not be pulled",
         "config": "a missing Secret or ConfigMap", "room": "no room on the nodes", "disk": "a full disk",
         "probe": "a failing probe", "cpu": "CPU throttling", "dns": "failing name lookups", "certificate": "a certificate",
         "network": "failing connections", "storage": "a volume that did not mount", "webhook": "an admission webhook"}


def symptoms(text: str) -> set[str]:
    """Which kinds of trouble this text shows."""
    return {k for k, signal in _SIGNALS.items() if signal.search(text or "")}


# ── words that mean the same when a note is searched ─────────────────────────

STOP = frozenset(
    "a an and are as at be but by can could did do does for from had has have how i in into is it its may me my no not of on or "
    "our so than that the their them then there they this to up us was we were what when where which who why will with would you "
    "your after before right just get got see".split())
SAME = tuple(tuple(group.split("; ")) for group in (
    "oomkilled; oom; out of memory; runs out of memory; memory kill; 137; memory leak; leaks",
    "crashloopbackoff; crash loop; crashes; keeps restarting; crashing; backoff",
    "imagepullbackoff; errimagepull; image pull; cannot pull; registry; rate limited; too many requests",
    "createcontainerconfigerror; missing secret; missing configmap; not set; is missing",
    "pending; unschedulable; insufficient cpu; insufficient memory; out of capacity; no room; quota",
    "evicted; eviction; disk pressure; diskpressure; node pressure; ephemeral storage; emptydir; disk full; fills the disk",
    "preempted; spot instance; spot; node disappeared; reclaimed",
    "readiness; not ready; ready; warm up; startup probe",
    "liveness; probe failed; restarts; restarted; restart; bounce; rollout restart",
    "throttled; throttling; cpu limit; cfs",
    "scale; replicas; hpa; autoscaler; scaling",
    "deploy; deploys; rollout; release; ship; upgrade; new version; version",
    "rollback; rolled back; undo; revert",
    "dns; coredns; name lookup; lookups; resolve; no such host; ndots",
    "certificate; certificates; tls; x509; expired; not secure; https",
    "password; credentials; secret; log in; login; logins; authentication; signed out; logs people out",
    "volume; persistentvolumeclaim; pvc; persistentvolume; disk; storage",
    "networkpolicy; network policy; network policies; blocked traffic",
    "admission webhook; webhook; rejected; denied; policy",
    "exec format error; arm64; amd64; architecture",
    "owner; owns; owned; responsible; who; team; ping; page; wake up; contact; approves; sign off",
    "production; prod; live",
    "dashboard; graph; graphs; grafana; panel",
    "slow; latency; timeout; time out; times out",
    "terminationgraceperiodseconds; drain; graceful; shutdown; forever to finish",
    "frozen; freeze; code freeze",
    "night; nightly; 2am",
    "configmap; config; setting; settings",
    "database; db; postgres; mysql",
    "message queue; rabbitmq; kafka; broker; queue",
))


def words(text: str) -> list[str]:
    """The words of a text that carry meaning, in order, each once."""
    return list(dict.fromkeys(w for w in re.findall(r"[a-z0-9]+(?:[._-][a-z0-9]+)*", (text or "").lower()) if w not in STOP))


def same(text: str) -> list[str]:
    """Other words for what this text speaks of."""
    low = " " + re.sub(r"[^a-z0-9]+", " ", (text or "").lower()) + " "
    return list(dict.fromkeys(w for group in SAME if any(f" {p} " in low for p in group) for p in group for w in words(p)))

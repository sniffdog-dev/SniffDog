"""Disks that go with a workload. Where the ``persistentVolumeClaimRetentionPolicy`` of a StatefulSet says so, Kubernetes deletes its
claims together with the set, or with the pods that a smaller number leaves over. What was on them is gone then: a set that is made
again, or gets its pods back, begins with empty disks. No undo and no rollback may promise otherwise."""

from __future__ import annotations

from dataclasses import dataclass, field

DELETED, SCALED = "whenDeleted", "whenScaled"
RELEASE, KEEP = "meta.helm.sh/release-name", "helm.sh/resource-policy"


@dataclass
class Claim:
    """A claim as far as it matters here."""

    uid: str = ""
    owners: set[str] = field(default_factory=set)  # it is deleted when they are
    steward: str = ""  # the one owner that looks after it: a set leaves the claims of another one alone
    leaving: bool = False
    release: str = ""  # the Helm release that deletes it when it is uninstalled


def claims(listed: list[dict]) -> dict[str, Claim]:
    out = {}
    for c in listed:
        meta = c.get("metadata") or {}
        owners, notes = meta.get("ownerReferences") or [], meta.get("annotations") or {}
        out[meta.get("name", "")] = Claim(meta.get("uid", ""), {o.get("uid", "") for o in owners},
                                          next((o.get("uid", "") for o in owners if o.get("controller")), ""),
                                          bool(meta.get("deletionTimestamp")), "" if notes.get(KEEP) == "keep" else notes.get(RELEASE, ""))
    return out


def read(clients, namespace: str) -> dict[str, Claim] | None:
    """The claims of a namespace by name; None when they can't be read."""
    from . import kube

    try:
        return claims(kube.get_json(clients.api, f"/api/v1/namespaces/{namespace}/persistentvolumeclaims").get("items") or [])
    except Exception:  # noqa: BLE001 - this account may not read them: then what the set says about its claims has to do
        return None


def _goes(obj: dict, when: str) -> bool:
    return ((obj.get("spec") or {}).get("persistentVolumeClaimRetentionPolicy") or {}).get(when) == "Delete"


def _pods(obj: dict, replicas: int | None = None) -> range:
    """The numbers of its pods, or of as many as ``replicas``."""
    spec = obj.get("spec") or {}
    first, n = int((spec.get("ordinals") or {}).get("start") or 0), spec.get("replicas") if replicas is None else replicas
    return range(first, first + (1 if n is None else int(n)))


def _names(obj: dict, pods) -> list[str]:
    """What Kubernetes calls the claims of these pods of a set."""
    name, templates = (obj.get("metadata") or {}).get("name"), (obj.get("spec") or {}).get("volumeClaimTemplates") or []
    return [f"{t['metadata']['name']}-{name}-{n}" for n in pods for t in templates]


def _there(names: list[str], known: dict[str, Claim] | None, uid: str = "") -> list[str]:
    return names if known is None else [n for n in names if n in known and known[n].steward in ("", uid)]


def gone_with(obj: dict, uid: str, known: dict[str, Claim] | None) -> list[str]:
    """The claims that are deleted when this object is. Of a set that runs no pod at the moment too: they stay tied to it."""
    tied = [n for n, c in (known or {}).items() if uid and uid in c.owners]
    return sorted({*tied, *(_there(_names(obj, _pods(obj)), known, uid) if _goes(obj, DELETED) else [])})


def still_lost(names: list[str], uid: str, before: dict[str, Claim] | None, now: dict[str, Claim] | None) -> list[str]:
    """Those of them that really are, or will be in a moment: not the ones that somebody untied from their owner first."""
    return [n for n in names if now is None or n not in now or now[n].leaving or uid in now[n].owners
            or before is not None and n in before and now[n].uid != before[n].uid]


def gone_with_pods(obj: dict, replicas: int, known: dict[str, Claim] | None = None, uid: str = "") -> list[str]:
    """The claims that are deleted when a set runs only so many pods from now on."""
    left = _pods(obj, replicas)
    return _there(_names(obj, [n for n in _pods(obj) if n not in left]), known, uid) if _goes(obj, SCALED) else []


def found_by(obj: dict, known: dict[str, Claim] | None) -> list[str]:
    """The claims that were there before this set, which has taken them over: they would be deleted together with it."""
    return _there(_names(obj, _pods(obj)), known) if _goes(obj, DELETED) else []


def found_by_more(obj: dict, replicas: int, known: dict[str, Claim] | None) -> list[str]:
    """The claims that wait for the pods a set gets when it runs so many: they would be deleted when it goes back to fewer."""
    now = _pods(obj)
    return _there(_names(obj, [n for n in _pods(obj, replicas) if n not in now]), known) if _goes(obj, SCALED) else []

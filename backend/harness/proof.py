"""What makes a receipt checkable by someone who trusts neither us nor the person who sent it.

Three questions, each answered from the receipt alone:

* **Was it edited?** The hash of its content, and its place in the chain of receipts (``receipts``).
* **Who issued it?** A signature with a private key that never leaves the machine that ran the test. The public key is
  in the receipt; its short name (``key_name``) is what a team publishes, so others can tell its receipts from forged ones.
* **Does the verdict follow from the measurements?** The receipt carries what every pod read, and ``recompute`` runs the
  published rule on it again. A verdict that says more than its numbers do is caught by anyone.

The one thing no receipt can show is that the numbers were really measured. That is what the signature is for: somebody
stands behind them.
"""

from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path

from .causal import CausalConfig, judge_pods, new_pods
from .contract import HEALTH, Comparator
from .spread import Spread

METHOD = "pods-1"  # the rule in causal.judge_pods; a changed rule gets a new name, so old receipts stay checkable
OWN_PAST = "own-past-1"  # the same rule for pods that are each compared with what they read before the test
_SETTINGS = ("alpha", "min_batches", "harm_margin", "min_effect", "trend_share")
SIDES = ("changed", "unchanged")


# ── the measurements ─────────────────────────────────────────────────────────

def pack(expectations, pods: dict, spreads: dict, cfg: CausalConfig, *, batch_size: int, looks: int,
         final: bool, every: float, lasted: float, read_from: dict | None = None) -> dict | None:
    """The numbers a verdict was made from: per pod, how many readings, their mean, and how they moved over time; how often
    they were read (``every``, in seconds) and for how long (``lasted``). Pods are numbered, not named. Where each pod was
    compared with its own past, ``before`` holds what it read then, in the same order. ``read_from``: the name and the query of
    a metric whose name depends on the app. None when a side was read as a whole: there is nothing to recompute then."""
    out = []
    for i, e in enumerate(expectations):
        acc = pods.get(str(i)) or {}
        if not acc.get("polls"):
            continue
        out.append({"metric": e.metric, "comparator": e.comparator.value, "value": e.value, "polls": acc["polls"],
                    "older": acc.get("older") or 0.0,
                    **{side: list(acc[side].values()) for side in SIDES},
                    "traffic": {side: list(acc["traffic"][side].values()) for side in SIDES},
                    "known_spread": spreads.get(e.metric), **_past(acc),
                    **{k: v for k, v in ((read_from or {}).get(e.metric) or {}).items() if k in ("from", "query")}})
    if not out:
        return None
    return {"method": OWN_PAST if any("before" in m for m in out) else METHOD, "settings": {k: getattr(cfg, k) for k in _SETTINGS}, "batch_size": batch_size,
            "looks": looks, "final": final, "every": every, "lasted": round(lasted, 1), "metrics": out}


def _past(acc: dict) -> dict:
    """What the pods read before the test, in the order their readings are listed; None for one that is not known."""
    if not acc.get("before"):
        return {}
    traffic = acc["before"].get("traffic") or {}
    return {"before": {**{side: [acc["before"][side].get(pod) for pod in acc[side]] for side in SIDES}, "traffic": {
        side: [(traffic.get(side) or {}).get(pod) for pod in acc["traffic"][side]] for side in SIDES}}}


def _numbered(before: dict) -> dict:
    def pods(values: list) -> dict:
        return {str(i): float(v) for i, v in enumerate(values) if v is not None}

    return {**{side: pods(before[side]) for side in SIDES},
            "traffic": {side: pods((before.get("traffic") or {}).get(side) or []) for side in SIDES}}


def recompute(measured: dict) -> dict[str, dict]:
    """{metric: the judgement}, from nothing but the numbers in a receipt."""
    method = measured.get("method")
    if method not in (METHOD, OWN_PAST):
        raise ValueError(f"made with rule {method!r}; this version of Sniffdog knows {METHOD!r} and {OWN_PAST!r}")
    cfg = CausalConfig(**{k: measured["settings"][k] for k in _SETTINGS})
    out = {}
    for m in measured["metrics"]:
        acc = new_pods()
        acc["polls"], acc["older"] = int(m["polls"]), float(m.get("older") or 0.0)
        for side in SIDES:
            acc[side] = {str(i): list(row) for i, row in enumerate(m[side])}
            acc["traffic"][side] = {str(i): list(row) for i, row in enumerate(m["traffic"][side])}
        if ("before" in m) != (method == OWN_PAST):
            raise ValueError(f"rule {method!r} {'needs' if method == OWN_PAST else 'does not use'} what the pods read before")
        if "before" in m:
            acc["before"] = _numbered(m["before"])
        out[m["metric"]] = judge_pods(acc, Comparator(m["comparator"]), float(m["value"]), cfg, metric=m["metric"],
                                      prior=Spread.from_dict(m.get("known_spread")), batch_size=int(measured["batch_size"]),
                                      looks=int(measured["looks"]), final=bool(measured["final"])).to_dict()
    return out


def _of_another_length(receipt: dict, measured: dict) -> list[str]:
    """A test may be called over only once its time is up, and is looked at as often as its length allows: both decide how
    high the bar is, so both have to follow from the prediction."""
    expected = (receipt.get("fix") or {}).get("expectations") or []
    every, lasted = float(measured["every"]), float(measured["lasted"])
    if not expected or not every > 0:
        return ["the receipt does not say how long its test was"]
    whole = max(float(e.get("within_seconds") or 0) + float(e.get("sustain_seconds") or 0) for e in expected)
    batch = CausalConfig().batch_size(every)
    problems = []
    if int(measured["batch_size"]) != batch or int(measured["looks"]) != planned_looks(whole, batch, every):
        problems.append(f"judged as a test of another length than the {whole:.0f} seconds the receipt describes")
    if measured["final"] and lasted < whole:
        problems.append(f"judged as finished after {lasted:.0f} of {whole:.0f} seconds")
    if any(int(m["polls"]) > lasted / every + 2 for m in measured["metrics"]):
        problems.append(f"it holds more readings than fit into {lasted:.0f} seconds")
    return problems


def planned_looks(seconds: float, batch: int, every: float) -> int:
    """How many batches a test of this length can take."""
    return max(CausalConfig().min_batches, int(seconds / max(batch * every, 1e-9)))


def _not_what_was_said(receipt: dict, measured: dict) -> list[str]:
    """Where the measurements are not those of the prediction the receipt names, or were made with looser rules than
    Sniffdog's, or leave out a metric the verdict says it judged on pods. A verdict recomputed from numbers that answer
    another question proves nothing about this one."""
    defaults, problems = CausalConfig(), _of_another_length(receipt, measured)
    predicted = {(e.get("metric"), e.get("comparator"), float(e.get("value"))) for e in (receipt.get("fix") or {}).get("expectations") or []}
    for m in measured.get("metrics") or []:
        if (m.get("metric"), m.get("comparator"), float(m.get("value"))) not in predicted:
            problems.append(f"the measurements are for {m.get('metric')} {m.get('comparator')} {m.get('value'):g}, "
                            "which is not what the receipt says was predicted")
    settings = measured.get("settings") or {}
    for key in _SETTINGS:
        got, ruled = settings.get(key), getattr(defaults, key)
        if got != ruled and not (key == "alpha" and isinstance(got, (int, float)) and 0 < got < ruled):  # stricter is fine
            problems.append(f"computed with {key} {got}, where Sniffdog's rule uses {ruled}")
    named = {m.get("metric") for m in measured.get("metrics") or []}
    said = (receipt.get("proof") or {}).get("causal") or {}
    for metric, j in said.items():
        if (j or {}).get("pods") and metric not in named:
            problems.append(f"{metric.replace('_', ' ')} was judged on pods, but their readings are not in the receipt")
    for metric in sorted({e.get("metric") for e in (receipt.get("fix") or {}).get("expectations") or []} - {HEALTH}):
        if metric not in named and metric not in said:
            problems.append(f"the receipt predicted {metric.replace('_', ' ')} and shows nothing of how it went")
    return problems


def follows(receipt: dict) -> list[str]:
    """What in the receipt's verdict does not follow from its own measurements (empty: it all does)."""
    proof = receipt.get("proof") or {}
    measured = proof.get("measured")
    if not measured:
        return [f"{metric.replace('_', ' ')} was judged on pods, but their readings are not in the receipt"
                for metric, j in (proof.get("causal") or {}).items() if isinstance(j, dict) and j.get("pods")]
    try:
        again, problems = recompute(measured), _not_what_was_said(receipt, measured)
    except (KeyError, TypeError, ValueError, AttributeError, IndexError, ArithmeticError) as exc:
        return [f"the verdict could not be recomputed: {exc}"]
    for metric, j in again.items():
        said = (proof.get("causal") or {}).get(metric) or {}
        name = metric.replace("_", " ")
        for field in ("effect", "lower", "upper"):
            a, b = said.get(field), j[field]
            if (a is None) != (b is None) or (a is not None and abs(a - b) > 2e-4):
                problems.append(f"{name}: the receipt says {field} {a}, its measurements give {b}")
        if said.get("decision") != j["decision"]:
            problems.append(f"{name}: the receipt says {said.get('decision')}, its measurements give {j['decision']}")
    if proof.get("outcome") == "confirmed" and proof.get("evidence") == "causal" and any(
            j["decision"] != "confirmed" for j in again.values()):
        problems.append("the receipt says proven, and its measurements do not prove it")
    return problems


# ── who stands behind it ─────────────────────────────────────────────────────

def _home() -> Path:
    return Path(os.getenv("SNIFFDOG_HOME") or Path.home() / ".sniffdog")


def key_path() -> Path:
    return Path(os.getenv("SNIFFDOG_RECEIPT_SIGNING_KEY") or _home() / "receipt-signing.key")


def signing_key(create: bool = True):
    """This machine's private key for receipts, made on first use. None when it can't be kept: an unsigned receipt says
    that it is unsigned, and the test that earned it still counts."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    path = key_path()
    try:
        if path.exists():
            key = serialization.load_pem_private_key(path.read_bytes(), password=None)
            return key if isinstance(key, Ed25519PrivateKey) else None
        if not create:
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
        key = Ed25519PrivateKey.generate()
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
        # written whole beside its place and then put there, never over a key that appeared meanwhile: half a key would
        # leave every later receipt unsigned, and another key's receipts are already out
        part = path.with_name(f"{path.name}.{os.getpid()}.part")
        try:
            with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
                f.write(pem)
            try:
                os.link(part, path)
            except FileExistsError:
                return signing_key(create=False)
            except OSError:  # a file system without links
                with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
                    f.write(pem)
        finally:
            part.unlink(missing_ok=True)
        return key
    except (OSError, ValueError, TypeError):
        return None


def _raw(public) -> bytes:
    from cryptography.hazmat.primitives import serialization

    return public.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def key_name(public_b64: str) -> str:
    """A public key as people compare it: ``7f3a-91c2-04de-55b8``."""
    digest = hashlib.sha256(base64.b64decode(public_b64)).hexdigest()[:16]
    return "-".join(digest[i:i + 4] for i in range(0, 16, 4))


def my_key() -> str | None:
    """The name of this machine's key, once it has signed something."""
    key = signing_key(create=False)
    return key_name(base64.b64encode(_raw(key.public_key())).decode()) if key is not None else None


def sign(chain_sha256: str, key=None) -> dict | None:
    key = key if key is not None else signing_key()
    if key is None:
        return None
    public = base64.b64encode(_raw(key.public_key())).decode()
    return {"algorithm": "ed25519", "public_key": public, "key": key_name(public),
            "value": base64.b64encode(key.sign(_message(chain_sha256))).decode()}


def _message(chain_sha256: str) -> bytes:
    return b"sniffdog receipt v1\n" + chain_sha256.encode()


def signature_problem(signature: dict, chain_sha256: str) -> str | None:
    """Why the signature does not hold, or None."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        public = base64.b64decode(signature["public_key"], validate=True)
        if signature.get("key") != key_name(signature["public_key"]):
            return "the key's name does not belong to the key"
        Ed25519PublicKey.from_public_bytes(public).verify(base64.b64decode(signature["value"], validate=True),
                                                          _message(chain_sha256))
    except InvalidSignature:
        return "the signature does not match: this was not issued with that key"
    except (KeyError, TypeError, ValueError) as exc:
        return f"the signature can't be read: {exc}"
    return None

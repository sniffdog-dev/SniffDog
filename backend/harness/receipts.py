"""Fix receipts: a tamper-evident record of what was changed, why, and the proof that it worked.

A receipt is built from fix memory (the contract, its verdict and evidence, the causal effect
sizes, the timeline) plus the incident and how this fix class has done before. It is the shared
report *and* the audit / change-advisory record, so:

* every string is secret-redacted before anything is hashed or rendered;
* ``content_sha256`` is a hash of the canonical JSON of the redacted receipt;
* issued receipts form a hash chain (``chain_sha256 = sha256(prev_chain + content)``), so
  editing or deleting any earlier receipt breaks verification of every later one;
* the chain hash is signed with this machine's own key, which anyone can check without a secret, and the receipt
  carries the measurements behind its verdict, so anyone can compute the verdict again (``proof``);
* with ``SNIFFDOG_RECEIPT_KEY`` set, the chain hash is also HMAC-signed, as before signatures existed.

Receipts for fixes still in flight are *drafts*: rendered on demand, never chained.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import re
from datetime import datetime, timezone

from . import proof as checks
from .quoted import code, words
from .redaction import redact

VERSION = 2  # 2: signed with a public key, and with the measurements inside
GENESIS = "0" * 64


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat() if ts else None


def lifecycle(att) -> str:
    """proposed -> awaiting_approval -> running -> confirmed | refuted | aborted | inconclusive | ..."""
    if att.status == "proposed":
        return "awaiting_approval" if "awaiting_approval" in (att.detail or {}) else "proposed"
    if att.status == "running":
        return "running"
    return att.outcome.value if att.outcome else att.status


def build(att, prediction: dict | None, stats=None, *, generated_at: float | None = None) -> dict:
    """The receipt body (redacted, without the integrity block)."""
    c = att.contract
    detail = dict(att.detail or {})
    pred = prediction or {}
    causal = dict(detail.get("causal") or {})
    mechanical = causal.pop("_mechanical", [])
    automatable = [a for a in c.actions if a.kind.value != "notify"]
    part = detail.get("part") or {}  # some of the workload's own pods had the change first
    target = automatable[0] if automatable else None
    body = {
        "receipt_version": VERSION,
        "contract_id": c.id,
        "status": lifecycle(att),
        "generated_at": _iso(generated_at) or datetime.now(timezone.utc).isoformat(),
        "incident": {
            "id": c.incident_id,
            "source": pred.get("source", "prediction"),
            "failure_type": c.failure_type,
            "failure_label": pred.get("failure_label"),
            "entity": pred.get("entity_name") or c.entity_id,
            "namespace": target.namespace if target else None,
            "workload": target.target if target else None,
            "severity": pred.get("severity"),
            "explanation": pred.get("explanation"),
            "alert": {k: (pred.get("alert") or {}).get(k) for k in ("labels", "annotations", "generatorURL")}
            if pred.get("alert") else None,
        },
        "fix": {
            "fix_class": c.fix_class,
            "source": c.source,
            "source_ref": c.source_ref,
            **({"agent": c.source_ref, "submission_id": (detail.get("referee") or {}).get("submission_id")}
               if c.source == "agent" else {}),
            "hypothesis": c.hypothesis,
            "rationale": c.rationale,
            "risk": c.risk,
            "actions": [a.model_dump(mode="json") for a in c.actions],
            "expectations": [e.model_dump(mode="json") for e in c.expectations],
            "abort_if": [a.model_dump(mode="json") for a in c.abort_if],
        },
        "decision": {
            "approved_by": att.approved_by,
            "proposed_at": _iso(att.proposed_at),
            "finished_at": _iso(att.finished_at),
            "awaiting_approval": detail.get("awaiting_approval"),
        },
        "proof": {
            "outcome": att.outcome.value if att.outcome else None,
            "evidence": att.evidence.value if att.evidence else None,
            "verdict": detail.get("detail"),
            "causal": causal or None,
            "measured": detail.get("measured"),
            **({"metrics_at": detail["metrics_at"]} if detail.get("metrics_at") else {}),
            "pods": detail.get("tested"),  # which pods were tested, exactly: workload.pods_version
            "tested_on_copy": c.copy_testable and not part and not (
                att.evidence is not None and att.evidence.value == "canary"),
            **({"on_part": {"changed": part["size"], "of": part["of"], "restarted": part["beside"]}} if part else {}),
            "resolved": detail.get("resolved"),
            "caveats": [f"{m} is moved by the change itself; part of the effect is by construction"
                        for m in mechanical]
            + ([] if c.copy_testable else ["not tested on a copy: this kind of change is applied to the workload and "
                                           "checked before and after, which is not proof"]),
            "baselines": detail.get("baselines") or {},
            "timeline": _downsample(detail.get("timeline") or [], 120),
        },
        "changes": {
            "rollbacks": detail.get("rollbacks") or [],
            "promoted": att.evidence is not None and att.evidence.value == "causal" and att.outcome is not None
            and att.outcome.value == "confirmed" and (part.get("state") == "shipped" if part else c.source != "agent"),
            "recurred_count": att.recurred_count,
        },
        "memory": None if stats is None else {
            "fix_class": stats.fix_class, "trials": stats.trials, "held": stats.successes,
            "recurred": stats.recurred, "wilson_lower_bound": stats.lower_bound,
        },
    }
    redacted, n = redact(body)
    redacted["redactions"] = n
    return redacted


def _downsample(points: list, limit: int) -> list:
    if len(points) <= limit:
        return points
    step = len(points) / limit
    return [points[int(i * step)] for i in range(limit - 1)] + [points[-1]]


def seal(body: dict, *, seq: int, prev_chain: str, key: str | None = None, sign: bool = True) -> dict:
    """Attach the integrity block that links this receipt into the ledger."""
    content = sha256(canonical(body))
    chain = sha256((prev_chain + content).encode())
    key = key if key is not None else os.getenv("SNIFFDOG_RECEIPT_KEY")
    integrity = {
        "algorithm": "sha256",
        "seq": seq,
        "content_sha256": content,
        "prev_chain_sha256": prev_chain,
        "chain_sha256": chain,
        "hmac_sha256": hmac.new(key.encode(), chain.encode(), hashlib.sha256).hexdigest() if key else None,
        "signature": checks.sign(chain) if sign else None,
    }
    return {**body, "integrity": integrity}


def verify(receipt: dict, *, key: str | None = None) -> list[str]:
    """Problems with one receipt on its own (empty list = intact). Ledger order is checked separately. A file that is not
    shaped like a receipt is a problem too, never a crash: this is what anyone runs on a file somebody sent them."""
    try:
        return _verify(receipt, key=key)
    except (KeyError, TypeError, AttributeError, ValueError, IndexError, ArithmeticError) as exc:
        return [f"this is not a receipt Sniffdog issued, or it is damaged ({type(exc).__name__}: {str(exc)[:80]})"]


def _verify(receipt: dict, *, key: str | None = None) -> list[str]:
    integ = receipt.get("integrity")
    if not integ:
        return ["no integrity block: this is a draft, not an issued receipt"]
    body = {k: v for k, v in receipt.items() if k != "integrity"}
    problems = []
    if sha256(canonical(body)) != integ["content_sha256"]:
        problems.append("content hash mismatch: the receipt was edited after it was issued")
    if sha256((integ["prev_chain_sha256"] + integ["content_sha256"]).encode()) != integ["chain_sha256"]:
        problems.append("chain hash mismatch")
    key = key if key is not None else os.getenv("SNIFFDOG_RECEIPT_KEY")
    if integ.get("hmac_sha256"):
        if not key:
            problems.append("receipt is signed but no SNIFFDOG_RECEIPT_KEY is available to check it")
        elif not hmac.compare_digest(
                hmac.new(key.encode(), integ["chain_sha256"].encode(), hashlib.sha256).hexdigest(),
                integ["hmac_sha256"]):
            problems.append("signature mismatch: not issued with this key")
    if integ.get("signature") and (why := checks.signature_problem(integ["signature"], integ["chain_sha256"])):
        problems.append(why)
    return problems + checks.follows(receipt)


def facts(receipt: dict) -> list[str]:
    """What an intact receipt lets anyone see for themselves, in words (used by ``sniffdog verify``)."""
    integ, measured = receipt.get("integrity") or {}, (receipt.get("proof") or {}).get("measured") or {}
    out = ["not edited since it was issued"]
    if signed := integ.get("signature"):
        out.append(f"signed with key {signed['key']}: compare it with the one the sender publishes")
    if measured.get("metrics"):
        pods = sum(len(m["changed"]) + len(m["unchanged"]) for m in measured["metrics"][:1])
        out.append(f"its verdict was computed again from the readings of its {pods} pods over "
                   f"{float(measured['lasted']) / 60:.0f} minutes, and is the same")
    return out


def not_shown(receipt: dict) -> list[str]:
    """What an intact receipt leaves open. Anyone could have written these parts, so it is no proof to an outsider."""
    out = []
    if not (receipt.get("integrity") or {}).get("signature"):
        out.append("not signed: anyone could have written it")
    proof = receipt.get("proof") or {}
    if any(isinstance(j, dict) and j.get("decision") for j in (proof.get("causal") or {}).values()) and not (
            proof.get("measured") or {}).get("metrics"):
        out.append("the readings behind its verdict are not in it, so the verdict can't be computed again")
    return out


def runs_what_was_tested(receipt: dict, template: dict) -> bool | None:
    """Whether a pod template is, to the letter, what this receipt's test ran on. None: the receipt does not say."""
    from .workload import pods_of, pods_version

    tested = (receipt.get("proof") or {}).get("pods")
    return pods_version(pods_of(template)) == tested if tested else None


# ── rendering ────────────────────────────────────────────────────────────────

_BADGE = {"confirmed": "✅", "refuted": "❌", "aborted": "🛑", "inconclusive": "❔", "rejected": "🚫",
          "running": "⏳", "awaiting_approval": "✋", "proposed": "📝", "blocked": "⛔", "failed_to_apply": "⚠️"}


def _actions(r: dict) -> list[str]:
    out = []
    for a in r["fix"]["actions"]:
        params = ", ".join(f"{k}={v}" for k, v in (a.get("params") or {}).items())
        where = f"{a.get('namespace')}/{a['target']}" if a["kind"] != "notify" else a["target"]
        out.append(f"{a['kind']}({where}{', ' + params if params else ''})")
    return out


def _expectations(r: dict) -> list[str]:
    return [f"{e['metric']} {e['comparator']} {e['value']:g} within {e['within_seconds']}s"
            + (f", sustained {e['sustain_seconds']}s" if e.get("sustain_seconds") else "")
            for e in r["fix"]["expectations"]]


def render_markdown(r: dict) -> str:
    """For a file or a pull request. Values and words from elsewhere stay words (``quoted``)."""
    inc, fix, proof, mem = r["incident"], r["fix"], r["proof"], r["memory"]
    lines = [
        f"# {_BADGE.get(r['status'], '')} Fix {r['contract_id']}: {r['status'].replace('_', ' ')}",
        "",
        f"**{fix['fix_class']}** on `{inc.get('namespace')}/{inc.get('workload')}` · evidence: "
        f"**{proof.get('evidence') or 'none yet'}** · approved by: {words(r['decision'].get('approved_by') or '-')}",
        "",
        "## The story",
        f"- **Incident** {code(inc['id'])} ({words(inc.get('source'))}): {words(inc.get('failure_label') or inc['failure_type'])}"
        f", severity {inc.get('severity') or '-'}",
    ]
    if inc.get("explanation"):
        lines.append(f"- **Signal:** {words(inc['explanation'])}")
    lines += [
        f"- **Hypothesis:** {words(fix['hypothesis'])}",
        f"- **Change:** {words('; '.join(_actions(r)))}",
        f"- **Prediction:** {'; '.join(_expectations(r))}",
        "",
        "## The proof",
        f"- **Verdict:** {proof.get('verdict') or 'pending'}",
    ]
    if on := proof.get("on_part"):
        lines.append(f"- **Tested on:** {on['changed']} of {on['of']} pods of the workload itself, next to {on['restarted']} "
                     "restarted as they were")
    if resolved := proof.get("resolved"):
        said = {True: "yes", False: "no"}.get(resolved.get("resolved"), "not shown")
        lines.append(f"- **Resolved:** {said}: {words(resolved.get('detail'))}")
    for metric, j in (proof.get("causal") or {}).items():
        if j.get("effect") is not None:
            lines.append(f"- **{metric}:** benefit {j['effect']:+.1%} vs control "
                         f"(95% CS {j['lower']:+.1%} .. {j['upper']:+.1%}, {j['batches']} batches, "
                         f"treatment {j['treatment_level']:.3g} vs control {j['control_level']:.3g})")
    for m in (proof.get("measured") or {}).get("metrics") or []:
        if m.get("from"):
            lines.append(f"- **Read from:** {m['metric']} from `{m['from']}`, on both sides")
    if proof.get("metrics_at"):
        lines.append(f"- **Metrics from:** `{proof['metrics_at']}`")
    for cav in proof.get("caveats") or []:
        lines.append(f"- ⚠️ {words(cav)}")
    lines += ["", "## Outcome"]
    ch = r["changes"]
    how = "after a test on a part of its pods" if proof.get("on_part") else "after a causal canary"
    lines.append(f"- {'Promoted to the workload ' + how}" if ch["promoted"] else
                 "- Applied to the workload itself, and checked before and after" if proof.get("evidence") == "canary" and proof.get("outcome") == "confirmed"
                 else "- The workload itself was not changed by this test: shipping the fix is a person's separate decision"
                 if fix.get("source") == "agent" and proof.get("outcome") == "confirmed" else "- Not promoted")
    for rb in ch["rollbacks"]:
        lines.append(f"- {words(rb)}")
    if mem:
        lines += ["", "## Memory", f"- `{mem['fix_class']}`: held {mem['held']}/{mem['trials']} trials, "
                                     f"recurred {mem['recurred']}, Wilson lower bound {mem['wilson_lower_bound']:.2f}"]
    integ = r.get("integrity")
    lines += ["", "## Integrity"]
    if integ:
        lines += [f"- receipt #{integ['seq']} · content sha256 `{integ['content_sha256']}`",
                  f"- chain sha256 `{integ['chain_sha256']}`" + (" · HMAC-signed" if integ.get("hmac_sha256") else "")]
        if integ.get("signature"):
            lines.append(f"- signed with key `{integ['signature']['key']}`; anyone can check it with `sniffdog verify`, "
                         "without a secret")
        if proof.get("measured"):
            lines.append("- the readings behind the verdict are inside, so anyone can compute it again")
    else:
        lines.append("- draft: issued and chained when the fix reaches a verdict")
    if r.get("redactions"):
        lines.append(f"- {r['redactions']} secret(s) redacted")
    return "\n".join(lines) + "\n"


def _chart(r: dict) -> str:
    """Inline SVG: treatment vs control for a causal canary, or the metric over time otherwise."""
    pts = r["proof"]["timeline"]
    if not pts:
        return ""
    metric = r["fix"]["expectations"][0]["metric"]
    series: dict[str, list[tuple[float, float]]] = {}
    for p in pts:
        if "treatment" in p:
            for arm in ("treatment", "control"):
                v = (p.get(arm) or {}).get(metric)
                if v is not None:
                    series.setdefault(arm, []).append((p["t"], v))
        else:
            v = (p.get("values") or {}).get(metric)
            if v is not None:
                series.setdefault("workload", []).append((p["t"], v))
    allv = [v for s in series.values() for _, v in s]
    allt = [t for s in series.values() for t, _ in s]
    if not allv:
        return ""
    w, h, pad = 640, 200, 28
    t0, t1 = min(allt), max(allt) or 1
    v0, v1 = min(allv), max(allv)
    v0, v1 = (v0 - 1, v1 + 1) if v0 == v1 else (v0, v1)

    def xy(t, v):
        return pad + (t - t0) / max(t1 - t0, 1e-9) * (w - 2 * pad), h - pad - (v - v0) / (v1 - v0) * (h - 2 * pad)

    colors = {"treatment": "var(--good)", "control": "var(--muted)", "workload": "var(--accent)"}
    lines = [f'<polyline style="fill:none;stroke:{colors[k]};stroke-width:2" points="'
             + " ".join(f"{x:.1f},{y:.1f}" for x, y in (xy(t, v) for t, v in s)) + '"/>'
             for k, s in series.items()]
    legend = " ".join(f'<tspan style="fill:{colors[k]}">● {k}</tspan>' for k in series)
    return (f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="{html.escape(metric)} over time">'
            f'<text x="{pad}" y="16" font-size="12">{html.escape(metric)}: {legend}</text>'
            f'<text x="{pad}" y="{h - 8}" font-size="10">{v0:.3g} .. {v1:.3g} over {t1 - t0:.0f}s</text>'
            + "".join(lines) + "</svg>")


def render_html(r: dict) -> str:
    md = render_markdown(r)
    body = []
    for line in md.splitlines():
        esc = html.escape(line)
        esc = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", esc)
        esc = re.sub(r"`(.+?)`", r"<code>\1</code>", esc)
        if line.startswith("# "):
            body.append(f"<h1>{esc[2:]}</h1>")
        elif line.startswith("## "):
            body.append(f"<h2>{esc[3:]}</h2>")
            if line == "## The proof":
                body.append(_chart(r))
        elif line.startswith("- "):
            body.append(f"<li>{esc[2:]}</li>")
        elif line.strip():
            body.append(f"<p>{esc}</p>")
    payload = json.dumps(r, ensure_ascii=False, default=str).replace("</", "<\\/")
    body_only = canonical({k: v for k, v in r.items() if k != "integrity"}).decode()
    exact = base64.b64encode(body_only.encode()).decode()  # the very bytes that were hashed, for checkers in other languages
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sniffdog fix receipt</title>
<style>
:root{{--bg:#fbfaf7;--fg:#1d1d1b;--muted:#8a8780;--good:#1f8a5b;--accent:#3a63c4;--card:#fff;--line:#e6e2d9}}
@media (prefers-color-scheme:dark){{:root{{--bg:#16171a;--fg:#e9e7e2;--muted:#8d8b86;--good:#4cc38a;--accent:#7ea0f0;--card:#1e2024;--line:#2c2f35}}}}
body{{background:var(--bg);color:var(--fg);font:15px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif;margin:0}}
main{{max-width:760px;margin:0 auto;padding:24px 16px}}
h1{{font-size:22px;margin:0 0 8px}} h2{{font-size:16px;margin:24px 0 8px;border-top:1px solid var(--line);padding-top:16px}}
li{{margin:4px 0 4px 18px}} code{{font-size:12px;word-break:break-all}} svg{{width:100%;height:auto;background:var(--card);border:1px solid var(--line);border-radius:8px}}
text{{fill:var(--fg)}}
</style></head><body><main>
{''.join(body)}
<script type="application/json" id="sniffdog-receipt">{payload}</script>
<script type="text/plain" id="sniffdog-exact">{exact}</script>
</main></body></html>
"""


def extract(document: str) -> dict:
    """The receipt from a rendered HTML report or a JSON export (what ``sniffdog verify`` reads)."""
    m = re.search(r'<script type="application/json" id="sniffdog-receipt">(.*?)</script>', document, re.S)
    raw = m.group(1).replace("<\\/", "</") if m else document
    return json.loads(raw)

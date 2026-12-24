"""Production remembers, and says so in the editor.

Two small checks the guard runs, both against this machine's records and neither with a model:

* **Scars.** A change that was tested on live traffic and *made things worse* leaves a scar: this image on that workload,
  this value of that setting, this memory limit. When the same thing comes back, typed into a manifest weeks later or sent
  to the cluster again, the agent is told what happened last time, before it is written. On a Sniffdog Team the scars of
  every teammate's tests count.
* **The record against the claim.** When the agent ends its turn telling the person that a workload it changed *is fixed*, and
  no test proved it, it is sent back once to say what is really known.

Only real tests leave scars (never simulated ones, never "did not help"), and a scar informs, it does not block: the world may
have changed since. Standard library only, like the rest of the guard.
"""

from __future__ import annotations

import os
import re

from . import guard_context as C
from . import names

CONFIG_FILES = (".yaml", ".yml", ".json", ".tf", ".hcl", ".env", ".toml", ".properties", ".ini", ".conf", ".tpl", ".cue",
                ".jsonnet", ".libsonnet", ".tfvars")
MAX_FILE = 400_000


def is_config(path: str) -> bool:
    name = os.path.basename(path or "").lower()
    return name.endswith(CONFIG_FILES) or name.startswith((".env", "dockerfile", "kustomization", "values"))


def scars(limit: int = 400) -> list[dict]:
    """Every single thing a real test found harmful: [{id, when, by, namespace, deployment, kind, container, key, value}]."""
    path = C._memory_path()
    subs = {s["contract_id"]: s["id"] for s in C._rows(path, "SELECT id, contract_id FROM referee_submissions")}
    out = []
    for row in C._rows(path, "SELECT id, contract, outcome, evidence, detail, approved_by, proposed_at, finished_at FROM attempts "
                             "WHERE outcome='aborted' AND evidence IN ('causal','canary') ORDER BY finished_at DESC LIMIT ?",
                       (limit,)):
        contract = C._json(row["contract"], {})
        att = {**row, "contract": contract, "detail": C._json(row["detail"], {})}
        items = []
        for a in contract.get("actions") or []:
            p = a.get("container_patch") or {}
            base = {"id": subs.get(row["id"]) or row["id"], "when": row["finished_at"] or row["proposed_at"],
                    "by": C._whose(att, None), "namespace": a.get("namespace"), "deployment": a.get("target"),
                    "container": p.get("container"), "why": str(att["detail"].get("detail") or ""),
                    "on_part": bool(att["detail"].get("part")), "on_copy": row["evidence"] == "causal"}
            if p.get("image"):
                items.append({**base, "kind": "image", "key": "image", "value": str(p["image"])})
            items += [{**base, "kind": "env", "key": k, "value": str(v)} for k, v in (p.get("env") or {}).items() if v is not None]
            items += [{**base, "kind": "resource", "key": f"{section}.{name}", "value": str(q)}
                      for section, values in (p.get("resources") or {}).items() for name, q in (values or {}).items()]
        for item in items:  # a test of several changes at once cannot say which of them did the harm
            item["together"] = len(items) > 1
            out.append(item)
    return out


def _named(word: str, text: str) -> bool:
    return bool(word) and re.search(rf"(?<![\w-]){re.escape(word)}(?![\w-])", text) is not None


def _writes(scar: dict, text: str) -> bool:
    """Does this text set that image, setting or limit to that value?"""
    value = re.escape(scar["value"])
    end = r"[\"']?\s*(?:$|[,}#\s\"'])"
    if scar["kind"] == "image":
        if re.search(rf"(?<![\w./-]){value}(?![\w.-])", text):
            return True
        name, _, tag = scar["value"].rpartition(":")  # Helm values: the repository and the tag on their own lines
        return bool(name and "/" not in tag and re.search(r"\d", tag)
                    and re.search(rf"\btag[\"']?\s*[:=]\s*[\"']?{re.escape(tag)}{end}", text, re.M)
                    and _named(name.rsplit("/", 1)[-1], text))
    key = re.escape(scar["key"])
    if scar["kind"] == "env":
        return bool(re.search(rf"(?<![\w-]){key}[\"']?\s*[:=]\s*[\"']?{value}{end}", text, re.M)
                    or re.search(rf"name[\"']?\s*:\s*[\"']?{key}[\"']?\s*,?\s*\n?\s*[\"']?value[\"']?\s*:\s*[\"']?{value}{end}", text, re.M))
    section, _, name = scar["key"].partition(".")
    block = re.search(rf"{section}[\"']?\s*[:=]\s*\{{?([^\n]*(?:\n[^\n]*){{0,4}})", text)
    return bool(block and re.search(rf"{re.escape(name)}[\"']?\s*[:=]\s*[\"']?{value}{end}", block.group(1), re.M))


def in_edit(tool: str, args: dict) -> list[dict]:
    """The scars an Edit or Write would bring back. Only what is new counts: a value that was already in the file is not
    this edit's doing. A setting or a limit counts only in a file that is about that workload; an exact image anywhere."""
    path = str(args.get("file_path") or "")
    if not is_config(path):
        return []
    if tool == "Write":
        pairs, whole = [(None, str(args.get("content") or ""))], str(args.get("content") or "")
    else:
        edits = args.get("edits") if isinstance(args.get("edits"), list) else [args]
        pairs = [(str(e.get("old_string") or ""), str(e.get("new_string") or "")) for e in edits if isinstance(e, dict)]
        whole = ""
    if not any(new for _, new in pairs):
        return []
    known = scars()
    if not known:
        return []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            now = fh.read(MAX_FILE)
    except OSError:
        now = ""
    about = " ".join([path.replace("\\", "/"), now, whole, *(new for _, new in pairs)])
    out, seen = [], set()
    for s in known:
        key = (s["deployment"], s["key"], s["value"])
        if key in seen or (s["kind"] != "image" and not _named(names.plain(s["deployment"]), about)):
            continue
        for old, new in pairs:
            after = new if old is None else now.replace(old, new) if old and old in now else new
            if _writes(s, after) and not _writes(s, now):
                seen.add(key)
                out.append(s)
                break
    return out[:3]


def in_change(proposal: dict | None) -> list[dict]:
    """The scars a change to the cluster would bring back (``guard``'s submit_fix arguments)."""
    if not proposal:
        return []
    ns, dep = (proposal.get("workload") or {}).get("namespace"), names.target_of(proposal.get("workload"))
    wanted = set()
    for c in proposal.get("change") or []:
        if c.get("image"):
            wanted.add(("image", str(c["image"])))
        wanted |= {(k, str(v)) for k, v in (c.get("env") or {}).items()}
        wanted |= {(f"{section}.{name}", str(q)) for section, values in (c.get("resources") or {}).items()
                   for name, q in (values or {}).items()}
    return [s for s in scars() if names.same(s["deployment"], dep) and (not ns or s["namespace"] == ns)
            and (s["key"], s["value"]) in wanted][:3] if wanted else []


def words(s: dict) -> str:
    what = f"image {s['value']}" if s["kind"] == "image" else C.env_words(s["key"], s["value"]) if s["kind"] == "env" else \
        f"{s['key'].replace('.', ' ')} {s['value']}"
    why = C._short(s["why"].removeprefix("causal canary: "), 160)
    how = " on some of its pods" if s.get("on_part") else " on a copy with live traffic" if s.get("on_copy", True) else ""
    return (f"{what} on {names.where(s['namespace'], s['deployment'])}, tested {C._day(s['when'])}"
            + (f" (by {s['by']})" if s["by"] else "") + f"{how}, made things worse" + (f": {why}" if why else "")
            + f" [{s['id']}]" + (". It was tested together with other changes, so it may not be the one to blame" if s["together"] else ""))


def told(found: list[dict], editing: bool) -> str:
    """What the agent hears. "" when there is no scar."""
    if not found:
        return ""
    lead = "This edit brings back something production already rejected:" if editing else "Production already rejected this once:"
    return "\n".join([lead] + [f"- {words(s)}." for s in found]
                     + ["Tell the person before going on. It is not forbidden: say what is different this time, if anything is."])


# ── the record against the claim ──────────────────────────────────────────────

_CLAIM = re.compile(
    r"\b(?:is|are|was|has been|have been|now|should be|all)\s+(?:now\s+|fully\s+|completely\s+)?(?:fixed|resolved|solved|"
    r"back to normal|healthy again|working again)\b|\b(?:i(?:'ve| have)?|we(?:'ve| have)?|this|that|the (?:change|patch|fix))\s+"
    r"(?:now\s+)?(?:fixed|fixes|resolved|resolves|solved|solves)\b|\bproblem solved\b|\bthe fix (?:worked|works)\b", re.I)
_HEDGED = re.compile(
    r"\b(?:not|\w+n't|never|if|once|until|unless|whether|would|could|might|may|when|before|after|to see|verify|confirm|"
    r"unproven|yet|please|let me know|hypothes\w+|waiting|will be|claim\w*|predict\w*|expect\w*)\b", re.I)


def claims_fixed(message: str) -> str:
    """The sentence that says something is fixed as a fact, or "". Hedged, negated and conditional ones don't count, nor
    does anything inside code."""
    text = re.sub(r"```.*?```|`[^`\n]*`", " ", message or "", flags=re.S)
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        if _CLAIM.search(sentence) and not _HEDGED.search(sentence) and "?" not in sentence:
            return sentence.strip()
    return ""


def unproven(changed: list[str], message: str) -> tuple[str, str] | None:
    """(workload, what the record says) when the message claims a fix for a workload this session changed and its latest
    fix is not proven; None when there is nothing to correct."""
    if not changed or not claims_fixed(message):
        return None
    named = [w for w in changed if _named(w.split("/")[-1], message)]
    for ref in named or (changed if len(changed) == 1 else []):
        ns, _, dep = ref.rpartition("/")
        fixes = C.known(C.fixes_for, ns or None, dep, 1)
        result = fixes[0]["result"] if fixes else ""
        if result.startswith(("proven", "resolved")):
            continue
        return ref, (f"its latest fix [{fixes[0]['id']}] is: {result}" if fixes else
                     "it was changed directly, and nothing measured whether that helped")
    return None

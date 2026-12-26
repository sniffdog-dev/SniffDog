"""`sniffdog-check`: look at the cluster once and say what is wrong, why, and what to do next."""

from __future__ import annotations

import argparse
import json
import os
import sys

from . import __version__, cluster, prometheus
from .checks.base import AREAS, NO_METRICS, NOT_MEASURED, SEVERITIES

WORDS = {"broken": "BROKEN", "at_risk": "AT RISK", "notice": "NOTICE"}
COLOURS = {"broken": "31;1", "at_risk": "33;1", "notice": "2"}


def _paint(text: str, code: str, on: bool) -> str:
    return f"\033[{code}m{text}\033[0m" if on else text


def _count(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def render(report: dict, name: str, everything: bool = False, colour: bool = False) -> str:
    """The report for a person: the worst first, one block each."""
    ran, found = sum(report["checked"].values()), report["findings"]
    shown = found if everything else [f for f in found if f["severity"] != "notice"]
    unread = [n for n in report["not_checked"] if n["why"] not in (NO_METRICS, NOT_MEASURED)]
    unmeasured = len(report["not_checked"]) - len(unread)
    lines = [f"{name}: {_count(ran, 'check')} made", ""]
    for f in shown:
        lines.append(f"{_paint(WORDS[f['severity']], COLOURS[f['severity']], colour)}  {f['title']}")
        lines.append(f"  why   {f['cause']}")
        lines.append(f"  next  {f['next_step']}")
        if f["command"]:
            lines.append(f"        $ {f['command']}")
        if everything:
            lines += [f"        · {fact}" for fact in f["evidence"]]
        for a in f["also"]:
            lines.append(f"        explains: {a['title']}")
        lines.append("")
    if not ran:
        lines.append("Nothing could be checked.")
    elif not found:
        lines.append("Nothing wrong was found in what could be read." if unread else "Nothing wrong was found.")
    elif len(found) > len(shown):
        lines.append(f"{_count(len(found) - len(shown), 'more notice')}: sniffdog-check --all")
    if unread:
        areas = ", ".join(dict.fromkeys(AREAS[n["area"]] for n in unread))
        lines.append(f"Not checked: {_count(len(unread), 'check')} ({areas})." + ("" if everything else " --all says why."))
        if everything:
            lines += [f"  · {n['check']}: {n['why']}" for n in unread]
    if unmeasured:
        lines.append(f"{_count(unmeasured, 'check')} need{'s' if unmeasured == 1 else ''} metrics that are not there.")
    return "\n".join(lines).rstrip() + "\n"


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="sniffdog-check", description="Find out what is wrong in a Kubernetes cluster, and why. It only reads.")
    p.add_argument("command", nargs="?", choices=["mcp"], help="mcp: serve the checks to an AI agent over MCP (stdio)")
    p.add_argument("-n", "--namespace", action="append", default=[], help="only what matters to this namespace (can be repeated)")
    p.add_argument("--context", help="the kubeconfig context to look at (default: the current one)")
    p.add_argument("--area", action="append", default=[], choices=list(AREAS), help="only these checks (can be repeated)")
    p.add_argument("--prometheus", metavar="URL", help="where Prometheus is, when it is not found in the cluster")
    p.add_argument("--all", action="store_true", help="also notices, the evidence, and why something was not checked")
    p.add_argument("--json", action="store_true", help="the report as JSON")
    p.add_argument("--fail-on", choices=["broken", "at_risk", "notice", "never"], default="never",
                   help="exit with 1 when there is something at least this bad (for scripts and CI)")
    p.add_argument("--version", action="version", version=f"sniffdog-check {__version__}")
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.command == "mcp":
        from .mcp import serve

        serve(args.context, args.prometheus)
        return 0
    from .checkup import check

    try:
        api = cluster.connect(args.context)
        report = check(api, prometheus.find(api, args.prometheus), args.namespace, args.area, cluster.current_namespace(args.context)).to_dict()
    except Exception as exc:  # noqa: BLE001 - said in words a person can act on
        wrong, todo = cluster.explain(exc)
        print(f"{wrong}\n{todo}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        out = render(report, cluster.current_context(args.context), args.all, sys.stdout.isatty() and not os.getenv("NO_COLOR"))
        sys.stdout.reconfigure(errors="replace")
        print(out, end="")
    if args.fail_on == "never":
        return 0
    bad = SEVERITIES[:SEVERITIES.index(args.fail_on) + 1]
    return int(any(f["severity"] in bad for f in report["findings"]))


if __name__ == "__main__":
    sys.exit(main())

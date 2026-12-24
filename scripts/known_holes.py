"""Does an installation of Sniffdog bring along a package with a known security hole that a newer version has closed?

    python scripts/known_holes.py        run it with the Python of the installation to look at

It sends the names and versions of the installed packages to osv.dev, the public list of known holes, and nothing else. Holes
without a fix are shown and don't fail the check: there is nothing to update to yet.
"""

from __future__ import annotations

import importlib.metadata as metadata
import json
import re
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor

API = "https://api.osv.dev/v1/"
NOT_OURS = {"pip", "setuptools", "wheel"}  # they come with Python, not with Sniffdog


def _name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _ask(path: str, body: dict | None = None) -> dict:
    request = urllib.request.Request(API + path, json.dumps(body).encode() if body else None, {"content-type": "application/json"})
    with urllib.request.urlopen(request, timeout=40) as answer:
        return json.load(answer)


def fixed_in(hole: dict, package: str) -> list[str]:
    """The versions that closed it."""
    ranges = [r for a in hole.get("affected") or [] if _name((a.get("package") or {}).get("name", "")) == package
              for r in a.get("ranges") or [] if r.get("type") != "GIT"]
    return sorted({e["fixed"] for r in ranges for e in r.get("events") or [] if "fixed" in e})


def main() -> int:
    have = {_name(d.metadata["Name"]): d.version for d in metadata.distributions()}
    have = {name: version for name, version in have.items() if name not in NOT_OURS}
    answers = _ask("querybatch", {"queries": [{"package": {"name": n, "ecosystem": "PyPI"}, "version": v} for n, v in have.items()]})
    holes = {hole["id"]: name for name, found in zip(have, answers["results"]) for hole in found.get("vulns") or []}
    with ThreadPoolExecutor(8) as pool:
        details = list(pool.map(lambda i: _ask(f"vulns/{i}"), holes))
    told, closed = set(), False
    for hole in details:
        name = holes[hole["id"]]
        known_as = next((i for i in sorted([hole["id"], *(hole.get("aliases") or [])]) if i.startswith("CVE")), hole["id"])
        if (name, known_as) in told:
            continue
        told.add((name, known_as))
        fixed = fixed_in(hole, name)
        closed = closed or bool(fixed)
        text = " ".join(str(hole.get("summary") or hole.get("details") or "").split())[:100]
        print(f"{name} {have[name]}: {known_as}, {text} (closed in {', '.join(fixed) or 'no version yet'})")
    print(f"{len(have)} packages looked at, {len(told)} known holes")
    return 1 if closed else 0


if __name__ == "__main__":
    sys.exit(main())

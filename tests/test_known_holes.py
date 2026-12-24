"""The check that no release brings along a package with a known, already closed security hole (scripts/known_holes.py)."""

import importlib.util
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
from packaging.requirements import Requirement

ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location("known_holes", ROOT / "scripts" / "known_holes.py")
known_holes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(known_holes)


@pytest.fixture
def installed(monkeypatch):
    """What is installed, and what the public list says about it."""
    def have(packages: dict[str, str], holes: dict[str, list[dict]]):
        asked = []
        monkeypatch.setattr(known_holes.metadata, "distributions",
                            lambda: [SimpleNamespace(metadata={"Name": n}, version=v) for n, v in packages.items()])

        def ask(path, body=None):
            if body is None:
                return next(h for found in holes.values() for h in found if path == f"vulns/{h['id']}")
            asked.extend(body["queries"])
            return {"results": [{"vulns": [{"id": h["id"]} for h in holes.get(q["package"]["name"], [])]} for q in body["queries"]]}

        monkeypatch.setattr(known_holes, "_ask", ask)
        return asked
    return have


def hole(ident, package, fixed=None, **more):
    events = [{"introduced": "0"}, *([{"fixed": fixed}] if fixed else [])]
    return {"id": ident, "summary": "it leaks", "affected": [{"package": {"name": package}, "ranges": [
        {"type": "ECOSYSTEM", "events": events}, {"type": "GIT", "events": [{"fixed": "abc123"}]}]}], **more}


def test_a_hole_that_a_newer_version_closed_stops_the_release(installed, capsys):
    installed({"Some_Package": "1.0", "fine": "2.0"}, {"some-package": [
        hole("GHSA-1", "some-package", "1.2", aliases=["CVE-2026-1"]), hole("PYSEC-1", "some-package", "1.2", aliases=["CVE-2026-1"])]})
    assert known_holes.main() == 1
    out = capsys.readouterr().out
    assert out.count("CVE-2026-1") == 1 and "closed in 1.2" in out and "abc123" not in out  # one hole, listed twice there
    assert "2 packages looked at, 1 known holes" in out


def test_a_hole_nobody_has_closed_yet_is_shown_and_stops_nothing(installed, capsys):
    installed({"thing": "1.0"}, {"thing": [hole("GHSA-2", "thing")]})
    assert known_holes.main() == 0 and "no version yet" in capsys.readouterr().out


def test_only_names_and_versions_leave_and_pythons_own_tools_are_not_counted(installed):
    asked = installed({"pip": "24.0", "setuptools": "65.5.0", "fine": "2.0"}, {})
    assert known_holes.main() == 0
    assert asked == [{"package": {"name": "fine", "ecosystem": "PyPI"}, "version": "2.0"}]


def test_an_update_cannot_keep_a_version_with_a_known_hole():
    needs = {r.name: r.specifier for r in map(Requirement, tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["dependencies"])}
    for name, holed in {"urllib3": "2.7.0", "starlette": "1.0.0", "anyio": "4.13.0", "certifi": "2026.4.22", "oauthlib": "3.3.1",
                        "python-multipart": "0.0.27", "langgraph-checkpoint-sqlite": "3.1.1"}.items():
        assert not needs[name].contains(holed), f"{name} {holed} would still be accepted"

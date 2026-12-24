"""Sniffdog's own small files: whole or not at all, and nothing lost when several Sniffdogs write at once."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from sniffdog import files

REPO = str(Path(__file__).parent.parent)


def children(code, n, *args):
    env = {**os.environ, "PYTHONPATH": REPO}
    return [subprocess.Popen([sys.executable, "-c", code, str(i), *map(str, args)], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            for i in range(n)]


def test_several_at_once_lose_nothing(tmp_path):
    path = tmp_path / "kept.json"
    code = ("import sys; from sniffdog import files\n"
            "for k in range(25): files.change(sys.argv[2], lambda was: {**was, f'{sys.argv[1]}-{k}': k})")
    for p in children(code, 6, path):
        said = p.communicate(timeout=60)[0]
        assert p.returncode == 0, said.decode()
    assert len(files.read(path)) == 6 * 25
    assert sorted(p.name for p in tmp_path.glob("kept*")) == ["kept.json", "kept.json.lock"]  # and no parts lie about


def test_one_that_dies_leaves_the_file_as_it_was(tmp_path):
    path = tmp_path / "kept.json"
    files.write(path, json.dumps({"cluster": "prod"}))
    code = ("import os, sys; from sniffdog import files\n"
            "def die(was): os._exit(3)\n"
            "files.change(sys.argv[2], die)")
    (dead,) = children(code, 1, path)
    dead.communicate(timeout=60)
    began = time.monotonic()
    assert dead.returncode == 3 and files.change(path, lambda was: {**was, "metrics": "x"}) == {"cluster": "prod", "metrics": "x"}
    assert time.monotonic() - began < 1  # nobody waits for one that is gone


def test_a_reader_never_sees_half_a_file(tmp_path):
    path = tmp_path / "kept.json"
    files.write(path, json.dumps({"n": 0, "long": "x" * 200_000}))
    code = ("import json, sys; from sniffdog import files\n"
            "for k in range(60): files.write(sys.argv[2], json.dumps({'n': k, 'long': 'x' * 200_000}))")
    (writer,) = children(code, 1, path)
    while writer.poll() is None:
        assert files.read(path).get("long"), "half a file"
    assert writer.returncode == 0, writer.stdout.read().decode()
    assert files.read(path)["n"] == 59


@pytest.mark.parametrize("held", ["", "[1, 2]", "{\"cut\": ", "null"])
def test_what_can_not_be_read_is_empty_and_written_anew(tmp_path, held):
    path = tmp_path / "new" / "kept.json"
    path.parent.mkdir()
    path.write_text(held, encoding="utf-8")
    assert files.read(path) == {} and files.change(path, lambda was: {**was, "a": 1}) == {"a": 1} == files.read(path)


@pytest.mark.skipif(os.name == "nt", reason="modes and links as on Linux and macOS")
def test_a_private_file_is_private_and_a_link_stays_a_link(tmp_path):
    files.write(tmp_path / "keys.json", "{}", private=True)
    assert (tmp_path / "keys.json").stat().st_mode & 0o777 == 0o600
    (tmp_path / "dotfiles").mkdir()
    (tmp_path / "kept.json").symlink_to(tmp_path / "dotfiles" / "kept.json")
    files.write(tmp_path / "kept.json", "{}")
    assert (tmp_path / "kept.json").is_symlink() and (tmp_path / "dotfiles" / "kept.json").read_text() == "{}"


# ── what belongs to nobody else, and what comes from somebody else ───────────

@pytest.mark.skipif(os.name != "nt", reason="only Windows looks into the working folder first")
def test_a_program_in_the_working_folder_is_not_taken(tmp_path, monkeypatch):
    """A repository can bring a kubectl.cmd of its own."""
    from backend.harness import programs

    here, there = tmp_path / "repo", tmp_path / "bin"
    for folder in (here, there):
        folder.mkdir()
        (folder / "kubectl.cmd").write_text("@echo hello")
    monkeypatch.chdir(here)
    monkeypatch.setenv("PATH", str(there))
    assert os.path.normcase(programs.find("kubectl")) == os.path.normcase(str(there / "kubectl.cmd"))
    monkeypatch.setenv("PATH", os.pathsep.join([".", "", str(tmp_path / "nothing")]))
    assert programs.find("kubectl") is None
    monkeypatch.setenv("PATH", str(here))  # somebody has put it there on purpose
    assert os.path.normcase(programs.find("kubectl")) == os.path.normcase(str(here / "kubectl.cmd"))


@pytest.mark.skipif(os.name == "nt", reason="Windows keeps other people out of a home folder by itself")
def test_nobody_else_gets_into_the_folder_with_the_records(tmp_path, monkeypatch):
    from sniffdog import backends

    monkeypatch.setattr(backends, "HOME", tmp_path / "home")
    monkeypatch.delenv("SNIFFDOG_HOME", raising=False)
    backends.own_folder()
    assert (tmp_path / "home").stat().st_mode & 0o777 == 0o700
    (tmp_path / "home").chmod(0o755)  # as older versions made it
    backends.own_folder()
    assert (tmp_path / "home").stat().st_mode & 0o777 == 0o700
    monkeypatch.setenv("SNIFFDOG_HOME", str(tmp_path / "home"))
    (tmp_path / "home").chmod(0o750)
    backends.own_folder()
    assert (tmp_path / "home").stat().st_mode & 0o777 == 0o750  # chosen by somebody, for whatever reason


def test_a_folder_somebody_is_in_brings_no_fix_memory(tmp_path, monkeypatch):
    from sniffdog import backends, guard_context

    (tmp_path / "runs").mkdir()
    (tmp_path / "runs" / "fix_memory.sqlite3").write_text("")
    monkeypatch.chdir(tmp_path)
    for name in ("SNIFFDOG_MEMORY_DB", "SNIFFDOG_DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    assert "runs" not in backends._default_path("SNIFFDOG_MEMORY_DB", "memory.sqlite3")
    assert "runs" not in guard_context._memory_path()

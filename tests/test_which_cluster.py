"""Whichever way a cluster is chosen, the first screen, the home screen, its chat and the next `sniffdog` reach the same server.

Compared by server address: two kubeconfig files may use one name for two clusters. The child processes are real."""

import contextlib
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from backend.harness import kube
from sniffdog import connect, connect_cli, tui

ROOT = Path(__file__).resolve().parents[1]
ASK = "from backend.harness import kube; print(kube.api_client().configuration.host)"
START = "from sniffdog import connect; connect.apply_saved(); connect.stay_on_this_cluster(); " + ASK


def kubeconfig(path: Path, current: str, **servers: str) -> str:
    rows = "".join(f"- name: {n}\n  cluster: {{server: 'https://{s}'}}\n" for n, s in servers.items())
    contexts = "".join(f"- name: {n}\n  context: {{cluster: {n}, user: u}}\n" for n in servers)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"apiVersion: v1\nkind: Config\ncurrent-context: {current}\nclusters:\n{rows}contexts:\n{contexts}"
                    "users:\n- name: u\n  user: {}\n", encoding="utf-8")
    return str(path)


@pytest.fixture
def machine(monkeypatch, tmp_path):
    """A person's machine: a default kubeconfig (a, b) and another file that also has a "b", which is another cluster."""
    home = tmp_path / "home"
    default = kubeconfig(home / ".kube" / "config", "a", a="default-a", b="default-b")
    other = kubeconfig(tmp_path / "other.yaml", "b", b="other-b", c="other-c")
    for name in ("KUBECONFIG", "SNIFFDOG_KUBE_CONTEXT", "SNIFFDOG_PROMETHEUS_URL", "SNIFFDOG_PINNED"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("SNIFFDOG_HOME", str(home / ".sniffdog"))
    monkeypatch.setattr(connect, "_path", lambda: home / ".sniffdog" / "connect.json")
    monkeypatch.setattr(connect, "_OURS", {})
    monkeypatch.setattr("builtins.input", lambda *_: "")
    monkeypatch.setattr(tui, "print", lambda *a, **k: None, raising=False)
    shell = {k: v for k, v in os.environ.items()}  # what a new terminal has

    def ask(code, env):
        got = subprocess.run([sys.executable, "-c", code], env={**env, "PYTHONPATH": str(ROOT)}, capture_output=True, text=True, cwd=tmp_path)
        assert got.returncode == 0, got.stderr[-800:]
        return got.stdout.strip().removeprefix("https://")

    m = NS(default=default, other=other, shell=shell, chat_env=None)

    def home_runs(child):
        """One command started from the home screen; ``child(env)`` is what it does in its own process."""
        real = subprocess.call
        monkeypatch.setattr(subprocess, "call", lambda cmd, env=None, **k: child(env) or 0)
        tui.Home.run_cli(NS(suspend=contextlib.nullcontext, refresh_all=lambda: None), *m.command)
        monkeypatch.setattr(subprocess, "call", real)

    def choose(context, file):
        m.command = ("connect",)
        home_runs(lambda env: ask(f"from sniffdog import connect; print(connect.choose({context!r}, {file!r}))", env))

    def everywhere():
        m.command = ("chat",)
        chat = []
        home_runs(lambda env: chat.append(ask(START, env)))
        here = kube.api_client().configuration.host.removeprefix("https://")
        return {"home": here, "chat": chat[0], "next time": ask(START, m.shell)}

    m.choose, m.everywhere, m.ask, m.home_runs = choose, everywhere, ask, home_runs
    return m


def all_on(m, server):
    assert m.everywhere() == {"home": server, "chat": server, "next time": server}


def test_each_choice_is_followed_everywhere(machine):
    connect.stay_on_this_cluster()
    all_on(machine, "default-a")
    for context, file, server in (("b", machine.default, "default-b"), ("b", machine.other, "other-b"), ("c", machine.other, "other-c"),
                                  ("b", machine.other, "other-b"), ("a", machine.default, "default-a"), ("b", machine.default, "default-b")):
        machine.choose(context, file)
        all_on(machine, server)


def test_a_choice_made_on_the_first_run_can_be_changed_from_home(machine):
    connect.choose("c", machine.other)  # in this very process, as the first run does
    connect.stay_on_this_cluster()
    all_on(machine, "other-c")
    machine.choose("b", machine.default)
    all_on(machine, "default-b")


def test_keeping_it_as_it_is_changes_nothing(machine):
    connect.stay_on_this_cluster()
    kubeconfig(Path(machine.default), "b", a="default-a", b="default-b")  # `kubectl config use-context b` in another terminal
    machine.command = ("connect",)
    machine.home_runs(lambda env: None)
    assert kube.api_client().configuration.host == "https://default-a"


def test_what_the_person_set_wins_and_is_said(machine, monkeypatch):
    monkeypatch.setenv("SNIFFDOG_KUBE_CONTEXT", "a")
    assert "SNIFFDOG_KUBE_CONTEXT" in connect.choose("b", machine.default)
    assert kube.api_client().configuration.host == "https://default-a" and not connect.saved()
    monkeypatch.delenv("SNIFFDOG_KUBE_CONTEXT")
    monkeypatch.setenv("KUBECONFIG", machine.default)
    assert "KUBECONFIG" in connect.choose("c", machine.other)
    assert connect.choose("b", machine.default) == ""
    assert kube.api_client().configuration.host == "https://default-b"


def test_a_saved_choice_does_not_leak_into_another_kubeconfig(machine, monkeypatch):
    """Saved: "b" of the other file. This terminal has its own KUBECONFIG, whose "b" is another cluster."""
    connect.save(kube_context="b", kubeconfig=machine.other)
    assert machine.ask(START, {**machine.shell, "KUBECONFIG": machine.default}) == "default-a"
    assert machine.ask(START, machine.shell) == "other-b"


def test_the_picker_goes_through_the_same_door(machine, monkeypatch):
    c = connect.Cluster(context="b", file=machine.other, ok=True)
    a = connect.Cluster(context="a", file=machine.default, ok=True, current=True)
    monkeypatch.setattr(connect_cli, "pick", lambda *_: ("ctx", c))
    said = connect_cli.choose_cluster(None, NS(clusters=[a, c], cloud=[]), True)
    assert "now uses" in said and kube.api_client().configuration.host == "https://other-b"
    monkeypatch.setattr(connect, "_OURS", {})  # as if the person had set them
    monkeypatch.setattr(connect_cli, "pick", lambda *_: ("ctx", connect.Cluster(context="a", file=machine.default, ok=True)))
    said = connect_cli.choose_cluster(None, NS(clusters=[a, c], cloud=[]), True)
    assert "now uses" not in said and "wins" in said


def test_a_cluster_added_by_a_cloud_cli_is_the_one_used(machine, monkeypatch):
    connect.choose("c", machine.other)

    def cloud(cmd, **k):  # writes to the kubeconfig in use and makes the new cluster its current context
        kubeconfig(Path(machine.other), "eks", b="other-b", c="other-c", eks="new-eks")
        return NS(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(connect_cli.subprocess, "run", cloud)
    monkeypatch.setattr(kube, "cluster_status", lambda *a, **k: kube.ClusterStatus(True, version="v1"))
    con = NS(print=lambda *a, **k: None)
    connect_cli._fetch_cloud(con, NS(command=["aws"], cloud="aws", name="eks"))
    assert kube.api_client().configuration.host == "https://new-eks"
    monkeypatch.undo()

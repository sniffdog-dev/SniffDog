"""Whichever way a cluster is chosen, the first screen, the home screen, its chat and the next `sniffdog` reach the same server.

Compared by server address: two kubeconfig files may use one name for two clusters. The child processes are real."""

import base64
import contextlib
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from backend.harness import kube
from sniffdog import connect, connect_cli, tui

ROOT = Path(connect.__file__).resolve().parents[1]  # the Sniffdog being tested, for the child processes too
ASK = "from backend.harness import kube; print(kube.api_client().configuration.host)"
START = "from sniffdog import connect; connect.apply_saved(); connect.stay_on_this_cluster(); " + ASK


def kubeconfig(path: Path, current: str, **servers: str) -> str:
    def ca(server):  # what tells two clusters apart, whatever they are called
        return base64.b64encode(server.encode()).decode()

    rows = "".join(f"- name: {n}\n  cluster: {{server: 'https://{s}', certificate-authority-data: {ca(s)}}}\n" for n, s in servers.items())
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


# ── a name and its file always go together ───────────────────────────────────

def test_another_terminals_choice_does_not_mix_with_this_sessions(machine):
    """This session shows "b" of the default file; another terminal picks the other file's "b". One name, two clusters."""
    connect.choose("b", machine.default)
    machine.ask(f"from sniffdog import connect; connect.choose('b', {machine.other!r})", machine.shell)
    got = machine.everywhere()
    assert got["home"] == got["chat"] == "default-b" and got["next time"] == "other-b"


def test_a_context_the_person_names_is_not_looked_up_in_a_saved_file(machine):
    connect.save(kube_context="c", kubeconfig=machine.other)
    assert machine.ask(START, {**machine.shell, "SNIFFDOG_KUBE_CONTEXT": "b"}) == "default-b"


def test_when_the_chosen_file_is_gone_nothing_else_is_used_and_it_says_so(machine):
    connect.save(kube_context="c", kubeconfig=machine.other)
    os.remove(machine.other)
    said = machine.ask("from sniffdog import connect; connect.apply_saved(); connect.stay_on_this_cluster()\n"
                       "from backend.harness import kube\n"
                       "try:\n  print(kube.api_client().configuration.host)\n"
                       "except Exception as e:\n  print(*kube.explain(e))", machine.shell)
    assert "other.yaml" in said and "sniffdog connect" in said and "default" not in said


def test_a_choice_already_saved_elsewhere_is_still_taken_over(machine):
    connect.stay_on_this_cluster()
    machine.ask(f"from sniffdog import connect; connect.choose('b', {machine.default!r})", machine.shell)
    machine.choose("b", machine.default)  # the same choice again, now from the home screen
    all_on(machine, "default-b")


def test_an_approved_test_runs_on_the_cluster_the_server_works_with(machine, monkeypatch, tmp_path):
    from sniffdog import ask_person

    seen = {}

    def popen(cmd, env=None, **k):
        seen.update(env)
        return NS(_handle=0, pid=1)

    real = subprocess.Popen
    monkeypatch.setattr(ask_person.subprocess, "Popen", popen)
    monkeypatch.setattr(ask_person, "_free_of_the_client", lambda h: True)
    monkeypatch.setattr(ask_person, "_log_path", lambda sid: tmp_path / "logs" / f"{sid}.log")
    connect.save(kube_context="c", kubeconfig=machine.other)  # chosen in a terminal after this server started on "a"
    ask_person.spawn("sub_0123456789ab")
    monkeypatch.setattr(ask_person.subprocess, "Popen", real)
    assert machine.ask(START, seen) == "default-a"


@pytest.mark.parametrize("writes_to", ["other", "default"])
def test_a_cloud_cli_may_write_to_either_file(machine, monkeypatch, writes_to):
    connect.choose("c", machine.other)

    def cloud(cmd, **k):
        if writes_to == "other":
            kubeconfig(Path(machine.other), "aks", b="other-b", c="other-c", aks="new-aks")
        else:
            kubeconfig(Path(machine.default), "aks", a="default-a", b="default-b", aks="new-aks")
        return NS(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(connect_cli.subprocess, "run", cloud)
    monkeypatch.setattr(kube, "cluster_status", lambda *a, **k: kube.ClusterStatus(True, version="v1"))
    connect_cli._fetch_cloud(NS(print=lambda *a, **k: None), NS(command=["az"], cloud="aks", name="aks"))
    monkeypatch.setattr(connect_cli.subprocess, "run", subprocess.Popen)
    assert kube.api_client().configuration.host == "https://new-aks"


def test_a_cloud_cli_that_changes_no_context_moves_nobody(machine, monkeypatch):
    connect.choose("c", machine.other)
    monkeypatch.setattr(connect_cli.subprocess, "run", lambda *a, **k: NS(returncode=0, stdout="", stderr=""))
    said = connect_cli._fetch_cloud(NS(print=lambda *a, **k: None), NS(command=["az"], cloud="aks", name="aks"))
    assert "sniffdog connect" in said and kube.api_client().configuration.host == "https://other-c"


def test_with_several_files_the_saved_name_is_used_only_for_the_saved_cluster(machine, tmp_path):
    zero = kubeconfig(tmp_path / "zero.yaml", "b", b="zero-b")
    connect.save(kube_context="b", kubeconfig=machine.other)
    both = {**machine.shell, "KUBECONFIG": os.pathsep.join([zero, machine.other])}
    assert machine.ask("from sniffdog import connect; connect.apply_saved(); import os; print(os.getenv('SNIFFDOG_KUBE_CONTEXT'))",
                       both) == "None"
    first = {**machine.shell, "KUBECONFIG": os.pathsep.join([machine.other, zero])}
    assert machine.ask(START, first) == "other-b"


# ── commands run for the person, or copied by them ───────────────────────────

def test_a_command_run_under_try_reaches_the_watched_cluster(machine, monkeypatch):
    """Chosen: "b". kubectl's own current context: "a". The change went to "a", and "b" was watched: no undo timer at all."""
    import json
    import shutil

    from typer.testing import CliRunner

    from backend.harness import undo
    from sniffdog import cli, try_cli

    connect.choose("b", machine.default)
    monkeypatch.setattr(undo, "list_deployments", lambda *a: [])
    monkeypatch.setattr(undo, "snapshot_others", lambda *a: {})
    monkeypatch.setattr(undo, "may_arm", lambda *a: (True, ""))
    monkeypatch.setattr(try_cli, "_metrics_for", lambda ctx: (None, ""))
    monkeypatch.setattr(try_cli, "CLIENTS", lambda ctx: undo.Clients(apps=None, core=None, context=kube.current_context(ctx)))
    used = []

    def call(argv, env=None, **k):
        files = env["KUBECONFIG"].split(os.pathsep)
        used.append(kube.current_in(files))
        if kubectl := shutil.which("kubectl"):  # what the real one makes of it; nothing is contacted
            used.append(json.loads(subprocess.run([kubectl, "config", "view", "--minify", "-o", "json"], env=env, capture_output=True,
                                                  text=True).stdout)["clusters"][0]["cluster"]["server"])
        return 0

    monkeypatch.setattr(try_cli.subprocess, "call", call)
    out = CliRunner().invoke(cli.app, ["try", "--", "kubectl", "-n", "shop", "set", "env", "deploy/web", "A=1"])
    assert out.exit_code == 0, out.output
    assert used[0] == "b" and used[1:] in ([], ["https://default-b"]) and "on b" in out.output


def test_the_persons_own_context_flag_and_current_context_are_left_alone(machine):
    with kube.env_on("a") as env:
        assert env.get("KUBECONFIG") == os.environ.get("KUBECONFIG")  # already the current one: nothing added
    with kube.env_on("") as env:
        assert env == dict(os.environ)
    with kube.env_on("b") as env:
        extra = env["KUBECONFIG"].split(os.pathsep)[0]
        assert kube.current_in([extra]) == "b" and os.path.isfile(extra)
    assert not os.path.exists(extra)


def test_undo_refuses_another_cluster_of_the_same_name(machine):
    from sniffdog import try_cli

    connect.choose("b", machine.default)
    clients = NS(api=kube.api_client(), context="b")
    rec = {"id": "ch_1", "context": "b", "cluster": try_cli._cluster_id(clients)}
    assert rec["cluster"]
    assert try_cli._is_its_cluster(rec, clients)
    connect.choose("b", machine.other)
    elsewhere = NS(api=kube.api_client(), context="b")
    assert not try_cli._is_its_cluster(rec, elsewhere)
    assert try_cli._is_its_cluster({"id": "ch_2", "context": "b"}, elsewhere)  # recorded by an older version
    assert not try_cli._is_its_cluster({**rec, "by": "someone-else"}, elsewhere)  # a colleague's change is no different


def test_a_command_to_copy_works_in_the_persons_own_shell(machine):
    assert connect.in_your_shell("kubectl -n shop get pods") == "kubectl -n shop get pods"
    connect.choose("a", machine.default)
    assert connect.in_your_shell("kubectl -n shop get pods") == "kubectl -n shop get pods"  # kubectl's current one anyway
    connect.choose("b", machine.default)
    assert connect.in_your_shell("kubectl -n shop get pods") == "kubectl --context b -n shop get pods"
    assert connect.in_your_shell("sniffdog tune shop/web") == "sniffdog tune shop/web"
    connect.choose("b", machine.other)
    said = connect.in_your_shell("kubectl get pods")
    assert said.startswith("kubectl --kubeconfig ") and "other.yaml" in said and said.endswith(" --context b get pods")


def test_undo_is_not_refused_because_the_cluster_answers_badly(machine, monkeypatch):
    """Without a certificate in the kubeconfig an id may come from a read that can fail, and fail just when it matters."""
    from sniffdog import try_cli

    connect.choose("b", machine.default)
    clients = NS(api=kube.api_client(), context="b")
    monkeypatch.setattr(kube, "get_json", lambda *a, **k: (_ for _ in ()).throw(TimeoutError()))
    assert try_cli._is_its_cluster({"cluster": try_cli._cluster_id(clients)}, clients)
    for other_basis in ("at:0123", "0123456789abcdef", ""):  # known in another way: no proof that it is another cluster
        assert try_cli._is_its_cluster({"cluster": other_basis}, clients)
    assert not try_cli._is_its_cluster({"cluster": "ca:0123"}, clients)


def test_a_person_can_insist_on_undoing(machine, monkeypatch):
    import typer

    from sniffdog import try_cli

    connect.choose("b", machine.default)
    monkeypatch.setattr(try_cli, "CLIENTS", lambda ctx: NS(api=kube.api_client(), context="b"))
    rec = {"id": "ch_1", "context": "b", "cluster": "ca:0123"}
    with pytest.raises(typer.Exit):
        try_cli._connect_to(rec)
    assert try_cli._connect_to(rec, force=True).context == "b"


@pytest.mark.parametrize("argv", [["kubectl", "--kubeconfig", "x.yaml", "-n", "shop", "set", "env", "deploy/web", "A=1"],
                                  ["kubectl", "--kubeconfig=x.yaml", "apply", "-f", "a"], ["kubectl", "-s", "https://x", "apply", "-f", "a"],
                                  ["kubectl", "--cluster", "x", "apply", "-f", "a"], ["helm", "--kube-apiserver", "https://x", "upgrade"]])
def test_try_refuses_a_command_that_goes_where_it_is_not_watching(machine, monkeypatch, argv):
    from typer.testing import CliRunner

    from sniffdog import cli, try_cli

    monkeypatch.setattr(try_cli.subprocess, "call", lambda *a, **k: pytest.fail("it ran"))
    out = CliRunner().invoke(cli.app, ["try", "--", *argv])
    assert out.exit_code == 2 and "sniffdog connect" in out.output and "Nothing was run" in out.output


def test_what_comes_after_the_dashes_is_not_kubectls(machine):
    from sniffdog.try_cli import _goes_elsewhere

    assert _goes_elsewhere(["kubectl", "exec", "web", "--", "app", "--server", "x"]) == ""
    assert _goes_elsewhere(["sh", "deploy.sh", "--server", "x"]) == ""


def test_any_context_name_reaches_the_command(machine):
    name = "prod 🐕 é\"x"
    kubeconfig(Path(machine.default), "a", a="default-a")
    text = Path(machine.default).read_text(encoding="utf-8")
    Path(machine.default).write_text(text.replace("contexts:\n", "contexts:\n- name: 'prod 🐕 é\"x'\n  context: {cluster: a, user: u}\n"),
                                     encoding="utf-8")
    with kube.env_on(name) as env:
        first = env["KUBECONFIG"].split(os.pathsep)[0]
        assert kube.current_in([first]) == name and "🐕" in Path(first).read_text(encoding="utf-8")


def test_a_copied_command_is_quoted_for_the_shell(machine, monkeypatch):
    monkeypatch.setattr(connect, "_OURS", {"SNIFFDOG_KUBE_CONTEXT": "a;rm"})
    monkeypatch.setenv("SNIFFDOG_KUBE_CONTEXT", "a;rm")
    assert connect.in_your_shell("kubectl get pods") in ("kubectl --context 'a;rm' get pods", 'kubectl --context "a;rm" get pods')


def test_the_slack_buttons_check_the_cluster_too(machine, monkeypatch):
    from sniffdog import slack, try_cli

    asked = []
    monkeypatch.setattr(try_cli, "_is_its_cluster", lambda rec, clients: asked.append(rec["id"]) or False)
    assert slack._clients_for({"id": "ch_9", "context": "b"}) is None and asked == ["ch_9"]


@pytest.mark.parametrize("argv", [["helm", "--kube-context=b", "upgrade", "x"], ["helm", "--kube-context", "b", "upgrade", "x"],
                                  ["kubectl", "--context=b", "apply"], ["kubectl", "--context", "b", "apply"]])
def test_every_spelling_of_a_context_is_the_one_watched(argv):
    from backend.harness import undo

    assert undo.command_target(argv)["context"] == "b"


@pytest.mark.parametrize("argv,own", [(["kubectl", "config", "use-context", "a"], True), (["./deploy", "config"], False),
                                      (["make", "config"], False), (["kubectl.exe", "config", "view"], True), (["kubectl", "apply"], False)])
def test_only_kubectl_config_is_about_the_persons_own_file(argv, own):
    from sniffdog.try_cli import _edits_kubeconfig

    assert _edits_kubeconfig(argv) is own


@pytest.mark.parametrize("argv,option", [(["kubectl", "-shttps://x", "apply"], "-s"), (["env", "KUBECONFIG=x", "kubectl", "apply"], "KUBECONFIG"),
                                         (["kubectl", "--show-labels", "get", "pods"], ""), (["helm", "-set", "x"], ""),
                                         (["kubectl", "set", "env", "deploy/web", "KUBECONFIG=x"], "")])
def test_more_ways_to_go_elsewhere(argv, option):
    from sniffdog.try_cli import _goes_elsewhere

    assert _goes_elsewhere(argv) == option


def test_a_new_address_is_a_doubt_and_not_a_refusal(machine, monkeypatch, capsys):
    """Without a certificate only the address tells clusters apart, and a VPN or a new name changes it: say so, go on."""
    from sniffdog import try_cli

    connect.choose("b", machine.default)
    monkeypatch.setattr(try_cli, "CLIENTS", lambda ctx: NS(api=kube.api_client(), context="b"))
    monkeypatch.setattr(kube, "cluster_mark", lambda ctx=None: "at:2222")
    said = []
    monkeypatch.setattr(try_cli, "_console", lambda: NS(print=lambda text, **k: said.append(text)))
    assert try_cli._connect_to({"id": "ch_1", "context": "b", "cluster": "at:1111"}).context == "b"
    assert "address" in said[0]


def test_helms_own_variable_does_not_win_over_the_watched_cluster(machine, monkeypatch):
    monkeypatch.setenv("HELM_KUBECONTEXT", "a")
    for context in ("a", "b"):
        with kube.env_on(context) as env:
            assert env["HELM_KUBECONTEXT"] == context


def test_powershell_does_not_expand_a_copied_name(monkeypatch):
    monkeypatch.setattr(connect, "os", NS(name="nt"))
    assert connect._quoted("a$b`c'd") == "'a$b`c''d'" and connect._quoted("prod-eu") == "prod-eu"

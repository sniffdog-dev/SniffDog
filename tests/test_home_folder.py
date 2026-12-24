"""The folder in which Sniffdog keeps its records: one that can't be written, one on another machine's disk, and answers that fit."""

import sqlite3

import pytest
from typer.testing import CliRunner

from backend.harness import db
from sniffdog import backends, cli, doctor, llm, look, mcp_inputs, unexpected


@pytest.fixture
def nowhere(monkeypatch, tmp_path):
    """A home whose parent is a file."""
    (tmp_path / "file").write_text("x")
    monkeypatch.setattr(backends, "HOME", tmp_path / "file" / "home")
    return tmp_path / "file"


def test_a_home_that_can_not_be_written_is_named_with_what_to_do(nowhere):
    for said in (unexpected.home_trouble(), doctor.check_home()[0].detail + doctor.check_home()[0].fix):
        assert f"{nowhere} is a file, not a folder" in said and "SNIFFDOG_HOME" in said and "can't write to" in said
    with pytest.raises(OSError) as failed:
        backends.HOME.mkdir(parents=True, exist_ok=True)
    assert "can't write to" in unexpected.explain(failed.value)
    to_agent = mcp_inputs.crash(failed.value)
    assert "can't write to" in to_agent and "Try once more" not in to_agent and "nothing in your inputs" in to_agent


def test_a_home_that_can_be_written_is_not_mentioned(monkeypatch, tmp_path):
    monkeypatch.setattr(backends, "HOME", tmp_path / "new" / "home")
    assert unexpected.home_trouble() == "" and doctor.check_home() == [] and list((tmp_path / "new" / "home").iterdir()) == []


def test_a_wrong_key_from_the_environment_is_corrected_where_it_is(monkeypatch):
    """`sniffdog setup` would save a new one, and the old one would still count."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-old")
    said = llm._advice("anthropic", "invalid_key", "claude")
    assert "the variable ANTHROPIC_API_KEY" in said and "counts before any key saved" in said
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    assert "Create a new key" in llm._advice("anthropic", "invalid_key", "claude")


@pytest.mark.parametrize("network, mode", [(True, "delete"), (False, "wal")])
def test_records_on_a_file_server_are_kept_in_the_way_that_is_safe_there(monkeypatch, tmp_path, network, mode):
    path = tmp_path / "memory.sqlite3"
    first = db.Database(path)  # made on this machine's own disk, and moved
    first.executescript("CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY, text TEXT)")
    first.execute("INSERT INTO notes (text) VALUES ('kept')")
    first.close()
    monkeypatch.setattr(db, "_on_a_network_disk", lambda p: network)
    one, two = db.Database(path), db.Database(path)
    assert one.execute("PRAGMA journal_mode").fetchone()[0] == mode
    for i in range(20):
        (one if i % 2 else two).execute("INSERT INTO notes (text) VALUES (?)", (str(i),))
    assert one.execute("SELECT count(*) AS n FROM notes").fetchone()["n"] == 21
    one.close()
    two.close()
    assert sqlite3.connect(path).execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_this_disk_is_of_this_machine(tmp_path):
    assert db._on_a_network_disk(str(tmp_path / "memory.sqlite3")) is False


@pytest.mark.parametrize("mounts, network", [
    ("/dev/sda1 / ext4 rw 0 0\nfiler:/home /home nfs4 rw 0 0\n", True), ("/dev/sda1 / ext4 rw 0 0\nC:\\134 /mnt/c 9p rw 0 0\n", False),
    ("filer:/ / nfs rw 0 0\n/dev/sdb1 /home ext4 rw 0 0\n", False), ("//srv/homes /home/my\\040files cifs rw 0 0\n/dev/sda1 / ext4 rw 0 0\n", False)])
def test_what_linux_says_about_its_disks(monkeypatch, mounts, network):
    import builtins
    import io
    import os

    real = builtins.open
    monkeypatch.setattr(db.os, "name", "posix")
    monkeypatch.setattr(db.os.path, "realpath", lambda p: p)
    monkeypatch.setattr(db.os.path, "exists", lambda p: p == "/proc/mounts" or os.path.lexists(p))
    monkeypatch.setattr(builtins, "open", lambda p, *a, **k: io.StringIO(mounts) if p == "/proc/mounts" else real(p, *a, **k))
    db._on_a_network_disk.cache_clear()
    found = db._on_a_network_disk("/home/sam/.sniffdog/memory.sqlite3")
    monkeypatch.undo()
    db._on_a_network_disk.cache_clear()
    assert found is network


def test_a_long_answer_ends_with_a_count(monkeypatch):
    dead = [{"ref": f"{'shop' if i % 3 else 'pay'}/w{i}", "cause": "OOMKilled" if i % 2 else "Crash", "headline": "x", "last_words": []} for i in range(151)]
    b = {"window": {"words": "24 hours"}, "casualties": dead, "also_noticed": [], "totals": {"workloads": 151}, "missing": [], "heading": []}
    monkeypatch.setattr("sniffdog.kit.kube", lambda **k: None)
    monkeypatch.setattr("sniffdog.brief_cli.collect", lambda *a, **k: (b, None))
    seen = look.what_died()
    assert len(seen["casualties"]) == look.MOST and seen["totals"]["workloads"] == 151
    left = seen["not_shown"]
    assert left["workloads"] == 131 == sum(left["by_namespace"].values()) == sum(left["by_cause"].values()) and "namespace" in left["how_to_see_them"]
    b["casualties"] = dead[:20]
    assert "not_shown" not in look.what_died()


def test_the_command_says_it_in_one_sentence(nowhere):
    ran = CliRunner().invoke(cli.app, ["memory"])
    assert ran.exit_code != 0 and "expect" not in ran.output


# ── a kubeconfig that can't be used says what is wrong with it ────────────────

ENTRY = "contexts:\n- name: prod\n  context: {cluster: %s, user: %s}\ncurrent-context: prod\n"
CLUSTER = "clusters:\n- name: shop\n  cluster: {server: 'https://127.0.0.1:1'}\n"
USER = "users:\n- name: sam\n  user: {token: x}\n"


@pytest.mark.parametrize("text, says, fix", [
    (CLUSTER + USER, "has shop, but no context", "kubectl config set-context <name> --cluster=shop"),
    (CLUSTER + USER + ENTRY % ("nope", "sam"), "The context prod names the cluster nope, and the kubeconfig has no such cluster", "It has: shop."),
    (CLUSTER + USER + ENTRY % ("shop", "eve"), "The context prod names the user eve, and the kubeconfig has no such user", "It has: sam."),
    ("apiVersion: v1\n", "lists no cluster", "sniffdog connect"), (None, "is a folder, not a file", "Point KUBECONFIG at the file in it")])
def test_a_kubeconfig_that_can_not_be_used(monkeypatch, tmp_path, text, says, fix):
    from backend.harness import kube

    path = tmp_path / "config"
    path.mkdir() if text is None else path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("KUBECONFIG", str(path))
    monkeypatch.delenv("SNIFFDOG_KUBE_CONTEXT", raising=False)
    status = kube.cluster_status()
    assert not status.ok and says in status.problem and fix in status.fix and "VPN" not in status.fix and "Expected object" not in status.problem, status

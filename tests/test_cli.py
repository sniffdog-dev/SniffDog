"""The ``sniffdog`` CLI against a local workspace: tracker, share/inbox, review, receipts, verify."""

import json

import pytest
from typer.testing import CliRunner

from backend.harness import FixMemory

from .harness_helpers import contract, prediction
from .test_receipts_collab import finished

runner = CliRunner()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    import sniffdog.backends as b

    db = tmp_path / "mem.sqlite3"
    monkeypatch.setenv("SNIFFDOG_MEMORY_DB", str(db))
    monkeypatch.setenv("SNIFFDOG_CHECKPOINT_DB", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("SNIFFDOG_USER", "alice")
    monkeypatch.setenv("SNIFFDOG_HARNESS_EXECUTOR", "none")
    monkeypatch.delenv("SNIFFDOG_SERVER_URL", raising=False)
    monkeypatch.delenv("SNIFFDOG_TOKEN", raising=False)
    monkeypatch.setattr(b, "HOME", tmp_path / "home")
    monkeypatch.setattr(b, "CREDENTIALS", tmp_path / "home" / "credentials.json")
    mem = FixMemory(db)
    finished(mem, "fc_done01", approved_by="alice")
    c = contract(cid="fc_open01", incident="inc-open")
    mem.record_incident(prediction(pid=c.incident_id))
    mem.add_proposed(c)
    mem.close()
    return tmp_path, monkeypatch


def cli(*args):
    from sniffdog.cli import app

    result = runner.invoke(app, list(args))
    return result


def test_tracker_lists_and_filters(env):
    r = cli("fixes")
    assert r.exit_code == 0, r.output
    assert "fc_done01" in r.output and "fc_open01" in r.output
    data = json.loads(cli("fixes", "--status", "confirmed", "--json").output)
    assert [f["id"] for f in data] == ["fc_done01"] and data[0]["evidence"] == "causal"
    assert json.loads(cli("fixes", "--by", "@alice", "--since", "7d", "--json").output)[0]["id"] == "fc_done01"
    assert cli("fixes", "--since", "soon").exit_code != 0


def test_fix_detail_shows_story_and_proof(env):
    r = cli("fix", "fc_done01")
    assert r.exit_code == 0, r.output
    assert "memory pressure" in r.output and "benefit +40.0% vs control" in r.output
    assert cli("fix", "fc_nope").exit_code == 1


def test_share_then_the_teammate_sees_it_in_their_inbox(env):
    _, mp = env
    assert cli("share", "fc_done01", "@priya", "--note", "same leak hit payments last week").exit_code == 0
    assert cli("comment", "fc_done01", "@priya can you check the heap?").exit_code == 0
    mp.setenv("SNIFFDOG_USER", "priya")
    r = cli("inbox")
    assert r.exit_code == 0, r.output
    assert "@alice shared fc_done01" in r.output and "same leak hit payments" in r.output
    assert "mentioned you" in r.output
    assert "inbox zero" in cli("inbox").output  # shown items are marked read


def test_reject_issues_a_receipt_that_verifies_offline_and_detects_tampering(env):
    tmp, _ = env
    r = cli("review", "fc_open01", "--reject", "--reason", "change freeze until 18:00")
    assert r.exit_code == 0 and "rejected" in r.output, r.output
    out = tmp / "fix.html"
    r = cli("report", "fc_open01", "-o", str(out))
    assert r.exit_code == 0 and "sealed receipt" in r.output, r.output
    assert cli("verify", str(out)).exit_code == 0
    assert cli("verify").exit_code == 0  # the ledger as a whole
    tampered = out.read_text(encoding="utf-8").replace("change freeze until 18:00", "approved, all good")
    (tmp / "forged.html").write_text(tampered, encoding="utf-8")
    r = cli("verify", str(tmp / "forged.html"))
    assert r.exit_code == 1 and "content hash mismatch" in r.output


def test_markdown_report_and_drafts(env):
    r = cli("report", "fc_done01", "--format", "md")
    assert r.exit_code == 0 and "## The proof" in r.output and "receipt #" in r.output
    assert "draft" in cli("report", "fc_open01").output  # no verdict yet: not sealed


def test_approving_without_a_cluster_says_so_instead_of_pretending(env):
    r = cli("review", "fc_open01", "--approve", "--yes")
    assert r.exit_code == 1 and "plan-only" in r.output


def test_watch_and_whoami(env):
    assert "default/checkout-api" in cli("watch", "default/checkout-api").output
    r = cli("whoami")
    assert "@alice (solo)" in r.output and "watching: default/checkout-api" in r.output
    assert "nothing" in cli("watch", "default/checkout-api", "--stop").output


def test_gitops_sync_without_config_says_how_to_set_it_up(env):
    r = cli("gitops", "sync")
    assert r.exit_code == 1 and "gitops.yaml" in r.output


def test_version_flag_prints_the_version_without_starting_chat():
    from sniffdog import __version__
    from sniffdog.cli import app

    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.output.strip() == f"sniffdog {__version__}"


def test_legacy_explains_itself_when_the_old_cli_is_not_installed(monkeypatch):
    import sys

    from sniffdog.cli import app

    monkeypatch.setitem(sys.modules, "sniffdog_cli", None)  # the compiled install has no legacy CLI
    result = runner.invoke(app, ["legacy", "status"])
    assert result.exit_code == 1
    assert "not part of this install" in result.output


def test_reading_the_tracker_does_not_load_the_agent_stack(tmp_path):
    """`sniffdog fixes` reads a local database. The model and graph libraries cost seconds to import, on every
    command, so they must only load for commands that think or act."""
    import subprocess
    import sys

    code = (
        "import sys\n"
        "from sniffdog.backends import LocalBackend\n"
        f"b = LocalBackend({str(tmp_path / 'm.sqlite3')!r}, {str(tmp_path / 'c.sqlite3')!r}, handle='alice')\n"
        "b.fixes(); b.whoami(); b.inbox(True); b.verify()\n"
        "print(sorted(m for m in ('langgraph', 'langchain_openai', 'langchain_core', 'openai', 'kubernetes', "
        "'deepagents') if m in sys.modules))\n")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[]"


def test_an_empty_tracker_says_how_fixes_get_there(tmp_path, monkeypatch):
    import sniffdog.backends as b

    monkeypatch.setenv("SNIFFDOG_MEMORY_DB", str(tmp_path / "empty.sqlite3"))
    monkeypatch.setenv("SNIFFDOG_CHECKPOINT_DB", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("SNIFFDOG_HARNESS_EXECUTOR", "none")
    monkeypatch.delenv("SNIFFDOG_SERVER_URL", raising=False)
    monkeypatch.delenv("SNIFFDOG_TOKEN", raising=False)
    monkeypatch.setattr(b, "HOME", tmp_path / "home")
    monkeypatch.setattr(b, "CREDENTIALS", tmp_path / "home" / "credentials.json")
    out = " ".join(cli("fixes").output.split())
    assert "No fixes yet." in out and "sniffdog referee connect" in out
    assert " ".join(cli("fixes", "--status", "confirmed").output.split()) == "no fixes match"  # a filter is not a first run
    assert "watch" in cli("inbox").output


def test_help_is_grouped_and_starts_with_what_a_new_user_needs():
    out = cli("help").output
    assert out.index("Start here") < out.index("Fixes") < out.index("Team")
    start = out[out.index("Start here"):out.index("Fixes")]
    assert all(name in start for name in ("chat", "setup", "doctor"))
    assert "legacy" not in out


def test_a_fix_nobody_classified_is_named_by_what_it_changes():
    from sniffdog.cli import _fix_name

    assert _fix_name("unknown:patch_container") == "patch container"
    assert _fix_name("oom:patch_memory_limit") == "oom:patch_memory_limit"
    assert _fix_name("") == "-"


def test_a_headless_run_names_the_command_that_approves_each_kind_of_change():
    """Seen on a real cluster: the agent proposed its own config fix and then told the person a command for a
    different kind of fix."""
    from sniffdog.cli import _headless_hint

    assert "sniffdog review fc_1 --approve" in _headless_hint("run_canary", {"contract_id": "fc_1"})
    assert "sniffdog referee approve sub_1" in _headless_hint("test_change", {"submission_id": "sub_1"})
    assert "sniffdog referee promote sub_1" in _headless_hint("ship_change", {"submission_id": "sub_1"})
    assert "nobody was asked" in _headless_hint("practice", {"action": "start"})


def test_ask_with_json_shows_its_progress_on_stderr_and_keeps_stdout_for_the_json(capsys):
    """A script (or a recording) sees each step as it happens; the JSON on stdout stays parseable."""
    from sniffdog.cli import _progress

    _progress(True)("k8s_get", {"kind": "pods", "namespace": "shop"})
    out = capsys.readouterr()
    assert out.out == "" and "›" in out.err and "shop" in out.err
    _progress(False)("k8s_get", {"kind": "pods", "namespace": "shop"})
    assert "›" in capsys.readouterr().out


def test_a_fix_whose_test_could_not_tell_is_tested_again_on_more_copies(env, monkeypatch):
    """"Test it again on 3 copies a side" was a dead end for a fix of Sniffdog's own agent: only another agent's could be repeated."""
    import asyncio

    import sniffdog.backends as b
    from backend.harness import Evidence, Outcome

    assert cli("review", "fc_open01", "--approve", "--yes", "--copies", "3").exit_code == 1  # nothing was tested yet
    backend = b.LocalBackend()
    backend.memory.record_outcome("fc_open01", Outcome.INCONCLUSIVE, Evidence.CAUSAL, {"detail": "it looked 12% better. Test it again on 3 copies a side to settle it"})
    ran = []

    def reviewed(self, cid, **kw):
        ran.append(cid)
        return {"outcome": "inconclusive", "evidence": "causal", "detail": "it looked 12% better. Test it again on 3 copies a side to settle it"}

    monkeypatch.setattr(b.LocalBackend, "review", reviewed)
    monkeypatch.setattr(b, "on_its_cluster", lambda *a: None)
    out = cli("review", "fc_open01", "--approve", "--yes", "--copies", "3")
    [new] = ran
    said = " ".join(out.output.split())
    assert out.exit_code == 0 and new != "fc_open01" and f"the same fix once more, as {new}, on 3 copies a side" in said, out.output
    assert f"sniffdog review {new} --approve --copies 3" in said, said
    old, again = backend.memory.get_attempt("fc_open01"), backend.memory.get_attempt(new)
    assert again.status == "proposed" and old.outcome is Outcome.INCONCLUSIVE, "the first result stays as it was"
    assert again.contract.actions == old.contract.actions and again.contract.expectations == old.contract.expectations
    plan = asyncio.run(backend.harness().plan_copies(again.contract))
    assert plan["copies"] == 3
    assert cli("review", "--approve", "--copies", "3").exit_code == 2 and cli("review", new, "--reject", "--reason", "x", "--copies", "3").exit_code == 2

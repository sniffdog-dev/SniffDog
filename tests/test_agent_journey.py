"""The whole way of an agent, with the real program: a crash, the look at it, a fix, the person's yes, the wait, the verdict, the
proof, production, and going on in another session. Every process is a real one; only the cluster is pretend (tests/living.py), and
the judge's clock runs faster."""

import os
import shutil
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from .living import Living
from .mcp_client import McpClient
from .pretend import command

W = {"namespace": "shop", "deployment": "payments"}
FIX = {"workload": W, "change": [{"container": "app", "env": {"CACHE_MB": "80"}}],
       "claim": {"metric": "memory_usage", "direction": "down", "min_effect_pct": 20},
       "incident": {"summary": "payments is killed: its cache is larger than its memory limit", "reason": "oom_leak"}, "sure_pct": 85}
FASTER = '''"""Where a fix is tested or shipped, the judge's own clock runs thirty times faster; and the server waits for less."""
import sys
if {"promote", "approve"} & set(sys.orig_argv) or "run_approved" in " ".join(sys.orig_argv):
    import asyncio, time
    from backend.harness import loop
    make = loop.FixHarness.__init__
    assert {"clock", "sleep"} <= set(make.__kwdefaults__)
    make.__kwdefaults__.update(clock=lambda: time.monotonic() * 30, sleep=lambda s: asyncio.sleep(s / 30))
if "mcp" in sys.orig_argv:
    from sniffdog import mcp
    mcp.OTHER_CLIENTS_WAIT = 4
'''


def yes(question):
    return {"action": "accept", "content": {"decision": "Run the test", "call": "It will work"}}


@pytest.fixture()
def cluster():
    with Living() as c:
        c.shop()
        (c.folder / "faster").mkdir()
        (c.folder / "faster" / "sitecustomize.py").write_text(FASTER, encoding="utf-8")
        yield c


@pytest.fixture()
def far_from_english(cluster):
    """The same machine with spaces and other letters in every folder it uses, and in the person's name."""
    base = cluster.folder / "Zoë Müller & Söhne (α) 日本"
    home, work, temp, kubeconfig = base / "home", base / "my project's code", base / "tmp dir", base / "kube конфиг.yaml"
    for d in (home, work, temp):
        d.mkdir(parents=True)
    shutil.copy(cluster.kubeconfig, kubeconfig)
    cluster.cwd = str(work)
    cluster.odd = {"USERNAME": "Zoë Müller", "USER": "Zoë Müller", "KUBECONFIG": str(kubeconfig), "SNIFFDOG_HOME": str(home / ".sniffdog"),
                   "HOME": str(home), "USERPROFILE": str(home), "TEMP": str(temp), "TMP": str(temp), "TMPDIR": str(temp)}
    return cluster


def as_dev(cluster, **more) -> dict:
    path = os.pathsep.join([str(cluster.folder / "faster"), cluster.env()["PYTHONPATH"]])
    return {"USERNAME": "dev", "USER": "dev", "PYTHONPATH": path, **getattr(cluster, "odd", {}), **more}


def session(cluster, **kw) -> McpClient:
    return McpClient([*command(), "mcp", "--agent", "claude"], cluster.env(**as_dev(cluster)),
                     **{"answer": yes, "cwd": getattr(cluster, "cwd", str(cluster.home)), **kw})


def setting(cluster) -> str:
    dep = cluster.get("apps/v1", "deployments", "payments", "shop")
    return next(e["value"] for e in dep["spec"]["template"]["spec"]["containers"][0]["env"] if e["name"] == "CACHE_MB")


def test_from_the_crash_to_production_and_on_the_next_day(cluster):
    with session(cluster) as c:
        assert "tests Kubernetes fixes" in c.hello["instructions"][:512] and "history without inputs" in c.hello["instructions"][:512]
        died = c.call("what_died").data["casualties"][0]
        assert died["ref"] == "shop/payments" and "OOMKilled" in died["headline"]
        seen = c.call("check_workload", **W).data
        assert seen["fix_can_be_tested_on_a_copy"] and "memory_usage" in seen["can_claim"]
        sid = c.call("submit_fix", **FIX).data["submission_id"]
        assert c.call("get_verdict", submission_id=sid).data["outcome"] == "awaiting_approval"

        asked = c.call("ask_person", submission_id=sid).data
        assert asked["started"] and "CACHE_MB=80" in c.asked[0]["message"]
        assert "does not wait for a decision" in c.call("ask_person", submission_id=sid).data["why"]  # not asked twice
        other = c.call("submit_fix", **{**FIX, "change": [{"container": "app", "env": {"CACHE_MB": "60"}}]})
        assert other.error and sid in other.text and "get_verdict" in other.text

        waited = c.call("get_verdict", submission_id=sid, wait_seconds=900, timeout=120)
        assert waited.data["outcome"] == "confirmed" and waited.data["words"] == "proven", waited.text
        assert waited.progress and any("with the fix" in str(p.get("message")) for p in waited.progress)  # what the person sees meanwhile
        assert setting(cluster) == "230"  # the deployment itself was not changed
        assert "### Sniffdog test: proven" in c.call("proof", submission_id=sid).text
        assert c.stray == []  # nothing but messages on the pipe

    refused = cluster.sniffdog("referee", "promote", sid, "--yes", **as_dev(cluster))
    assert refused.code != 0 and "needs a person at a terminal" in refused.text and setting(cluster) == "230"
    shipped = cluster.sniffdog("referee", "promote", sid, "--yes", timeout=120, **as_dev(cluster, SNIFFDOG_UNATTENDED_APPROVE="1"))
    assert shipped.code == 0 and setting(cluster) == "80", shipped.text

    with session(cluster) as c:  # another day, a new conversation that knows nothing
        found = c.call("history").data
        assert [f["id"] for f in found["latest"]] == [sid] and found["latest"][0]["promotion"] == "applied" and found["open"] == []
        assert c.call("get_verdict", submission_id=sid).data["production_touched"] is True
        assert c.call("check_workload", **W).data["already_tried"]


def test_the_server_is_restarted_in_the_middle(cluster, far_from_english):
    """The client ends the server while a test runs. The test is a process of its own: the next server finds its verdict. All of it
    in folders with spaces and letters that are not English."""
    with session(cluster) as c:
        sid = c.call("submit_fix", **{**FIX, "incident": {"summary": "payments fällt um: „zu wenig Speicher“ 日本"}}).data["submission_id"]
        assert c.call("ask_person", submission_id=sid).data["started"]
    with session(cluster) as c:
        found = c.call("history").data["open"] or c.call("history").data["latest"]
        assert found[0]["id"] == sid
        assert c.call("get_verdict", submission_id=found[0]["id"], wait_seconds=900, timeout=120).data["outcome"] == "confirmed"
        film = c.call("replay", test=sid, show=False).data["file"]
        assert "日本" in film and os.path.getsize(film) > 10_000 and c.stray == []


def test_two_sessions_that_meet_in_the_first_moment():
    """Two servers that open brand-new records together: one of them used to end its first submission with "database is locked"."""
    from sniffdog.mcp import LazyBackend, beside_others

    def fails(*problems):
        left = list(problems)

        def do(*_):
            if left:
                raise left.pop(0)
            return SimpleNamespace(works=True)
        return do

    assert LazyBackend(fails(sqlite3.OperationalError("database is locked"))).works
    assert beside_others(fails(sqlite3.IntegrityError("UNIQUE constraint failed: users.handle")), "claude").works
    with pytest.raises(sqlite3.OperationalError, match="disk I/O"):  # anything else is said at once
        beside_others(fails(sqlite3.OperationalError("disk I/O error")))


def test_two_sessions_at_once(cluster):
    """Two agents on one machine, at the same moment: both work, and each hears about the other's fix."""
    with session(cluster) as a, session(cluster) as b:
        got = {}

        def submit(client, where):
            got[where] = client.call("submit_fix", **{**FIX, "workload": {"namespace": "shop", "deployment": where}})

        together = [threading.Thread(target=submit, args=job) for job in ((a, "payments"), (b, "web"))]
        for t in together:
            t.start()
        for t in together:
            t.join()
        assert not got["payments"].error and not got["web"].error, (got["payments"].text, got["web"].text)
        first = got["payments"].data["submission_id"]
        late = b.call("submit_fix", **FIX)
        assert late.error and first in late.text and "ask_person" in late.text
        assert {f["id"] for f in b.call("history").data["open"]} == {first, got["web"].data["submission_id"]}


@pytest.mark.parametrize("name", ["cursor-vscode", "gemini-cli-mcp-client"])
def test_a_client_we_do_not_know_shows_no_dialog(cluster, name):
    """Some clients answer dialogs by themselves: there the person gets a command, whatever the client says it can do."""
    with session(cluster, name=name) as c:
        sid = c.call("submit_fix", **FIX).data["submission_id"]
        asked = c.call("ask_person", submission_id=sid).data
        assert c.asked == [] and asked["decision"] == "not asked" and f"`sniffdog referee approve {sid}`" in asked["next"]


def test_a_client_that_ends_long_calls_gets_there_too(cluster):
    """Most clients give up on a call after a minute, and have no dialogs: the person approves at a terminal, and every wait ends
    before the client would end it, says how things stand and what to do next."""
    from sniffdog import mcp

    assert 30 <= mcp.OTHER_CLIENTS_WAIT <= 55  # in this test the server waits for 4 seconds instead, see FASTER
    with session(cluster, name="codex-mcp-client", answer=None) as c:
        sid = c.call("submit_fix", **FIX).data["submission_id"]
        waiting = c.call("get_verdict", submission_id=sid, wait_seconds=900, timeout=20)
        assert waiting.data["outcome"] == "awaiting_approval" and 3 < waiting.took < 15
        ran = {}
        terminal = threading.Thread(target=lambda: ran.update(r=cluster.sniffdog(
            "referee", "approve", sid, timeout=120, **as_dev(cluster, SNIFFDOG_UNATTENDED_APPROVE="1"))))
        terminal.start()
        calls = []
        while not calls or calls[-1].data["outcome"] in ("awaiting_approval", "running") and len(calls) < 40:
            calls.append(c.call("get_verdict", submission_id=sid, wait_seconds=900, timeout=20))
        terminal.join()
        assert ran["r"].code == 0, ran["r"].text
        assert calls[-1].data["outcome"] == "confirmed" and len(calls) > 1 and all(one.took < 15 for one in calls)
        running = [one.data for one in calls if one.data["outcome"] == "running"]
        assert running and all("get_verdict again" in one["next"] for one in running)
        assert any("with the fix" in one.get("so_far", "") for one in running)  # it can tell the person something meanwhile

"""Where the CLI's workspace lives: in this process, on this machine.

With Sniffdog Team (the add-on, see ``addons``) a team backend extends this one: everything still runs here, and
records are shared with the team.
"""

from __future__ import annotations

import asyncio
import contextlib
import getpass
import hashlib
import itertools
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

from . import names
from .later import httpx


def _home() -> Path:
    if named := os.getenv("SNIFFDOG_HOME"):
        return Path(named)
    try:
        return Path.home() / ".sniffdog"
    except RuntimeError:  # a container that runs as a user nobody knows, with no HOME
        return Path(tempfile.gettempdir()) / f".sniffdog-{os.getuid() if hasattr(os, 'getuid') else 0}"


HOME = _home()


def own_folder() -> None:
    """Records, the last words of pods, notes: nothing of it is for other people with an account on this machine, so nobody else gets
    into the folder. One that somebody has chosen themselves (SNIFFDOG_HOME) stays as they have made it."""
    HOME.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt" and not os.getenv("SNIFFDOG_HOME"):
        st = HOME.stat()
        if st.st_uid == os.getuid() and st.st_mode & 0o077:
            HOME.chmod(0o700)
CREDENTIALS = HOME / "credentials.json"

# ── tests in flight ─────────────────────────────────────────────────────────
# While a process runs a test it keeps a marker file fresh. That lets the next `sniffdog` command tell a test
# that is still running somewhere from one whose process died mid-test, which it then cleans up
# (LocalBackend.recover_interrupted): test copies removed, an applied change rolled back.

BEAT_SECONDS, STALE_SECONDS = 10.0, 45.0
_marker_ids = itertools.count()


def _marker_prefix(memory_path: str) -> str:
    return hashlib.sha256(str(memory_path).encode("utf-8")).hexdigest()[:12]


@contextlib.contextmanager
def test_in_flight(memory_path: str):
    """Hold a fresh marker for as long as this process is running a test against ``memory_path``."""
    path = HOME / "running" / f"{_marker_prefix(memory_path)}-{os.getpid()}-{next(_marker_ids)}.beat"
    stop = threading.Event()

    def beat() -> None:
        while not stop.wait(BEAT_SECONDS):
            try:
                path.touch()
            except OSError:
                pass

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    except OSError:
        pass
    threading.Thread(target=beat, name="sniffdog-test-beat", daemon=True).start()
    try:
        yield
    finally:
        stop.set()
        try:
            path.unlink()
        except OSError:
            pass


def someone_is_testing(memory_path: str) -> bool:
    """Is any process running a test against this fix memory right now? Markers left by dead processes are removed."""
    alive, now = False, time.time()
    try:
        markers = list((HOME / "running").glob(f"{_marker_prefix(memory_path)}-*.beat"))
    except OSError:
        return False
    for marker in markers:
        try:
            if now - marker.stat().st_mtime < STALE_SECONDS:
                alive = True
            else:
                marker.unlink()
        except OSError:
            pass
    return alive


_RUNNING: dict[int, tuple] = {}  # what this process runs in the cluster right now: its loop, its task, and when it is over


def _run_here(work):
    """``asyncio.run`` for something that ``stop_tests`` can stop from another thread."""
    over = threading.Event()

    async def held():
        _RUNNING[id(over)] = (asyncio.get_running_loop(), asyncio.current_task(), over)
        return await work

    try:
        return asyncio.run(held())
    finally:
        _RUNNING.pop(id(over), None)
        over.set()


def tests_running() -> bool:
    """Is this process testing something? In a chat a test runs on a thread of its own, also after its answer was stopped."""
    return bool(_RUNNING)


def stop_tests(seconds: float = 30.0) -> bool:
    """Stop them and wait until they have cleaned up after themselves (copies removed, a change put back). False when that took
    too long: then the next command does it."""
    waiting, until = list(_RUNNING.values()), time.monotonic() + seconds
    for loop, task, _ in waiting:
        loop.call_soon_threadsafe(task.cancel)
    return all([over.wait(max(0.0, until - time.monotonic())) for *_, over in waiting])


class CLIError(RuntimeError):
    """A failure to show the user as-is (no traceback)."""


class Waiting(CLIError):
    """A workload takes one fix at a time, and an earlier one still waits for a person. Its text is the referee's, which is about
    a test that runs (the MCP server goes by it); ``sentence`` is what a person at a terminal reads."""

    def __init__(self, said: str, sid: str) -> None:
        super().__init__(said)
        self.sid = sid
        self.sentence = (f"a fix for this workload already waits for a decision ({sid}). `sniffdog referee approve {sid}` tests it. To "
                         f"replace it, withdraw it first: `sniffdog referee reject {sid} --reason \"replaced\"`")


def local_identity() -> str:
    raw = os.getenv("SNIFFDOG_USER", "")
    if not raw:
        try:
            raw = getpass.getuser()
        except (ImportError, KeyError, OSError):  # a container that runs as a number without a name
            raw = "me"
    handle = re.sub(r"[^a-z0-9._-]+", "-", raw.lower()).strip("-.") or "me"
    return handle[:39]


def _default_path(env: str, home_name: str) -> str:
    """Never a file of the folder somebody happens to be in: a repository could bring a fix memory of its own."""
    if os.getenv(env) or os.getenv("SNIFFDOG_DATABASE_URL"):
        from backend.harness.db import database_url

        return database_url(env, "")
    return str(HOME / home_name)


def load_credentials() -> dict | None:
    if os.getenv("SNIFFDOG_SERVER_URL") and os.getenv("SNIFFDOG_TOKEN"):
        return {"server": os.environ["SNIFFDOG_SERVER_URL"], "token": os.environ["SNIFFDOG_TOKEN"]}
    return saved_credentials()


def saved_credentials() -> dict | None:
    """The person logged in on this machine (`sniffdog login`), whatever identity this process itself runs with."""
    try:
        return json.loads(CREDENTIALS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def save_credentials(server: str, token: str, *, handle: str | None = None) -> Path:
    from . import files

    data = {"server": server.rstrip("/"), "token": token, **({"handle": handle} if handle else {})}
    files.write(CREDENTIALS, json.dumps(data), private=True)
    return CREDENTIALS


_VERDICT = {"confirmed": "proven", "refuted": "not_proven", "aborted": "made_worse", "inconclusive": "couldnt_tell"}


def _report_verdict(result, via: str) -> None:
    """Count a finished test. Once the person was told (``telemetry.told``), what was wrong, why and what kind of change was
    tested go with it, as words from the lists in ``backend/harness/cases.py``. Never a name, a value or a sentence."""
    from backend.harness import cases

    from . import telemetry

    outcome = str((result or {}).get("outcome") or (result or {}).get("status") or "") if isinstance(result, dict) else ""
    if outcome in _VERDICT or outcome in ("held", "blocked", "failed_to_apply", "rolled_back"):
        said = _VERDICT.get(outcome, outcome)
        compared = result.get("tested_on_copy") is not False or bool((result.get("verdict") or result).get("compared")
                                                                     or result.get("part"))
        if said == "proven" and (not compared or result.get("evidence") == "canary"):
            said = "improved"  # checked before and after only, or on too few pods: never a proof
        if said == "proven" and ((result.get("verdict") or {}).get("words") or result.get("words")) == "weak proof":
            said = "improved"
        case = result.get("case") if outcome in _VERDICT and result.get("evidence") in ("causal", "canary") and telemetry.told() else None
        telemetry.event("verdict", outcome=said, via=via, evidence=str(result.get("evidence") or ""), **cases.checked(case))


def left_over(path: str) -> str:
    """What earlier commands left for the next one to look after in the cluster: "running", a test whose process died;
    "copies", test copies that could not be removed; "late", a change that waited on some of a workload's pods until its time was up; or "". One read of the local memory."""
    import sqlite3

    con = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=0.5)
    try:
        if con.execute("SELECT 1 FROM attempts WHERE status='running' LIMIT 1").fetchone():
            return "running"
        if con.execute("SELECT 1 FROM attempts WHERE detail LIKE ? LIMIT 1", ('%"copies_left": {%',)).fetchone():
            return "copies"
        for (detail,) in con.execute("SELECT detail FROM attempts WHERE status='finished' AND detail LIKE ?", ('%"state": "held"%',)):
            part, now = (json.loads(detail) or {}).get("part") or {}, time.time()
            if part.get("state") == "held" and now > part.get("until", now) + 600 and now > part.get("looked", 0) + 3600:
                return "late"
        return ""
    finally:
        con.close()


def on_its_cluster(backend, cid: str) -> None:
    """Say no where another cluster is connected than the one the fix is for, before a question about it is asked."""
    if why := getattr(backend, "wrong_cluster", lambda _: "")(cid):
        raise CLIError(why)


def in_the_cluster(backend, cid: str, seconds: float = 8.0) -> list[str]:
    """What approving this fix changes in production, one thing a line, or [] when that can't be read in time."""
    look = getattr(backend, "how_it_runs", None)
    if look is None:
        return []
    from concurrent.futures import ThreadPoolExecutor

    pool = ThreadPoolExecutor(1)  # this may be asked for in the middle of a conversation, whose loop is running
    try:
        return list(pool.submit(look, cid).result(timeout=seconds))
    except Exception:  # noqa: BLE001 - the general rule is said instead
        return []
    finally:
        pool.shutdown(wait=False)


def get_backend() -> "LocalBackend":
    """Solo, or (with Sniffdog Team installed and a saved team login) the add-on's team backend."""
    creds = load_credentials()
    if creds:
        from . import addons

        return addons.backend(creds)
    return LocalBackend()


# ── local: the workspace in this process ─────────────────────────────────────

class LocalBackend:
    mode = "local"

    on_event: Callable[[dict], None] | None = None  # who hears how a change goes, while it goes

    def __init__(self, memory_path: str | None = None, checkpoint_path: str | None = None,
                 handle: str | None = None) -> None:
        from backend.harness import FixMemory
        from backend.harness.collab import Workspace

        self.memory_path = memory_path or _default_path("SNIFFDOG_MEMORY_DB", "memory.sqlite3")
        self.checkpoint_path = checkpoint_path or _default_path("SNIFFDOG_CHECKPOINT_DB", "checkpoints.sqlite3")
        self.memory = FixMemory(self.memory_path)
        self.ws = Workspace(self.memory)
        self.me = self.ws.ensure_user(handle or local_identity())
        self._harness = None

    def _wrap(self, fn, *args, **kwargs):
        from backend.harness.collab import Forbidden, NotFound

        try:
            return fn(*args, **kwargs)
        except NotFound as e:
            raise CLIError(f"not found: {str(e).strip(chr(39))}") from None
        except (Forbidden, ValueError) as e:
            raise CLIError(str(e)) from None

    def whoami(self) -> dict:
        return {**self.me.to_dict(), "mode": "local", "memory": self.memory_path,
                "watching": self.ws.watching(self.me)}

    def fixes(self, **filters) -> list[dict]:
        return self.ws.fixes(self.me, **filters)

    def fix(self, cid: str) -> dict:
        return self._wrap(self.ws.fix, self.me, cid)

    def receipt(self, cid: str) -> dict:
        return self._wrap(self.ws.receipt, self.me, cid)

    def share(self, cid: str, to: str, note: str) -> dict:
        self._wrap(self.ws.ensure_user, to)  # solo mode: teammates exist once named
        return self._wrap(self.ws.share, self.me, cid, to, note)

    def inbox(self, unread_only: bool) -> list[dict]:
        return self.ws.inbox(self.me, unread_only=unread_only)

    def mark_read(self, item_id: str | None = None) -> int:
        return self.ws.mark_read(self.me, item_id)

    def comment(self, cid: str, body: str) -> dict:
        return self._wrap(self.ws.comment, self.me, cid, body)

    def assign(self, cid: str, handle: str) -> dict:
        self._wrap(self.ws.ensure_user, handle)
        return self._wrap(self.ws.assign, self.me, cid, handle)

    def watch(self, service: str, on: bool = True) -> list[str]:
        return self.ws.watch(self.me, service) if on else self.ws.unwatch(self.me, service)

    def verify(self) -> dict:
        return self.ws.verify_ledger()

    def incidents(self, limit: int = 20) -> list[dict]:
        return self.memory.list_incidents(limit)

    def report_incident(self, namespace: str, deployment: str, failure_type: str, summary: str) -> str:
        """Record an incident the agent observed on the cluster (no Alertmanager needed) and return its id.

        It goes through the same translation an alert does, so the planner treats it identically."""
        import hashlib
        from datetime import datetime, timezone

        from backend.harness import alertmanager

        now = datetime.now(timezone.utc)
        fp = hashlib.sha1(f"{namespace}/{deployment}/{failure_type}".encode()).hexdigest()[:16]
        tr = alertmanager.translate({"alerts": [{
            "status": "firing", "fingerprint": fp, "startsAt": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "labels": {"alertname": f"Observed:{failure_type}", "sniffdog_failure_type": failure_type,
                       "namespace": namespace, "deployment": deployment, "severity": "warning"},
            "annotations": {"description": summary[:500]}}]})
        if not tr.incidents:
            raise CLIError(tr.skipped[0].reason if tr.skipped else "could not turn that into an incident")
        inc = tr.incidents[0]
        inc["source"] = "agent"
        self.memory.record_incident(inc)
        return inc["id"]

    def plan(self, incident_id: str) -> dict:
        prediction = self.memory.get_prediction(incident_id)
        if prediction is None:
            raise CLIError(f"no incident {incident_id}")
        plan = self._run(lambda h: h.plan(prediction), close=True)
        for proposal in plan.proposals:
            self._made_here(proposal.contract.id)
        return plan.to_dict()

    # ── a fix belongs to the cluster it was proposed on ──

    def _made_here(self, cid: str) -> None:
        """Note which cluster a fix is for: the same namespace and name on another cluster are another workload."""
        from backend.harness import kube

        if ident := kube.cluster_id():
            self.memory.annotate(cid, "made_for", {"id": ident, "name": kube.cluster_label()})

    def wrong_cluster(self, cid: str) -> str:
        """Why this fix may not run where this machine is connected now; empty when it may. ``cid``: a fix or a submission."""
        from backend.harness import kube

        if cid.startswith("sub_"):
            cid = self._referee_read(lambda r: r._row(cid))["contract_id"]
        attempt = self.memory.get_attempt(cid)
        detail = (attempt.detail if attempt is not None else None) or {}
        made = detail.get("made_for") or {}
        name, here = made.get("name") or str(detail.get("cluster") or ""), kube.cluster_label()
        if made.get("id"):
            same = made["id"] == (kube.cluster_id() or made["id"])
        else:  # proposed before 0.4.2: only the name of the context was kept
            same = not name or name == (kube.current_context() or name)
        if same:
            return ""
        other = f"another cluster that is also called {here}" if name == here else f"the cluster {here}"
        return (f"this fix was proposed for the cluster {name}, and you are connected to {other}. Nothing was changed. Choose the right "
                "one with `sniffdog connect`, then do this again. If it is the same cluster with a new certificate, submit the fix again")

    def _on_its_cluster(self, cid: str) -> None:
        if why := self.wrong_cluster(cid):
            raise CLIError(why)

    def missing_rights(self, contract: dict, on_a_copy: bool) -> str:
        """What this account may not do that this change needs, in words; empty when nothing is known to be missing."""
        from backend.harness import rights

        api = getattr(getattr(self.harness().executor, "_apps", None), "api_client", None)
        actions = [a for a in contract.get("actions") or [] if a.get("kind") not in ("notify", "manual")]
        if not hasattr(api, "configuration") or not actions:  # a demo, or tests with clients of their own
            return ""
        lacks = rights.missing(api, actions[0].get("namespace") or "", rights.for_change(actions, on_a_copy))
        return f"in {actions[0].get('namespace')} your account lacks {rights.words(lacks)}" if lacks else ""

    def _may(self, contract: dict, on_a_copy: bool) -> None:
        """Said before anything starts: a right that is missing in the middle would use the proposal up for nothing."""
        from backend.harness.rights import HOW_TO_GET_THEM

        if lacks := self.missing_rights(contract, on_a_copy):
            raise CLIError(f"{lacks}, which {'this test' if on_a_copy else 'this change'} needs. Nothing was started, and the fix still "
                           f"waits. Approve it again once you have these rights ({HOW_TO_GET_THEM}), or let someone approve it who has them")

    def how_it_runs(self, cid: str) -> list[str]:
        """What approving this fix changes in production, as the cluster is now, one thing a line. Empty when it is tried on
        copies first, or when nothing could be read: then the general rule is what can be said."""
        att = self._wrap(self.ws.attempt, self.me, cid)
        try:
            self._on_its_cluster(cid)  # a workload of the same name on another cluster has other pods
            return self._run(lambda h: h.production_lines(att.contract), close=True)
        except Exception:  # noqa: BLE001 - the question before the approval is still asked
            return []

    def dry_run(self, cid: str) -> dict:
        self._wrap(self.ws.attempt, self.me, cid)
        self._need_cluster("nothing to dry-run against")
        return self._run(lambda h: h.execute(cid, dry_run_only=True), close=True).to_dict()

    # ── the referee: other agents' fixes, proven on a copy ───────────────

    def create_agent(self, name: str, namespaces: list[str] | None = None) -> dict:
        agent, token = self._wrap(self.ws.create_agent, name, namespaces)
        return {"handle": agent.handle, "token": token, "callback_secret": self.ws.agent_secret(agent.handle)}

    def ensure_agent(self, name: str) -> None:
        """Register a local agent if it isn't yet (the MCP server does this for the agent it was started for:
        installing the plugin is the connection). Agents can submit; only a person approves."""
        short = (name or "").removeprefix("agent:")
        if short and self.ws.user(f"agent:{short}") is None:
            try:
                self._wrap(self.ws.create_agent, short, None)
            except CLIError:
                if self.ws.user(f"agent:{short}") is None:  # else another session registered it at this moment
                    raise

    @staticmethod
    def _record_change(referee, sid: str, result: dict) -> None:
        """A change that reached the workload itself goes into the history: what it was, and whether it stayed."""
        from backend.harness import journal
        from backend.harness.wording import history_line

        try:
            if not result.get("production_touched"):
                return
            row = referee._row(sid)
            contract = referee.harness.memory.get_attempt(row["contract_id"]).contract.model_dump(mode="json")
            view = result.get("verdict") or {}
            part = (view.get("part") or {}) if not result.get("promotion") else {}  # only some of its own pods had it, for a test
            did = f"tried on {part['size']} of {part['of']} pods" if part else "shipped"
            if view.get("words") == "not undone" or result.get("promotion") == "failed":
                kind, fate = "referee.failed", f"{did}, and could not be undone: check it by hand"
            elif view.get("put_back") or result.get("promotion") == "rolled_back":
                kind, fate = "referee.tried" if part else "referee.undone", f"{did}, then put back"
            else:
                kind, fate = "referee.tried" if part else "referee.shipped", did
            claimed, target = (contract.get("expectations") or [{}])[0].get("metric") or "", row["deployment"]
            journal.write(kind, f"{fate}: {history_line(contract)}", ref=sid, namespace=row["namespace"], workload=names.plain(target),
                          detail={"metric": claimed, **({"target": target} if "/" in target else {})})
        except Exception:  # noqa: BLE001 - the record of a change never hides how it went
            return

    @staticmethod
    def _record_merge(h, contract_id: str) -> None:
        """A fix that shipped through its pull request goes into the history like one that shipped directly."""
        from backend.harness import journal
        from backend.harness.wording import history_line

        from . import guard_context as G

        try:
            sub = G._rows(G._memory_path(), "SELECT id, namespace, deployment FROM referee_submissions WHERE contract_id = ?",
                          (contract_id,))
            if not sub:
                return
            contract, target = h.memory.get_attempt(contract_id).contract.model_dump(mode="json"), sub[0]["deployment"]
            journal.write("referee.shipped", f"shipped by pull request: {history_line(contract)}", ref=sub[0]["id"],
                          namespace=sub[0]["namespace"], workload=names.plain(target),
                          detail={"metric": (contract.get("expectations") or [{}])[0].get("metric") or "",
                                  **({"target": target} if "/" in target else {})})
        except Exception:  # noqa: BLE001 - the record of a change never hides how it went
            return

    def _referee(self, op):
        from backend.harness.referee import Locked, NotPromotable, Referee, Refused

        async def go(h):
            if self.on_event is not None:
                h.subscribe(self.on_event)
            return await op(Referee(h, workspace=self.ws))

        try:
            return self._run(go)
        except Locked as e:
            sid = e.active_id
            waits = self._referee_read(lambda r: r._row(sid))["status"] == "awaiting_approval"
            raise (Waiting(str(e), sid) if waits else CLIError(str(e))) from None
        except (Refused, NotPromotable) as e:
            raise CLIError(str(e)) from None

    def referee_submit(self, payload: dict, agent: str | None = None) -> dict:
        from pydantic import ValidationError

        from backend.harness.referee import Submission

        name = (agent or "").removeprefix("agent:")
        who = self.ws.user(f"agent:{name}") if name else None
        if who is None or who.kind != "agent":
            raise CLIError(f"no agent '{name or '?'}' here yet: run `sniffdog referee connect {name or '<name>'}` first")
        try:
            sub = Submission.model_validate(payload)
        except ValidationError as e:
            raise CLIError(_validation_text(e)) from None
        self._need_cluster("nothing was submitted")
        result = self._referee(lambda r: r.submit(sub, who))
        if result.get("contract_id"):
            self._made_here(result["contract_id"])
        if result.get("status") == "awaiting_approval" and (
                lacks := self.missing_rights(self.referee_contract(result["submission_id"]), result.get("tested_on_copy") is not False)):
            result["missing_rights"] = f"{lacks}, which the test needs: approving it here would not start it"
        from . import telemetry

        telemetry.event("fix_submitted", via="referee", blocked=result.get("status") == "blocked")
        if result.get("status") == "awaiting_approval":
            from . import slack_post

            slack_post.test(result["submission_id"], who.handle)
        return result

    def _referee_read(self, fn):
        """Verdicts and the scorecard are read from the fix memory: no cluster, model or graph needed."""
        from types import SimpleNamespace

        from backend.harness.referee import Referee, Refused

        try:
            return fn(Referee(SimpleNamespace(memory=self.memory), workspace=self.ws))
        except Refused as e:
            raise CLIError(str(e)) from None

    def referee_view(self, sid: str) -> dict:
        view = self._referee_read(lambda r: r.view(sid))
        if more := again_on(view.get("outcome"), view.get("sentence")):  # how, and not only that
            view["again"] = {"copies": more, "command": f"sniffdog referee approve {sid} --copies {more}"}
        return view

    def referee_not_to_ship(self, sid: str) -> str:
        """Why this one does not go into production; "" when a person may send it there."""
        return self._referee_read(lambda r: r.not_to_ship(sid))

    def referee_again(self, sid: str, copies: int) -> dict:
        """The same change once more, on this many copies: a submission of its own, which waits for its approval."""
        from dataclasses import replace

        from backend.harness.causal import CausalConfig

        row = self._referee_read(lambda r: r._row(sid))
        if row["status"] != "inconclusive":
            raise CLIError(f"{sid} is {self.referee_view(sid)['words']}. Only a test that could not tell is repeated on more copies")
        h = self.harness()
        kept, h.causal = h.causal, replace(h.causal or CausalConfig(), replicas=copies)
        try:
            return self.referee_submit(json.loads(row["payload"]), row["agent"])
        finally:
            h.causal = kept

    def referee_contract(self, sid: str) -> dict:
        """The exact contract a submission holds on this machine, values included: what its approver must see. (A
        team's own copy has them sealed.)"""
        row = self._referee_read(lambda r: r._row(sid))
        return self.memory.get_attempt(row["contract_id"]).contract.model_dump(mode="json")

    def referee_approve(self, sid: str, *, changes_production: bool = False, by: str = "") -> dict:
        """``changes_production``: the person was shown that this one changes the deployment itself, not a copy. ``by``: who said
        yes, when that is not the person whose machine this is (a press in Slack)."""
        from . import race

        self._on_its_cluster(sid)
        if self._referee_read(lambda r: r._row(sid))["status"] == "awaiting_approval":
            view = self.referee_view(sid)
            self._may(self.referee_contract(sid), view.get("on_copy", True) and view.get("tested_on_copy") is not False)
        with race.following(self, sid):  # for whoever is watching: the verdict never reads it
            async def go(r):
                done = await r.approve(sid, by or self.me.handle, changes_production=changes_production)
                self._record_change(r, sid, done)
                return done
            try:
                result = self._referee(go)
            except (KeyboardInterrupt, asyncio.CancelledError):  # stopped: the workload is free for the next fix
                from backend.harness.referee import RefereeStore, settle_interrupted

                settle_interrupted(RefereeStore(self.memory), self.memory)
                raise
        _report_verdict(result, via="referee")
        from . import slack_post

        slack_post.verdict(sid, self.referee_view(sid))
        return result

    def referee_promote(self, sid: str) -> dict:
        self._on_its_cluster(sid)
        self._may(self.referee_contract(sid), on_a_copy=False)

        async def go(r):
            done = await r.promote(sid, self.me.handle)
            self._record_change(r, sid, done)
            return done
        return self._referee(go)

    def referee_reject(self, sid: str, reason: str, *, by: str = "") -> dict:
        from . import slack_post

        result = self._referee(lambda r: r.reject(sid, reason, by or self.me.handle))
        slack_post.changed(sid)
        return result

    def referee_scorecard(self) -> dict:
        return self._referee_read(lambda r: r.scorecard())

    def gitops_sync(self) -> list[dict]:
        from backend.harness import gitops

        hooks = [hk for hk in self.harness().hooks if isinstance(hk, gitops.GitOpsHook)]
        try:
            over = gitops.tidy(next((hk.argo for hk in hooks if hk.argo), None) or gitops.argo_from_env())
        except Exception:  # noqa: BLE001 - no cluster, or its applications may not be read
            over = []
        if not hooks and not over:
            raise CLIError("GitOps is not configured (add .sniffdog/gitops.yaml or set SNIFFDOG_GITOPS_CONFIG)")

        async def go(h):
            out = list(over)
            for hook in hooks:
                out += await hook.sync()
            for done in out:
                if done["state"] == "merged":
                    self._record_merge(h, done["contract_id"])
            return out

        return self._run(go)

    def _run(self, fn, close: bool = True):
        h = self.harness()

        async def go():
            try:
                return await fn(h)
            finally:
                if close:
                    await h.aclose()

        try:
            with test_in_flight(self.memory_path):
                return _run_here(go())
        finally:
            if close:
                # the harness's checkpoint saver keeps asyncio locks bound to this call's event loop
                self._harness = None

    def recover_interrupted(self) -> list[dict]:
        """Clean up tests a previous process left unfinished (it crashed, was killed, or the machine went down).

        Test copies are removed and a change that was applied for a test is rolled back; the attempt is recorded
        as inconclusive. A test another process is still running is left alone. Each entry says whether the
        clean-up happened (``recovered``) and what was done.
        """
        ids = self.memory.running_attempts()
        watching = self.memory.watching_attempts()  # confirmed, then cut off before the verdict was reported
        held = self.memory.held_parts()  # on some of a workload's pods: they went back when their time was up, or should have
        copies = list(self.memory.copies_left())
        if not (ids or watching or held or copies) or someone_is_testing(self.memory_path):
            return []
        from backend.harness.referee import RefereeStore, settle_interrupted

        h = self.harness()
        if h.executor is None:  # no cluster here: nothing can be removed or rolled back from this machine
            self._harness = None
            return [{"contract_id": cid, "recovered": False, "detail": "no cluster is connected"} for cid in ids]
        late = self._run(lambda harness: harness.settle_held()) if held else []
        out = [{"contract_id": cid, "recovered": not words.startswith("NOT UNDONE"), "detail": words} for cid, words in late]
        if not (ids or watching or copies):
            return out
        # what ran on another cluster is not looked for on this one, and never called removed because it isn't here
        elsewhere = {cid for cid in {*ids, *watching, *copies} if self.wrong_cluster(cid)}
        self._run(lambda harness: harness.recover_inflight(leave=elsewhere))
        settle_interrupted(RefereeStore(self.memory), self.memory)  # or the workload stays locked for later fixes
        left = self.memory.copies_left()
        for cid in dict.fromkeys([*ids, *copies]):
            if cid in elsewhere:
                if words := self._elsewhere(cid):
                    out.append({"contract_id": cid, "recovered": False, "elsewhere": True, "detail": words})
                continue
            att = self.memory.get_attempt(cid)
            done = att is not None and att.status != "running" and cid not in left
            out.append({"contract_id": cid, "recovered": done, "detail": "test copies removed" if done and cid not in ids else
                        str(((att.detail or {}) if att else {}).get("detail") or "")})
        return out

    def _elsewhere(self, cid: str) -> str:
        """That a test on another cluster still has to be cleaned up, once a day; "" when that was said today."""
        att = self.memory.get_attempt(cid)
        detail = (att.detail if att is not None else None) or {}
        if time.time() - float(detail.get("said_elsewhere") or 0) < 86400:
            return ""
        self.memory.annotate(cid, "said_elsewhere", time.time())
        return f"it ran on the cluster {(detail.get('made_for') or {}).get('name') or detail.get('cluster') or 'you used before'}"

    def _need_cluster(self, consequence: str) -> None:
        """Stop with the real reason when a command needs the cluster and none is connected."""
        h = self.harness()
        if h.executor is not None:
            return
        status = getattr(h, "cluster", None)
        if status is not None and not status.ok:
            raise CLIError(f"{status.problem} {status.fix} ({consequence}; `sniffdog doctor` checks the connection)")
        raise CLIError(f"no executor: Sniffdog is plan-only here, so {consequence} (unset "
                       "SNIFFDOG_HARNESS_EXECUTOR to use the current kubeconfig, or set it to simulated for a demo)")

    # reviews run the canary right here, so the harness is only built when needed
    def harness(self):
        if self._harness is None:
            from backend.harness.local import build_local_harness

            self._harness = build_local_harness(self.memory, self.checkpoint_path)
            self._harness.subscribe(self.ws.on_harness_event)
        return self._harness

    @staticmethod
    async def _on_a_copy(h, contract) -> bool:
        """Whether this fix will be tested on a copy, and not made to the workload itself and undone if it does not help."""
        from backend.harness.causal import choose_design

        source = next(iter(contract.actions), None)
        if h.causal is None or choose_design(contract) is None or not hasattr(h.executor, "clone_blockers"):
            return False
        return not await h.executor.clone_blockers(source.namespace, source.target)

    def again(self, cid: str, copies: int) -> str:
        """A fix whose test could not tell, once more and on this many copies: a new one with the same change and the same claim,
        which waits for its approval. Returns its id."""
        import uuid

        from backend.harness import Outcome

        att = self._wrap(self.ws.attempt, self.me, cid)
        if att.outcome is not Outcome.INCONCLUSIVE:
            raise CLIError(f"{cid} is {att.outcome.value if att.outcome else att.status}. Only a fix whose test could not tell is tested again")
        contract = att.contract.model_copy(update={"id": "fc_" + uuid.uuid4().hex[:12]})
        self.memory.add_proposed(contract)
        self.memory.annotate(contract.id, "copies_wanted", copies)
        self.memory.annotate(contract.id, "again_after", cid)
        return contract.id

    def review(self, cid: str, *, approve: bool, reason: str = "",
               on_event: Callable[[dict], None] | None = None) -> dict:
        att = self._wrap(self.ws.attempt, self.me, cid)
        if approve:
            self._on_its_cluster(cid)
        h = self.harness()
        if on_event:
            h.subscribe(on_event)

        async def go():
            try:
                pending = await h.pending_decision(cid)
                if approve:
                    self._need_cluster("the canary can't run")
                    if pending:
                        return (await h.decide(cid, approved_by=self.me.handle)).to_dict()
                    if att.status != "proposed":
                        raise CLIError(f"{cid} is already {att.status}")
                    self._may(att.contract.model_dump(mode="json"), await self._on_a_copy(h, att.contract))
                    return (await h.execute(cid, approved_by=self.me.handle)).to_dict()
                if not reason.strip():
                    raise CLIError("a reason is required to reject")
                if pending:
                    return (await h.decide(cid, reject_reason=reason, decided_by=self.me.handle)).to_dict()
                if att.status != "proposed":
                    raise CLIError(f"{cid} is already {att.status}")
                from backend.harness import Evidence, Outcome

                self.memory.record_outcome(cid, Outcome.REJECTED, Evidence.HUMAN,
                                           {"detail": f"rejected by {self.me.handle}: {reason}"})
                self.ws.issue_receipt(cid)
                return {"contract_id": cid, "outcome": "rejected"}
            finally:
                await h.aclose()

        try:
            with test_in_flight(self.memory_path) if approve else contextlib.nullcontext():
                result = _run_here(go())
        finally:
            self._harness = None  # see _run: its saver's locks belong to this loop
        if approve:
            _report_verdict(result, via="canary")
        return result


def again_on(outcome: str | None, said: str | None) -> int:
    """The number of copies on which a test that could not tell would settle it, as its verdict says; 0 when it says none."""
    more = re.search(r"Test it again on (\d+) copies", said or "") if outcome == "inconclusive" else None
    return int(more[1]) if more else 0


def _validation_text(e) -> str:
    """A pydantic error as one line a person can act on."""
    parts = []
    for err in e.errors():
        where = ".".join(str(x) for x in err["loc"])
        msg = str(err["msg"]).removeprefix("Value error, ")
        parts.append(f"{where}: {msg}" if where else msg)
    return "; ".join(parts)

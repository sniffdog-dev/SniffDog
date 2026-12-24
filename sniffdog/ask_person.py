"""Putting a fix's test to the person, in a dialog their MCP client shows (MCP elicitation), and running it.

The agent can only ask. The question is written here from the recorded submission, not by the agent; the client shows
it to the person, and the answer comes back to this server without passing through the model. Only an explicit "Run
the test" starts anything: a closed dialog, a client without dialogs or a session with nobody in it all mean no.

What a person can decide here is the first gate only: testing on copies. Sending a proven fix to production stays at
their own terminal (`sniffdog referee promote`).

Dialogs are used with Claude Code. Some MCP clients answer dialogs by themselves, so with any other client they are
off until SNIFFDOG_CHAT_APPROVE=on says a person really sees them; SNIFFDOG_CHAT_APPROVE=off turns them off everywhere.

The test runs in a process of its own: closing the chat should not stop a test half-way and leave its copies on live
traffic. Claude Code leaves such a process alone (checked with 2.1.345). Some clients end everything they started, on
Windows with a job object, so ``start`` says when it is not certain, and the next Sniffdog server or command removes
what a stopped test left behind. The test's output is kept in
``~/.sniffdog/tests/<submission>.log``.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from backend.harness.wording import another_version, change_lines, copies_line

from .guard_context import _NOT_ON_A_COPY as NOT_ON_A_COPY

RUN, LATER, REJECT = "Run the test", "Not now", "Reject this fix"
SUBMISSION = re.compile(r"sub_[0-9a-f]{12}")
START_SECONDS = 25.0  # how long to wait for the test process to take the submission before answering
AGENT_IDENTITY = ("SNIFFDOG_SERVER_URL", "SNIFFDOG_TOKEN", "SNIFFDOG_AGENT_KEY")
TRUSTED_CLIENTS = ("claude-code", "claude code")


class Decision(BaseModel):
    decision: Literal["Run the test", "Not now", "Reject this fix"] = Field(
        title="Decision", description="The test runs on copies of the workload; the deployment itself is not changed")
    call: Literal["No guess", "It will work", "It won't"] = Field(
        default="No guess", title="Your call", description="Just for you: what do you think the test will say? You see how "
                                                           "good your instinct is over time")
    reason: str = Field(default="", title="Reason", max_length=300, description="Only needed to reject")


SEND, KEEP = "Send it as me", "Don't send it"
SIGN, REFUSE = "Sign it off", "Refuse"


class Send(BaseModel):
    """Saying something to the team in the person's name."""

    decision: Literal["Send it as me", "Don't send it"] = Field(title="Decision")


class SignOff(BaseModel):
    """The second pair of eyes on a teammate's fix."""

    decision: Literal["Sign it off", "Refuse", "Not now"] = Field(
        title="Decision", description="Your signature covers exactly this change: its test, and production if it is proven")
    comment: str = Field(default="", title="Comment", max_length=500, description="Shown to the teammate; needed to refuse")


class NoDialog(BaseModel):
    """The question could not (or need not) be put to the person here; ``why`` is said to the agent, and ``next`` when
    there is something better to do than give the person a command."""

    why: str
    next: str = ""


def dialog_problem(ctx, *, no_person: str = "") -> str:
    """Why the person cannot be asked in this client, or "" when they can. ``no_person``: why there is nobody to act
    as (this server runs with an agent's team key, which may never approve, and nobody is logged in here)."""
    setting = (os.getenv("SNIFFDOG_CHAT_APPROVE") or "").strip().lower()
    if setting in ("off", "0", "false", "no"):
        return "deciding in the chat is turned off here"
    if no_person:
        return no_person
    caps = ctx.client_capabilities
    form = caps.elicitation if caps is not None else None
    if form is None or (form.form is None and form.url is not None):
        return "this client cannot show the person a dialog"
    if setting not in ("on", "1", "true", "yes"):
        params = ctx.session.client_params
        name = (params.client_info.name if params is not None else "").strip().lower()
        if not name.startswith(TRUSTED_CLIENTS):
            return ("Sniffdog does not know that this client shows dialogs to a person (SNIFFDOG_CHAT_APPROVE=on says "
                    "it does)")
    return ""



def direct_only(view: dict) -> bool:
    """Approving this changes production itself, not a copy: that is decided at a terminal, never in a chat dialog."""
    return view.get("on_copy") is False


def _target(contract: dict) -> str:
    from . import names

    action = next((a for a in contract.get("actions") or [] if a.get("kind") != "notify"), {})
    return names.where(action.get("namespace"), action.get("target"))


def _prediction(contract: dict, read_from: str = "") -> str:
    expected = (contract.get("expectations") or [{}])[0]
    if expected.get("metric") == "health":
        return "It predicts: the workload becomes healthy in Kubernetes."
    falls = expected.get("comparator") in ("drop_pct", "lt", "le")
    named = f" (from {read_from})" if read_from else ""
    return (f"It predicts: {str(expected.get('metric') or '').replace('_', ' ')}{named} {'falls' if falls else 'rises'} by at "
            f"least {expected.get('value', 0):g}%.")


def signoff_question(opened: dict) -> str:
    """What a teammate reads before signing: the exact change with its values, opened on their own machine."""
    contract, ask = opened["contract"], (opened.get("requests") or [{}])[0]
    lines = [f"Sign off this fix to {_target(contract)}" + (f" (cluster {opened['cluster']})?" if opened.get("cluster")
                                                             else "?"), "",
             f"Proposed by {opened.get('author') or contract.get('source_ref')}"
             + (f", to be run by @{ask['runner']}" if ask.get("runner") else "") + ":"]
    lines += change_lines(contract)
    lines += ["", _prediction(contract)]
    if contract.get("hypothesis"):
        lines.append(f"Why, in the agent's words: {' '.join(str(contract['hypothesis']).split())[:400]}")
    if ask.get("note"):
        lines.append(f"Note from @{ask.get('requested_by')}: {' '.join(str(ask['note']).split())[:400]}")
    if any(a.get("kind") in NOT_ON_A_COPY for a in contract.get("actions") or []):
        how = ("It can't be tested on a copy: running it changes production itself, and it is undone if it does not "
               "help. Your signature covers exactly this change.")
    elif _target(contract).startswith(("StatefulSet ", "DaemonSet ")):
        how = ("No copy of it is safe, so some of its own pods get the change first. That changes production in part, and they are "
               "put back if it does not help. Your signature covers exactly this change: the test and, if it helps, all of its pods.")
    else:
        how = ("It is tested on copies first, which serve real requests; where a copy would do harm, on some of the workload's own "
               "pods. Your signature covers exactly this change: the test and, if it is proven, production.")
    lines += ["", f"{how} If anything in it is changed afterwards, it no longer counts."]
    return "\n".join(lines)


def question(view: dict, contract: dict, context: str = "", signed_by: str = "", notice: str = "") -> str:
    rails = view.get("guardrails") or {}
    lines = [f"Test this fix on a copy of {_target(contract)}"
             + (f" (cluster {context})?" if context else "?"), "", f"Proposed by {view['agent']}:"]
    lines += change_lines(contract)
    if signed_by:
        lines.append(f"Signed off by @{signed_by}.")
    lines += [f"Known already: {' '.join(str(said).split())}" for said in view.get("objections") or []]
    lines += ["", _prediction(contract, view.get("read_from") or ""), "",
              f"It is {copies_line(view.get('copies'))}. The copies serve real requests until the test ends, then they are removed. "
              "The deployment itself is not changed."]
    if other := another_version(contract):
        lines.append(other)
    if rails.get("checked"):
        lines.append(f"The test stops early if the fix makes these worse: {', '.join(rails['checked'])}.".replace("_", " "))
    if rails.get("unchecked"):
        lines.append(f"Not watched, no data: {', '.join(rails['unchecked'])}.".replace("_", " "))
    if notice:  # said once, see telemetry.unsaid
        lines += ["", notice]
    return "\n".join(lines)


# ── running the test ─────────────────────────────────────────────────────────

def _log_path(sid: str) -> Path:
    from . import backends

    return Path(backends.HOME) / "tests" / f"{sid}.log"


def _free_of_the_client(handle: int) -> bool:
    """Windows: is this child certainly not ended together with the client? Clients can put a server in a job object
    that ends every member when it closes. Asking to leave the job can succeed without leaving it, and Windows does not
    show every job a process is in, so only a child in no job at all is certain."""
    import ctypes

    member = ctypes.c_int(1)
    ok = ctypes.windll.kernel32.IsProcessInJob(ctypes.c_void_p(handle), None, ctypes.byref(member))
    return bool(ok) and not member.value


def spawn(sid: str, by: str = "") -> tuple[subprocess.Popen, bool]:
    """Start the approved test in a process of its own. Returns it, and whether it is sure to outlive the client. ``by``: who
    said yes, when that is not the person whose machine this is."""
    if not SUBMISSION.fullmatch(sid or ""):
        raise ValueError(f"'{sid}' is not a submission id")
    path = _log_path(sid)
    path.parent.mkdir(parents=True, exist_ok=True)
    # by function, not `-m sniffdog`: in the release build the package is one compiled module. -P: this starts in the person's
    # project, and a package called `backend` there must not be taken for ours
    cmd = [sys.executable, "-P", "-c", "import sys; from sniffdog.ask_person import run_approved; "
                                       "sys.exit(run_approved(*sys.argv[1:]))", sid, *([by] if by else [])]
    # the person approved it, so it runs as them: not with the agent's team key this server may be using
    from . import connect

    connect.stay_on_this_cluster()  # the cluster this server works with and the person was shown, not one chosen elsewhere since
    env = {k: v for k, v in connect.for_a_child().items() if k not in AGENT_IDENTITY}
    with open(path, "w", encoding="utf-8") as log:
        kw: dict = {"stdout": log, "stderr": log, "stdin": subprocess.DEVNULL, "env": {**env, "PYTHONIOENCODING": "utf-8"}}
        if sys.platform != "win32":
            return subprocess.Popen(cmd, start_new_session=True, **kw), True
        flags = 0x08000000 | 0x00000200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        try:
            proc = subprocess.Popen(cmd, creationflags=flags | 0x01000000, **kw)  # out of the client's job, if allowed
        except OSError:
            proc = subprocess.Popen(cmd, creationflags=flags, **kw)
        return proc, _free_of_the_client(int(proc._handle))  # type: ignore[attr-defined]


def run_approved(sid: str, by: str = "") -> int:
    """The test process: the person has said yes; run the test and write down how it ended."""
    import inspect

    from . import connect
    from .backends import CLIError, get_backend

    connect.apply_saved()  # the cluster and metrics `sniffdog connect` chose, as every command does
    try:
        approve = get_backend().referee_approve
        # a team's service knows its people by their logins: there the yes counts as the one of whoever is logged in here
        named = {"by": by} if by and "by" in inspect.signature(approve).parameters else {}
        result = approve(sid, **named)
    except CLIError as e:
        print(f"error: {e}", flush=True)
        return 1
    print((result.get("verdict") or {}).get("sentence") or result.get("detail") or "done", flush=True)
    return 0


def last_words(sid: str) -> str:
    """The last line the test process wrote, for when it stopped without a verdict."""
    try:
        lines = [ln.strip() for ln in _log_path(sid).read_text(encoding="utf-8", errors="replace").splitlines()]
    except OSError:
        return ""
    return next((ln.removeprefix("error: ") for ln in reversed(lines) if ln), "")[:400]


SPAWN = spawn  # tests replace it


def start(backend, sid: str, client: str = "", by: str = "") -> dict:
    """Run the test the person just approved. Returns {"started": bool, "detail": str, "outlives": bool} once the
    test process has taken the submission, has failed, or is taking longer than START_SECONDS to connect."""
    from backend.harness import journal

    view = backend.referee_view(sid)
    if view["outcome"] != "awaiting_approval":
        return {"started": False, "detail": f"it is already {view['words']}", "outlives": False}
    proc, outlives = SPAWN(sid, by) if by else SPAWN(sid)
    try:
        item = backend.fix(view["contract_id"])
        ns, _, dep = (item.get("workload") or "/").partition("/")
        journal.write("referee.approved", f"the test of {sid} was approved " + (f"by {by}" if by else "in a dialog" + (
            f" ({client})" if client else "")),
                      ref=sid, namespace=ns, workload=dep)
    except Exception:  # noqa: BLE001 - the record of it never stops the test
        pass
    until = time.monotonic() + START_SECONDS
    while time.monotonic() < until:
        if backend.referee_view(sid)["outcome"] != "awaiting_approval":
            return {"started": True, "detail": "", "outlives": outlives}
        if proc.poll() not in (None, 0):
            return {"started": False, "detail": last_words(sid) or "the test process stopped at once",
                    "outlives": False}
        time.sleep(0.25)
    return {"started": True, "detail": "it is still connecting to the cluster", "outlives": outlives}

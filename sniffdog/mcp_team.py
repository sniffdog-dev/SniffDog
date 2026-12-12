"""The team tools that act in a person's name: sharing a fact, answering a question, handing work over, and the second
pair of eyes on a fix.

An agent prepares each of them; none is sent by the agent. The person sees the exact text or change in a dialog of their
client and only their yes sends it, as them, with their own team login (never the agent's key). Where no dialog can be
shown, the agent gets the command for the person's terminal instead. The backend methods called here are Sniffdog
Team's; without it every tool says how to get it.
"""

# no `from __future__ import annotations` here either: see sniffdog/mcp.py
import asyncio
import time
from typing import Annotated

from .ask_person import KEEP, LATER, REFUSE, SEND, SIGN, NoDialog, Send, SignOff

MAX_WAIT_SECONDS, SIGNOFF_POLL_SECONDS = 1800, 10.0  # request_signoff's longest wait, and how often it asks the service


def offer(mcp, backend, *, agent, agent_key: bool, here, cannot_ask, call, write) -> None:
    """Register the tools. ``here()``: the backend of the person at this machine (None: nobody logged in);
    ``cannot_ask(ctx)``: why they can't be asked in this client, or ""; ``call``: run a backend method in a thread."""
    from mcp.server.mcpserver import Context
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.server.mcpserver.resolve import AcceptedElicitation, Elicit, ElicitationResult, Resolve

    def need(name: str) -> None:
        if not hasattr(here() or backend, name):
            from . import addons

            raise ToolError("this needs the Team plan, with Sniffdog Team installed: " + addons.NO_TEAM)

    def ask(ctx, text: str):
        why = cannot_ask(ctx)
        return NoDialog(why=why) if why else Elicit(text, Send)

    def unsent(answer, command: str) -> dict | None:
        """What to tell the agent when the person did not say yes; None when they did."""
        chosen = answer.data if isinstance(answer, AcceptedElicitation) else None
        if isinstance(chosen, NoDialog):
            return {"decision": "not asked", "why": chosen.why,
                    "next": f"The person can do it at their own terminal: `{command}`"}
        if chosen is None or chosen.decision != SEND:
            return {"decision": KEEP, "next": "Nothing was sent. Don't ask again unless they bring it up."}
        return None

    # ── one teammate learns it, every teammate's agent knows it ──

    async def note_dialog(note: str, ctx: Context, namespace: str = "", deployment: str = "") -> Elicit[Send] | NoDialog:
        need("team_note_add")
        about = f" about {namespace}/{deployment}" if deployment else f" about namespace {namespace}" if namespace else ""
        return ask(ctx, f"Share this with your whole team{about}?\n\n  {' '.join(note.split())}\n\nEvery teammate's agent will "
                        "read it from now on, with your name on it. `sniffdog team notes forget` takes it back.")

    @mcp.tool(annotations=write)
    async def share_with_team(note: str, ctx: Context, answer: Annotated[ElicitationResult[Send], Resolve(note_dialog)],
                              namespace: str = "", deployment: str = "") -> dict:
        """Share one lasting fact with the whole team, so every teammate's agent knows it when it reads that workload:
        "checkout must not restart before 18:00", "POOL_SIZE is capped by the database's 100 connections". Offer it when
        the person states such a fact, or a verdict taught one. One sentence under 300 characters; no secrets, nothing
        that will be untrue next week. The person sees it and decides."""
        stop = unsent(answer, f"sniffdog team notes add \"{' '.join(note.split())}\"" + (f" -n {namespace}" if namespace else "")
                      + (f" -w {deployment}" if deployment else ""))
        return stop or {"shared": await call(here().team_note_add, note, namespace, deployment)}

    async def answer_dialog(question_id: str, text: str, ctx: Context) -> Elicit[Send] | NoDialog:
        need("answer")
        why = cannot_ask(ctx)
        if why:
            return NoDialog(why=why)
        work = await call(here().my_work)
        asked = next((q for q in work.get("questions_to_answer") or [] if q["id"] == question_id), None)
        if asked is None:
            return NoDialog(why=f"there is no open question {question_id} for the person here")
        return ask(ctx, f"@{asked['asked_by']} asked:\n  {asked['text']}\n\nYour answer:\n  {text.strip()}")

    @mcp.tool(annotations=write)
    async def answer_team(question_id: str, text: str, ctx: Context,
                          answer: Annotated[ElicitationResult[Send], Resolve(answer_dialog)]) -> dict:
        """Send the person's answer to a question a teammate or their agent asked (q_...). Only what the person told you, in
        their words: never answer for them. They see it before it goes."""
        stop = unsent(answer, f"sniffdog room answer {question_id} \"...\"")
        return stop or {"answered": await call(here().answer, question_id, text.strip())}

    async def handover_dialog(to: str, title: str, namespace: str, summary: str, ctx: Context,
                              deployment: str = "") -> Elicit[Send] | NoDialog:
        need("room_handoff")
        where = f"{namespace}/{deployment}" if deployment else namespace
        return ask(ctx, f"Hand this over to @{to.lstrip('@')}?\n\n{title} ({where})\n\n{summary.strip()}\n\nThey get it in their "
                        "Claude Code session, with the room's whole story.")

    @mcp.tool(annotations=write)
    async def hand_over(to: str, title: str, namespace: str, summary: str, ctx: Context,
                        answer: Annotated[ElicitationResult[Send], Resolve(handover_dialog)], deployment: str = "") -> dict:
        """Hand work on an incident to a teammate with what this session learned, so they and their agent go on from here
        instead of starting over. summary, in Markdown: what is wrong, the evidence, what was ruled out and why, what was
        tried (fix ids), and the one next step. It goes into the workload's open room, or a new one. The person sees it
        and decides."""
        stop = unsent(answer, f"sniffdog room handoff <room> @{to.lstrip('@')} --note \"...\"")
        if stop:
            return stop
        who = here()

        def go() -> dict:
            rooms = [r for r in who.rooms("open") if r["namespace"] == namespace and (r.get("workload") or "") == deployment]
            room = rooms[0] if rooms else who.room_open(title, namespace, deployment)
            written = f"\n\n(written by {agent} in a session, sent by its person)" if agent else ""
            who.room_post(room["id"], "finding", summary.strip() + written)
            who.room_handoff(room["id"], to, title)
            return {"room": room["id"], "handed_to": to.lstrip("@"), "new_room": not rooms}
        return await call(go)

    # ── a second pair of eyes ──

    @mcp.tool(annotations=write)
    async def request_signoff(submission_id: str, ctx: Context, to: str = "", note: str = "", wait_seconds: int = 0) -> dict:
        """Ask a teammate to sign off a submitted fix (sub_...): needed where the team's rules ask for a second person,
        useful anywhere. to: "@sam", or left out for anyone who can. note: one sentence on why this fix. They are told in
        their own Claude Code and sign in a dialog there. wait_seconds (up to 1800) waits for their decision; calling
        again to wait does not ask them twice."""
        need("signoff_request")
        cid = (await call(backend.referee_view, submission_id))["contract_id"]
        runner = (getattr(here(), "handle", "") or "") if agent_key else ""
        state, asked = await call(backend.signoff_state, cid, runner), None
        if not state.get("decision") and (to or not state.get("requests")):
            asked = (await call(backend.signoff_request, cid, to, note, runner))["asked"]
        started = time.monotonic()
        until = started + max(0, min(wait_seconds, MAX_WAIT_SECONDS))
        while not state.get("decision") and time.monotonic() < until:
            await ctx.report_progress(round(time.monotonic() - started), round(until - started), "waiting for a teammate")
            await asyncio.sleep(min(SIGNOFF_POLL_SECONDS, max(0.05, until - time.monotonic())))
            state = await call(backend.signoff_state, cid, runner)
        last = state.get("decision")
        if not last:
            return {"state": "waiting", **({"asked": asked} if asked else {}),
                    "next": "Tell the person who was asked. Call this again with wait_seconds to wait, or go on with other "
                            "work: the decision arrives with a later prompt."}
        said = {"by": last["by"], "comment": last.get("comment") or ""}
        if last["decision"] == "signed":
            return {"state": "signed", **said, "next": f"Call ask_person with {submission_id}."}
        return {"state": "refused", **said, "next": "Tell the person why. Change the fix or drop it; don't ask someone else "
                                                     "to sign the same change."}

    opened_fixes: dict[str, dict] = {}  # what the dialog showed is what gets signed, not what the service has by then

    async def signoff_dialog(fix_id: str, ctx: Context) -> Elicit[SignOff] | NoDialog:
        from . import ask_person as A

        need("signoff_open")
        why = cannot_ask(ctx)
        if why:
            return NoDialog(why=why)
        opened = await call(here().signoff_open, fix_id)
        if opened.get("status") != "proposed":
            return NoDialog(why=f"{fix_id} is already {opened.get('status')}: there is nothing left to sign off")
        opened_fixes[fix_id] = opened
        return Elicit(A.signoff_question(opened), SignOff)

    @mcp.tool(annotations=write)
    async def sign_off(fix_id: str, ctx: Context,
                       answer: Annotated[ElicitationResult[SignOff], Resolve(signoff_dialog)]) -> dict:
        """Show the person a teammate's fix that waits for their sign-off (fc_...): the exact change with its values, what it
        predicts and who asks. They sign or refuse in the dialog. Before calling it you may look into the workload
        (check_workload, history) and tell them what you found; the judgement is theirs."""
        chosen = answer.data if isinstance(answer, AcceptedElicitation) else None
        if isinstance(chosen, NoDialog):
            return {"decision": "not asked", "why": chosen.why,
                    "next": f"The person can decide at their own terminal: `sniffdog team signoff sign {fix_id}`"}
        if chosen is None or chosen.decision not in (SIGN, REFUSE):
            return {"decision": LATER, "next": "Nothing was decided; it still waits. Don't ask again unless they do."}
        if chosen.decision == REFUSE and not chosen.comment.strip():
            return {"decision": "not recorded", "next": "Ask the person why they refuse: the teammate needs the reason. Then "
                                                        "call sign_off again."}
        done = await call(here().signoff_decide, opened_fixes[fix_id], chosen.decision == SIGN, chosen.comment.strip())
        return {**done, "next": "The teammate is told. Nothing runs on this machine."}

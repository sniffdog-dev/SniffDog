"""A receipt convinces somebody who trusts neither its sender nor us: who issued it, that nobody edited it, and that its
verdict follows from its own measurements."""

from __future__ import annotations

import copy
import json
import os
import random
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from backend.harness import FixHarness, FixMemory, proof
from backend.harness import receipts as rc
from backend.harness.causal import CausalConfig, add_pods, new_pods
from backend.harness.collab import Workspace
from backend.harness.contract import Comparator, Expectation
from backend.harness.referee import Claim, Referee

from .harness_helpers import FakeClock, RealishExecutor
from .test_causal_canary import ArmWorld
from .test_referee import run, sub

PAGE = Path(__file__).resolve().parent.parent / "sniffdog-landing" / "public" / "check.html"


@pytest.fixture
def issued(tmp_path, monkeypatch):
    monkeypatch.setenv("SNIFFDOG_HOME", str(tmp_path))
    monkeypatch.delenv("SNIFFDOG_RECEIPT_KEY", raising=False)
    clock, mem, ex = FakeClock(), FixMemory(), RealishExecutor()
    ex.seed("shop", "checkout", replicas=5, containers=("app",))
    h = FixHarness(mem, [], ArmWorld(clock, "real_fix"), ex, poll_interval=5.0, clock=clock.now, sleep=clock.sleep, causal=CausalConfig())
    ws = Workspace(mem)
    agent, _ = ws.create_agent("bits")
    ref = Referee(h, workspace=ws)
    s = run(ref.submit(sub(claim=Claim(metric="memory_usage", direction="down", min_effect_pct=15)), agent))
    run(ref.approve(s["submission_id"], by="alice"))
    return ws, ws.issue_receipt(s["contract_id"])


def resealed(receipt, key=None):
    """What a forger can do: change the contents, compute every hash again and sign with a key of their own."""
    body = {k: v for k, v in receipt.items() if k != "integrity"}
    out = rc.seal(body, seq=receipt["integrity"]["seq"], prev_chain=receipt["integrity"]["prev_chain_sha256"], sign=False)
    out["integrity"]["signature"] = proof.sign(out["integrity"]["chain_sha256"], key) if key else receipt["integrity"]["signature"]
    return out


def someone_else():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    return Ed25519PrivateKey.generate()


def test_an_honest_receipt_checks_out_from_the_file_alone(issued):
    ws, receipt = issued
    for text in (rc.render_html(receipt), json.dumps(receipt)):
        back = rc.extract(text)
        assert rc.verify(back) == []
        said = " | ".join(rc.facts(back))
        assert "not edited" in said and receipt["integrity"]["signature"]["key"] in said and "computed again" in said
    assert ws.verify_ledger()["ok"]


def test_no_pod_names_leave_with_a_receipt(issued):
    _, receipt = issued
    assert "checkout-sdt" not in json.dumps(receipt["proof"]["measured"])


@pytest.mark.parametrize("change,caught", [
    (lambda p: p["causal"]["memory_usage"].update(effect=0.91), "its measurements give"),
    (lambda p: p["causal"]["memory_usage"].update(lower=0.35), "its measurements give"),
    (lambda p: p["measured"]["metrics"][0].update(value=60), "do not prove it"),
    (lambda p: [row.__setitem__(1, 80.0) for row in p["measured"]["metrics"][0]["changed"]], "its measurements give"),
    (lambda p: p["measured"].pop("settings"), "could not be recomputed"),
])
def test_a_better_story_with_fresh_hashes_and_a_fresh_signature_is_caught(issued, change, caught):
    _, receipt = issued
    forged = copy.deepcopy(receipt)
    change(forged["proof"])
    assert any(caught in p for p in rc.verify(resealed(forged, someone_else())))


def test_an_edit_and_a_borrowed_signature_are_caught(issued):
    _, receipt = issued
    edited = copy.deepcopy(receipt)
    edited["decision"]["approved_by"] = "bob"
    assert "edited after it was issued" in rc.verify(edited)[0]
    assert any("not issued with that key" in p for p in rc.verify(resealed(edited)))
    renamed = copy.deepcopy(receipt)
    renamed["integrity"]["signature"]["key"] = "0000-0000-0000-0000"
    assert rc.verify(renamed) == ["the key's name does not belong to the key"]


def test_a_refuted_test_cannot_be_sold_as_proven(issued):
    _, receipt = issued
    forged = copy.deepcopy(receipt)
    m = forged["proof"]["measured"]["metrics"][0]
    m["changed"] = copy.deepcopy(m["unchanged"])
    forged["proof"]["causal"] = proof.recompute(forged["proof"]["measured"])  # the numbers are honest, the word is not
    assert rc.verify(resealed(forged, someone_else())) == ["the receipt says proven, and its measurements do not prove it"]


def test_the_key_is_made_once_and_kept(issued, tmp_path):
    first = proof.sign("ab")
    assert proof.sign("ab")["key"] == first["key"] and first["key"] == proof.key_name(first["public_key"])
    path = proof.key_path()
    assert path.parent == tmp_path and b"PRIVATE KEY" in path.read_bytes()
    if os.name == "posix":
        assert path.stat().st_mode & 0o077 == 0


def test_a_damaged_key_leaves_the_receipt_unsigned_and_says_so(issued):
    _, receipt = issued
    proof.key_path().write_text("not a key")
    body = {k: v for k, v in receipt.items() if k != "integrity"}
    unsigned = rc.seal(body, seq=1, prev_chain=rc.GENESIS)
    assert unsigned["integrity"]["signature"] is None and rc.verify(unsigned) == []
    assert rc.not_shown(unsigned) == ["not signed: anyone could have written it"] and rc.not_shown(receipt) == []


def test_receipts_from_before_signatures_still_check_out(issued):
    _, receipt = issued
    old = copy.deepcopy(receipt)
    del old["integrity"], old["proof"]["measured"], old["proof"]["causal"]["memory_usage"]["pods"]
    old = rc.seal(old, seq=1, prev_chain=rc.GENESIS, key="shared", sign=False)
    del old["integrity"]["signature"]
    assert rc.verify(old, key="shared") == [] and rc.verify(old, key="other") == ["signature mismatch: not issued with this key"]
    assert len(rc.not_shown(old)) == 2 and "can't be computed again" in rc.not_shown(old)[1]


def test_a_receipt_knows_the_pods_it_was_earned_with():
    """The copy's own marks and placement don't count; anything that changes what runs does."""
    from backend.harness.contract import Action, ActionKind
    from backend.harness.executors import K8sDeploymentExecutor

    from .harness_helpers import contract
    from .test_causal_canary import FakeApps

    class Stores(FakeApps):
        def create_namespaced_deployment(self, ns, body, dry_run=None):
            super().create_namespaced_deployment(ns, body, dry_run)
            return copy.deepcopy(body)

    apps = Stores()
    c = contract(cid="fc_pods0001", within=300)
    c.actions = [Action(kind=ActionKind.PATCH_MEMORY_LIMIT, target="checkout-api", namespace="shop", params={"increase_pct": 50})]
    snap = {"0": {"replicas": 4, "memory_limits": {"app": "512Mi"}}}
    arms = run(K8sDeploymentExecutor(apps).create_arms(c, snap, "two_arm", replicas=3))
    receipt = {"proof": {"pods": arms["tested"]}}
    live = copy.deepcopy(apps.original["spec"]["template"])
    assert rc.runs_what_was_tested(receipt, live) is False  # not shipped yet
    live["spec"]["containers"][0]["resources"]["limits"]["memory"] = "768Mi"
    live["metadata"]["annotations"] = {"kubectl.kubernetes.io/restartedAt": "2026-12-23T10:00:00Z"}
    assert rc.runs_what_was_tested(receipt, live) is True
    live["spec"]["containers"][0]["env"] = [{"name": "DEBUG", "value": "1"}]
    assert rc.runs_what_was_tested(receipt, live) is False
    assert rc.runs_what_was_tested({"proof": {}}, live) is None


# ── the page that checks a receipt has its own copy of the rule ──────────────

def random_measurements(r):
    acc, copies = new_pods(), (r.randint(1, 5), r.randint(1, 5))
    kept = r.random() < .5  # pods that keep who they are: each has a past, and some did most of the work all along
    share = [[r.choice([1, 1, 1.3, 2.5]) if kept else 1 for _ in range(k)] for k in copies]
    acc["older"] = r.choice([0.0, 0.0, -4.0, 6.5])
    level, spread, effect, grow = 10 ** r.uniform(-2, 4), r.choice([0, .03, .1, .3]), r.choice([0, .2, .5, 1, -.4]), r.choice([0, .5])
    sides = [[level * (1 - e) * max(0.0, 1 + r.gauss(0, spread)) * share[side][p] for p in range(k)]
             for side, (k, e) in enumerate(zip(copies, (effect, 0)))]
    if kept:
        gone, busy = r.random() < .15, level * r.choice([0, 1])
        acc["before"] = {**{name: {str(p): level * s * r.choice([1, 1, 1, 2.5]) for p, s in enumerate(share[side]) if not gone}
                            for side, name in enumerate(("changed", "unchanged"))},
                         "traffic": {name: {str(p): busy for p in range(k)} for name, k in zip(("changed", "unchanged"), copies)}}
    uneven, polls = r.choice([1, 1, 1.5]), r.choice([4, 6, 12, 20, 36])
    for i in range(polls):
        now = [{str(p): v * (1 + g * i / polls + r.gauss(0, .02)) for p, v in enumerate(side)} for side, g in zip(sides, (0, grow))]
        sent = tuple({str(p): r.uniform(.8, 1.2) * u for p in range(k)} for k, u in zip(copies, (1, uneven)))
        add_pods(acc, *now, sent)
    metric, (rule, value) = r.choice(["memory_usage", "cpu_usage", "error_rate"]), r.choice(
        [("drop_pct", 15), ("rise_pct", 10), ("le", level * .8), ("ge", level * 1.1)])
    e = Expectation(metric=metric, comparator=Comparator(rule), value=value, within_seconds=300)
    known = r.choice([None, {"cv": .08, "df": 6.0, "pods": 9, "known": True}])
    return json.loads(json.dumps(proof.pack([e], {"0": acc}, {metric: known}, CausalConfig(), batch_size=r.choice([1, 4, 12]), looks=5,
                                            final=r.random() < .5, every=5.0, lasted=300.0)))


@pytest.mark.skipif(shutil.which("node") is None or not PAGE.exists(), reason="needs node and the site's source")
def test_the_checking_page_reaches_the_same_verdicts(tmp_path):
    r = random.Random(11)
    cases = [(m, next(iter(proof.recompute(m).values()))) for m in (random_measurements(r) for _ in range(400))]
    (tmp_path / "cases.json").write_text(json.dumps(cases))
    (tmp_path / "rules.js").write_text(re.search(r'<script id="rules">(.*?)</script>', PAGE.read_text(encoding="utf-8"), re.S).group(1),
                                       encoding="utf-8")
    (tmp_path / "run.js").write_text(
        "const R=require('./rules.js');console.log(JSON.stringify(require('./cases.json').map(([m])=>R.judge(m.metrics[0],m))))")
    out = subprocess.run(["node", "run.js"], cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    seen = set()
    for (_, ours), theirs in zip(cases, json.loads(out.stdout)):
        seen.add(ours["decision"])
        assert ours["decision"] == theirs["decision"]
        for k in ("effect", "lower", "upper"):
            assert (ours[k] is None) == (theirs.get(k) is None) and abs((ours[k] or 0) - (theirs.get(k) or 0)) <= 2e-4
    assert seen == {"confirmed", "refuted", "harm", "continue"}


def with_a_second_claim(receipt):
    """An honest receipt of a test with two claims, the second of which failed."""
    two = copy.deepcopy(receipt)
    bad = copy.deepcopy(two["proof"]["measured"]["metrics"][0])
    bad["metric"], bad["changed"] = "error_rate", copy.deepcopy(bad["unchanged"])
    two["proof"]["measured"]["metrics"].append(bad)
    two["fix"]["expectations"].append({**two["fix"]["expectations"][0], "metric": "error_rate"})
    two["proof"]["causal"] = proof.recompute(two["proof"]["measured"])
    two["proof"]["outcome"] = "refuted"
    return two


def test_a_failed_claim_cannot_be_left_out_of_a_proven_receipt(issued):
    _, receipt = issued
    two = with_a_second_claim(receipt)
    assert rc.verify(resealed(two, someone_else())) == []
    for leave_out in (lambda p: p["measured"]["metrics"].pop(),
                      lambda p: (p["measured"]["metrics"].pop(), p["causal"].pop("error_rate"))):
        forged = copy.deepcopy(two)
        leave_out(forged["proof"])
        forged["proof"]["outcome"] = "confirmed"
        assert rc.verify(resealed(forged, someone_else())), "a proven receipt that hides the claim that failed"


@pytest.mark.parametrize("change", [
    lambda f: f["fix"]["expectations"][0].update(value=90),  # the words claim more than the numbers were judged against
    lambda f: f["fix"]["expectations"][0].update(comparator="rise_pct"),
    lambda f: f["proof"]["measured"]["settings"].update(alpha=0.9),  # a looser rule than Sniffdog's, recomputed honestly
    lambda f: f["proof"]["measured"]["settings"].update(min_batches=1),
    lambda f: f["proof"]["measured"].update(looks=1),  # fewer looks: a lower bar for each of them
    lambda f: f["proof"]["measured"].update(batch_size=1),
    lambda f: f["proof"]["measured"].update(final=True, lasted=90.0),  # called over before its time was up
    lambda f: f["proof"]["measured"]["metrics"][0].update(polls=4000),
    lambda f: f["proof"].pop("measured"),  # the readings taken out, the verdict left in
])
def test_numbers_that_answer_another_question_or_use_a_looser_rule_are_caught(issued, change):
    _, receipt = issued
    forged = copy.deepcopy(receipt)
    change(forged)
    if forged["proof"].get("measured") not in (None, receipt["proof"]["measured"]):
        forged["proof"]["causal"] = proof.recompute(forged["proof"]["measured"])  # the rest of the story is made to fit
    assert rc.verify(resealed(forged, someone_else()))


def test_a_reading_too_large_to_compute_is_a_problem_not_a_crash(issued):
    _, receipt = issued
    forged = copy.deepcopy(receipt)
    forged["proof"]["measured"]["metrics"][0]["unchanged"][0][1] = 1e308
    problems = rc.verify(resealed(forged, someone_else()))
    assert problems and "could not be recomputed" in " ".join(problems)


@pytest.mark.parametrize("damage", [
    lambda r: r.update(integrity="x"),
    lambda r: r["integrity"].pop("prev_chain_sha256"),
    lambda r: r["proof"].update(causal=3),
    lambda r: r["fix"].update(expectations=True),
    lambda r: r["fix"]["expectations"][0].update(metric=None),
    lambda r: r["proof"]["measured"].update(metrics=[None]),
])
def test_a_file_that_is_not_shaped_like_a_receipt_is_a_problem_not_a_crash(issued, damage):
    _, receipt = issued
    broken = copy.deepcopy(receipt)
    damage(broken)
    assert rc.verify(broken)


@pytest.mark.skipif(shutil.which("node") is None or not PAGE.exists(), reason="needs node and the site's source")
def test_the_checking_page_catches_what_verify_catches(issued, tmp_path):
    """The page and `sniffdog verify` are two checkers of one rule: neither may accept what the other refuses."""
    _, receipt = issued
    forged = copy.deepcopy(receipt)
    forged["fix"]["expectations"][0]["value"] = 90
    forged["proof"]["measured"]["settings"]["alpha"] = 0.9
    src = re.search(r'<script id="rules">(.*?)</script>', PAGE.read_text(encoding="utf-8"), re.S).group(1)
    page = re.search(r'<script id="page">(.*?)</script>', PAGE.read_text(encoding="utf-8"), re.S).group(1)
    page = page.split("async function check")[1].split("function sentence")[0]
    (tmp_path / "run.js").write_text(
        "const document={getElementById:()=>({addEventListener(){}})};\n" + src.replace("const Rules", "var Rules")
        + "\nconst hex=(b)=>[...new Uint8Array(b)].map((x)=>x.toString(16).padStart(2,'0')).join('');"
        "const bytes=(b)=>Uint8Array.from(atob(b),(c)=>c.charCodeAt(0)),text=(s)=>new TextEncoder().encode(s);"
        "const sha=async(d)=>hex(await crypto.subtle.digest('SHA-256',d));"
        "function open(doc){const r=JSON.parse(doc);return {receipt:r,exact:null};}\nasync function check" + page
        + "\ncheck(require('fs').readFileSync('f.json','utf8')).then((r)=>console.log(JSON.stringify(r.rows)));")
    early, gone = copy.deepcopy(receipt), copy.deepcopy(receipt)
    early["proof"]["measured"].update(final=True, lasted=90.0)
    del gone["proof"]["measured"]
    for name, doc, expect_bad in (("honest", receipt, False), ("forged", forged, True), ("early", early, True), ("gone", gone, True)):
        (tmp_path / "f.json").write_text(json.dumps(doc), encoding="utf-8")
        out = subprocess.run(["node", "run.js"], cwd=tmp_path, capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr
        row = next(r for r in json.loads(out.stdout) if r["title"].startswith(("The verdict", "Its readings")))
        assert (row["ok"] is False) == expect_bad, (name, row)
        assert bool(rc.verify(resealed(doc, someone_else()))) == expect_bad, name


def test_verify_says_what_a_receipt_leaves_open_and_whose_key_it_has(issued, tmp_path):
    from typer.testing import CliRunner

    from sniffdog.cli import app

    _, receipt = issued
    mine, path = receipt["integrity"]["signature"]["key"], tmp_path / "r.html"
    path.write_text(rc.render_html(receipt), encoding="utf-8")

    def verify(*more):
        out = CliRunner().invoke(app, ["verify", str(path), *more])
        return out.exit_code, " ".join(out.output.split())

    assert verify()[0] == 0 and verify("--key", mine.upper())[0] == 0
    code, said = verify("--key", "0000-0000-0000-0000")
    assert code == 1 and f"signed with key {mine}, not with 0000" in said
    unsigned = copy.deepcopy(receipt)
    unsigned["integrity"]["signature"] = None
    path.write_text(rc.render_html(unsigned), encoding="utf-8")
    code, said = verify()
    assert code == 2 and "not signed: anyone could have written it" in said  # not false, and not proof either
    assert verify("--key", mine)[0] == 1

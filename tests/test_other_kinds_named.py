"""StatefulSets, DaemonSets and workers wherever a person or an agent reads about them: names, cards, questions, records."""

import copy
import json
from types import SimpleNamespace

import pytest

from backend.harness import kinds
from backend.harness.wording import part_lines, ship_lines
from sniffdog import lessons, look, names, scars
from sniffdog.cluster import ClusterReader
from sniffdog.ui import make_console, verdict_card

from .kube_controllers import daemon_set, stateful_set, worker
from .test_kinds import env_level, rig, run, small_cache
from .test_parts import KINDS, approve, start


def printed(thing, width=140) -> str:
    import io

    out = io.StringIO()
    make_console(file=out, width=width).print(thing)
    return " ".join(out.getvalue().replace("│", " ").split())


def test_a_teammate_who_signs_reads_which_workload_and_that_production_changes_in_part():
    from sniffdog import ask_person

    contract = {"actions": [{"kind": "patch_container", "namespace": "shop", "target": "statefulset/db", "params": {}}],
                "expectations": [{"metric": "error_rate", "comparator": "drop_pct", "value": 15}]}
    said = ask_person.signoff_question({"contract": contract, "author": "bits"})
    assert "Sign off this fix to StatefulSet shop/db?" in said and "changes production in part" in said and "copies" not in said, said
    contract["actions"][0]["target"] = "checkout"
    said = ask_person.signoff_question({"contract": contract, "author": "bits"})
    assert "Sign off this fix to shop/checkout?" in said and "tested on copies first" in said and "some of the workload's own pods" in said, said


@pytest.mark.parametrize("said,target", [
    ({"deployment": "checkout"}, "checkout"), ({"kind": "StatefulSet", "name": "db"}, "statefulset/db"),
    ({"kind": "sts", "name": "db"}, "statefulset/db"), ({"kind": "daemonsets.apps", "name": "agent"}, "daemonset/agent"),
    ({"statefulset": "db"}, "statefulset/db"), ({"kind": "Deployment", "name": "checkout"}, "checkout"),
    ({"deployment": "statefulset/db"}, "statefulset/db"), ({}, ""), (None, "")])
def test_a_name_is_read_the_way_the_referee_reads_it(said, target):
    from backend.harness.referee import Workload

    assert names.target_of(said) == target
    if target:
        assert Workload.model_validate({"namespace": "shop", **said}).deployment == target


def test_a_bare_name_may_mean_any_kind_and_a_named_kind_only_itself():
    assert names.same("db", "statefulset/db") and names.same("statefulset/db", "db") and names.same("db", "db")
    assert not names.same("statefulset/db", "daemonset/db") and not names.same("db", "statefulset/db-2") and not names.same("", "")
    assert names.where("shop", "statefulset/db") == "StatefulSet shop/db" and names.where("shop", "checkout") == "shop/checkout"


# ── the cluster as the terminal agent reads it ───────────────────────────────

def reader(cluster):
    return ClusterReader(core=cluster.core, apps=cluster.apps, prometheus_url="", networking=cluster.networking, discovery=False)


def test_the_other_kinds_are_listed_and_described():
    _, _, cluster, _ = rig(stateful_set("db", 3), daemon_set("agent"))
    r = reader(cluster)
    assert r.get("sts", "shop") == "db  ready=3/3" and r.get("daemonsets", "shop") == "agent  ready=3/3"
    text = r.describe("statefulset", "db", "shop")
    info = json.loads(text.split("DETAIL:\n", 1)[1])
    assert info["replicas"] == {"desired": 3, "ready": 3, "available": 3} and info["storage"] == [{"name": "data", "size": "10Gi"}]
    assert info["strategy"]["type"] == "RollingUpdate" and [h["revision"] for h in info["history"]] == [1]
    assert "ready" in r.describe("ds", "agent", "shop")


def test_the_old_value_beside_the_new_one_is_read_from_the_right_kind():
    from kubernetes import client as k

    db = k.V1StatefulSet(spec=k.V1StatefulSetSpec(service_name="db", selector=k.V1LabelSelector(), template=k.V1PodTemplateSpec(
        spec=k.V1PodSpec(containers=[k.V1Container(name="app", image="shop/db:2.0", env=[k.V1EnvVar(name="POOL", value="20")])]))))
    r = ClusterReader(core=SimpleNamespace(), apps=SimpleNamespace(read_namespaced_stateful_set=lambda name, ns, **kw: db), prometheus_url="")
    now = r.settings_now("shop", "statefulset/db", "app")
    assert now("image") == "shop/db:2.0" and now("env", "POOL") == "20"


def test_what_an_agent_reads_before_a_fix(monkeypatch):
    from sniffdog import kit

    ref, _, cluster, _ = rig(stateful_set("db", 5), stateful_set("one", 1), daemon_set("agent"), level=env_level)
    k = SimpleNamespace(api=None, core=cluster.core, apps=cluster.apps, batch=cluster.batch, rbac=cluster.rbac, net=cluster.networking,
                        context="test", discovery=cluster.discovery)
    monkeypatch.setattr(kit, "kube", lambda *a, **kw: k)
    monkeypatch.setattr(kit, "metrics", lambda k: None)
    monkeypatch.setattr(kit, "executor", lambda k: ref.harness.executor)
    seen = look.workload("shop", "db")  # only a name: there is no Deployment called that
    assert seen["workload"] == "shop/statefulset/db" and seen["replicas"] == {"wanted": 5, "ready": 5}
    assert seen["fix_can_be_tested_on_a_copy"] is False and "StatefulSet" in seen["why_not"][0]
    assert seen["a_fix_is_tried"].startswith("on one of its own 5 pods first") and seen["details"]["storage"]
    assert "on the whole StatefulSet, checked before and after" in look.workload("shop", "statefulset/one")["a_fix_is_tried"]
    assert look.workload("shop", "daemonset/agent")["replicas"]["wanted"] == 3
    owned = cluster.objects[("statefulset", "shop", "db")]
    owned["metadata"]["ownerReferences"] = [{"kind": "Cluster", "name": "db", "uid": "u", "controller": True}]
    assert "make the change in that Cluster" in look.workload("shop", "db")["a_fix_is_tried"]


# ── cards, questions and the text for a pull request ─────────────────────────

@pytest.mark.parametrize("name,obj", KINDS)
def test_the_card_says_which_pods_have_the_change_and_what_shipping_does(name, obj):
    ref, cluster, _, r = start(obj, name)
    sid = r["submission_id"]
    card = printed(verdict_card(ref.view(sid)))
    size, of = r["part"]["size"], r["part"]["of"]
    assert f"changes {size} of its {of} pods" in card and "on a copy" not in card
    approve(ref, r)
    view = ref.view(sid)
    card = printed(verdict_card(view))
    if name == "daemonset/agent":  # it doesn't wait on the pods: the next one that starts would get it too
        assert "changed for the test, then put back" in card and "Shipping it changes all 7" in card and "ships it" in card
    else:
        assert f"{size} of {of} pods have the change" in card and f"ships it to the other {of - size}" in card and "puts it back" in card
    assert f"{size} changed pod{'' if size == 1 else 's'}, 2 restarted as before" in card
    from backend.harness import receipts

    text = look.proof(view, receipts.build(ref.harness.memory.get_attempt(r["contract_id"]), None))
    assert text.startswith(f"### Sniffdog test: proven on {size} of {of} pods") and "a copy" not in text
    assert "next to 2 that were restarted unchanged" in text
    assert ship_lines(view["part"])[0].startswith(f"The other {of - size} pods of" if name != "daemonset/agent" else "This changes all 7 pods of")


def test_the_question_before_a_test_and_before_shipping(monkeypatch):
    from sniffdog.agent import change_description

    ref, cluster, _, r = start(stateful_set("db", 5), "statefulset/db")
    contract = ref.harness.memory.get_attempt(r["contract_id"]).contract.model_dump(mode="json")
    session = SimpleNamespace(backend=SimpleNamespace(
        referee_contract=lambda sid: contract, referee_view=ref.view, missing_rights=lambda c, on_a_copy: ""))
    call = {"args": {"submission_id": r["submission_id"]}}
    asked = change_description(session, "Test")(call, None, None)
    for line in part_lines(r["part"]):
        assert line in asked
    assert "StatefulSet shop/db · app" in asked
    approve(ref, r)
    asked = change_description(session, "Ship")(call, None, None)
    assert "Proven on 1 of 5 pods" in asked and "The other 4 pods of StatefulSet shop/db get the change now." in asked


def test_a_fix_of_our_own_says_what_its_one_yes_is_for():
    from backend.harness import Action, ActionKind, Comparator, Expectation, FixContract
    from backend.harness.contract import ContainerPatch

    def lines(obj, target):
        ref, _, _, _ = rig(copy.deepcopy(obj), level=env_level)
        c = FixContract(incident_id="i", entity_id=f"k8s/shop/{target}", failure_type="oom", hypothesis="the cache is too big",
                        actions=[Action(kind=ActionKind.PATCH_CONTAINER, target=target, namespace="shop",
                                        container_patch=ContainerPatch(container="app", env={"CACHE": "small"}))],
                        expectations=[Expectation(metric="memory_working_set", comparator=Comparator.DROP_PCT, value=15, within_seconds=300)])
        ref.harness.memory.add_proposed(c)
        return run(ref.harness.production_lines(c))

    said = lines(stateful_set("db", 5), "statefulset/db")
    assert said[0] == "This changes 1 of the 5 pods of StatefulSet shop/db itself: db-4."
    assert said[-1] == "If it helps, the other 4 follow, checked before and after."
    assert lines(stateful_set("db", 1), "statefulset/db")[0].startswith("This changes the StatefulSet shop/db itself, all of its pods: ")
    owned = stateful_set("db", 5)
    owned["metadata"]["ownerReferences"] = [{"kind": "Cluster", "name": "db", "uid": "u", "controller": True}]
    assert "make the change in that Cluster" in lines(owned, "statefulset/db")[0]


# ── what is remembered ───────────────────────────────────────────────────────

def records(monkeypatch, ref):
    """The records of this machine are what this referee has kept."""
    from sniffdog import guard_context

    db = ref.harness.memory._db
    monkeypatch.setattr(guard_context, "_rows", lambda path, sql, args=(): [dict(r) for r in db.execute(sql, tuple(args)).fetchall()])
    monkeypatch.setattr(guard_context, "_memory_path", lambda: "memory")
    lessons._cache.clear()


def test_earlier_tests_are_found_by_the_name_an_agent_writes(monkeypatch):
    from sniffdog import guard_context

    ref, cluster, _, r = start(stateful_set("db", 5), "statefulset/db", level=lambda pod, age: 150.0 * (
        3.0 if {"name": "CACHE", "value": "small"} in pod["spec"]["containers"][0]["env"] else 1.0))
    done = approve(ref, r)
    assert done["outcome"] == "aborted", done
    records(monkeypatch, ref)
    change = [{"container": "app", "env": {"CACHE": "small"}}]
    (scar,) = scars.in_change({"workload": {"namespace": "shop", "kind": "StatefulSet", "name": "db"}, "change": change})
    assert "on StatefulSet shop/db" in scars.words(scar) and "on some of its pods, made things worse" in scars.words(scar)
    assert scars.in_change({"workload": {"namespace": "shop", "deployment": "db"}, "change": change})
    assert lessons.failed_before("shop", "db", change).text.startswith("StatefulSet shop/db: ")
    assert [f["result"] for f in guard_context.fixes_for("shop", "db")] == ["made things worse"]
    assert not guard_context.fixes_for("shop", "daemonset/db")


def test_an_agent_is_told_what_comes_after_a_part():
    from sniffdog.mcp import next_step

    ref, cluster, _, r = start(stateful_set("db", 5), "statefulset/db")
    approve(ref, r)
    said = next_step(ref.view(r["submission_id"]))
    assert "1 of the 5 pods run the change for now" in said and f"sniffdog referee promote {r['submission_id']}" in said
    assert "Production has not changed" not in said
    ref, cluster, _, r = start(stateful_set("db", 2), "statefulset/db")
    approve(ref, r)
    assert "that this is no proof" in next_step(ref.view(r["submission_id"]))


def test_a_worker_is_told_apart_from_a_service():
    ref, _, _, r = start(worker("mailer", 6), "mailer")
    assert "This changes 2 of the 6 pods of shop/mailer itself." in ref.view(r["submission_id"])["sentence"]
    assert small_cache(workload={"namespace": "shop", "deployment": "mailer"}).workload.deployment == "mailer"


def test_a_test_on_its_own_pods_can_be_followed(monkeypatch, tmp_path):
    from sniffdog import race

    monkeypatch.setenv("SNIFFDOG_HOME", str(tmp_path))
    ref, cluster, _, r = start(stateful_set("db", 5), "statefulset/db")
    contract = ref.harness.memory.get_attempt(r["contract_id"]).contract.model_dump(mode="json")
    followed = race.watch(ref.harness, r["submission_id"], contract)
    said = []
    ref.harness.subscribe(lambda e: said.append(race.standing(followed.data)))
    approve(ref, r)
    assert said[0] != said[-1] and "some of its pods restart, one after the other" in said
    points = followed.data["points"]
    # two unchanged pods and one changed: what is drawn is one pod against one
    assert len(points) >= 5 and all(60 < p["fix"] < 90 and 120 < p["same"] < 170 for p in points[-3:]), points[-3:]


def test_who_leaves_for_the_day_is_told_what_goes_back_without_them(monkeypatch):
    import time

    from sniffdog import leaving

    ref, cluster, _, r = start(stateful_set("db", 5), "statefulset/db")
    approve(ref, r)
    records(monkeypatch, ref)
    now = time.time()
    (part,) = leaving.parts_waiting(now)
    empty = {"window": {}, "casualties": [], "heading": [], "cluster": {"checked": {"dns": 3}}, "notes": [], "sources": {}, "fixes": []}
    said = leaving.judge(empty, now, now + 12 * 3600, parts=[part])["meanwhile"]
    assert said[0]["text"].startswith("db-4 of StatefulSet shop/db goes back at ") and "was proven there" in said[0]["text"]
    assert said[0]["command"] == f"sniffdog referee promote {r['submission_id']}"
    assert leaving.parts_waiting(now + 2 * 3600) == []


# ── what happened to it, in the history and in the brief ─────────────────────

def _written(ref, sid, *results):
    from backend.harness import journal
    from sniffdog.backends import LocalBackend

    for result in results:
        LocalBackend._record_change(ref, sid, result)
    return [(r["kind"], r["workload"], r["detail"].get("target"), r["words"]) for r in journal.read(0) if r["ref"] == sid]


@pytest.mark.parametrize("helps,ship,expected", [
    (True, False, [("referee.tried", "tried on 1 of 5 pods: ")]),
    (False, False, [("referee.tried", "tried on 1 of 5 pods, then put back: ")]),
    (True, True, [("referee.tried", "tried on 1 of 5 pods: "), ("referee.shipped", "shipped: ")]),
])
def test_the_history_never_calls_a_change_on_some_pods_shipped(helps, ship, expected):
    name, obj = KINDS[0]
    ref, _, _, r = start(obj, name, level=env_level if helps else (lambda pod, age: 150.0))
    sid = r["submission_id"]
    results = [run(ref.approve(sid, by="you", changes_production=True))]
    if ship:
        results.append(run(ref.promote(sid, approved_by="you")))
    rows = _written(ref, sid, *results)
    assert [(kind, words[:len(start_)]) for (kind, _, _, words), (_, start_) in zip(rows, expected)] == expected, rows
    assert {(workload, target) for _, workload, target, _ in rows} == {("db", "statefulset/db")}  # found by its plain name, as `try` writes it


def _revision(kind, name, number, created, image):
    import datetime as dt

    return {"metadata": {"name": f"{name}-{number}", "namespace": "shop", "ownerReferences": [{"kind": kind, "name": name}],
                         "creationTimestamp": dt.datetime.fromtimestamp(created, dt.timezone.utc).isoformat()},
            "revision": number, "data": {"spec": {"template": {"$patch": "replace", "spec": {"containers": [{"name": "app", "image": image}]}}}}}


@pytest.mark.parametrize("kind,word", [("StatefulSet", "statefulset"), ("DaemonSet", "daemonset")])
def test_the_brief_tells_what_was_rolled_out_before_it_died_and_how_to_go_back(kind, word):
    from backend.harness import casualties as C

    c = C.Casualty("shop", "db", kind)
    c.first = c.last = 100_000.0
    c.pods, c.causes, c.still_dying = ["db-4"], {"Crash": 3}, True
    kept = [_revision(kind, "db", 1, 10_000.0, "shop/db:1"), _revision(kind, "db", 2, 99_400.0, "shop/db:2"),
            _revision(kind, "other", 3, 99_900.0, "shop/other:3")]
    c.change = C.change_before(c, [], revisions=kept)
    assert c.change["revision"] == 2 and c.change["previous_revision"] == 1 and round(c.change["minutes_before"]) == 10, c.change
    assert c.change["words"] == ["image db:1 → db:2"], c.change
    command, note = C.next_step(c)
    assert command == f"sniffdog try -- kubectl -n shop rollout undo {word}/db"
    assert ("If db-4 stays broken after that, delete it" in note) == (kind == "StatefulSet"), note
    c.change = C.change_before(c, [], revisions=kept[1:])
    assert c.change["words"] == [f"first rollout of this {kind}"] and "rollout undo" not in C.next_step(c)[0]


def test_old_versions_are_read_only_where_a_set_died(monkeypatch):
    from types import SimpleNamespace

    from backend.harness import casualties as C
    from sniffdog import brief_cli

    asked = []

    def list_revisions(namespace):
        asked.append(namespace)
        return {"items": [_revision("StatefulSet", "db", 1, 10.0, "shop/db:1")]}

    clients = SimpleNamespace(apps=SimpleNamespace(list_namespaced_controller_revision=list_revisions))
    g = brief_cli.Gathered(C.Evidence(), None, "")
    assert brief_cli._kept_versions(C.Casualty("shop", "checkout", "Deployment"), g, clients) == [] and asked == []
    for _ in range(2):
        assert len(brief_cli._kept_versions(C.Casualty("shop", "db", "StatefulSet"), g, clients)) == 1
    assert asked == ["shop"]
    refuses = SimpleNamespace(apps=SimpleNamespace(list_namespaced_controller_revision=lambda ns: 1 / 0))
    assert brief_cli._kept_versions(C.Casualty("pay", "db", "StatefulSet"), g, refuses) == []


def test_whether_a_fix_held_is_measured_on_the_sets_own_pods():
    from sniffdog import held

    asked = []

    class Prom:
        def range_all(self, q, *a, **k):
            asked.append(q)
            return []

    fix = {"at": 5000.0, "namespace": "shop", "workload": "db", "metric": "memory_usage", "detail": {"target": "statefulset/db"}}
    assert held._measure(Prom(), fix, 9000.0) == {"state": "unknown"}
    assert asked and all(f'pod=~"{kinds.pod_names("statefulset/db")}"' in q for q in asked), asked
    asked.clear()
    held._measure(Prom(), {**fix, "workload": "checkout", "detail": {"metric": "memory_usage"}}, 9000.0)
    assert asked and all(f'pod=~"{kinds.pod_names("checkout")}"' in q for q in asked), asked

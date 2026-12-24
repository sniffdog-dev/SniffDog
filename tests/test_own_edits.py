"""What a test has written into a pod template comes out again, and nothing else does."""

import copy
import random

import pytest

from backend.harness.own_edits import NOTHING, Entry, edits, go_text, named_in, out_ops, taken_out, unless_all_there

from . import go_template
from .kube_fakes import ApiError, Cluster

ODD = "a&b <c> \"q\" \\ é 😀 \u2028 \n $(NAME) {{ .x }} end"


def template(**app):
    return {"metadata": {"labels": {"app": "x"}, "annotations": {"note/one": "1"}}, "spec": {"containers": [
        {"name": "app", "image": "shop/x:1", "args": ["--fast"], "env": [{"name": "A", "value": "1"}, {"name": "ODD", "value": ODD}],
         "resources": {"limits": {"memory": "512Mi"}}, **app}, {"name": "side", "image": "shop/side:1"}], "securityContext": {"runAsUser": 1000650000}}}


def env(**values):
    return [{"name": k, "value": v} for k, v in values.items()]


# (what the test changes, what somebody else has made of it since, what must be left)
CASES = {
    "nobody has touched it": (template(env=env(A="2", ODD=ODD)), None, template()),
    "restarted": (template(env=env(A="2", ODD=ODD)), lambda t: t["metadata"]["annotations"].update({"kubectl.kubernetes.io/restartedAt": "now"}),
                  {**template(), "metadata": {"labels": {"app": "x"}, "annotations": {"note/one": "1", "kubectl.kubernetes.io/restartedAt": "now"}}}),
    "another image": (template(env=env(A="2", ODD=ODD)), lambda t: t["spec"]["containers"][0].update(image="shop/x:2"), template(image="shop/x:2")),
    "another variable": (template(env=env(A="1", ODD=ODD, NEW="n")), lambda t: t["spec"]["containers"][0]["env"].append({"name": "Z", "value": "z"}),
                         template(env=env(A="1", ODD=ODD, Z="z"))),
    "another container": (template(image="shop/x:9"), lambda t: t["spec"]["containers"].append({"name": "new", "image": "n"}),
                          {**template(), "spec": {**template()["spec"], "containers": [*template()["spec"]["containers"], {"name": "new", "image": "n"}]}}),
    "the same setting": (template(image="shop/x:9"), lambda t: t["spec"]["containers"][0].update(image="shop/x:10"), template(image="shop/x:10")),
    "memory, while they set the CPU": (template(resources={"limits": {"memory": "1Gi"}}),
                                       lambda t: t["spec"]["containers"][0]["resources"]["limits"].update(cpu="1"),
                                       template(resources={"limits": {"memory": "512Mi", "cpu": "1"}})),
    "arguments": (template(args=["--slow", "--safe"]), lambda t: t["spec"].update(nodeSelector={"disk": "ssd"}),
                  {**template(), "spec": {**template()["spec"], "nodeSelector": {"disk": "ssd"}}}),
    "a probe that was not there": (template(readinessProbe={"periodSeconds": 5}), lambda t: t["spec"]["containers"][0].update(image="shop/x:2"),
                                   template(image="shop/x:2")),
    "a variable that was removed": (template(env=env(ODD=ODD)), lambda t: t["spec"]["containers"][0].update(image="shop/x:2"), template(image="shop/x:2")),
}


@pytest.mark.parametrize("change,file,named", [
    ({"env": {"A": "2"}}, {"env": {"A": "1"}}, True),
    ({"env": {"A": "2"}}, {"env": {"A": "2"}}, True),  # it names it, whatever it says
    ({"env": {"A": "2"}}, {"env": {"ODD": "1"}}, False),
    ({"env": {"A": "2"}}, {}, False),
    ({"env": {"A": "2", "NEW": "n"}}, {"env": {"A": "1", "NEW": "x"}}, False),  # it adds one: nothing runs with that so far
    ({"image": "shop/x:2"}, {"image": "shop/x:1"}, True),
    ({"image": "shop/x:2", "env": {"A": "2"}}, {"image": "shop/x:1"}, False),
    ({"resources": {"limits": {"memory": "1Gi"}}}, {"resources": {"limits": {"memory": "512Mi"}}}, True),
    ({"resources": {"limits": {"memory": "1Gi"}}}, {"resources": {"requests": {"memory": "512Mi"}}}, False),
    ({"args": ["--slow"]}, {"args": ["--fast"]}, True)])
def test_whether_a_file_names_every_setting_that_changes(change, file, named):
    def container(what):
        return {**what, **({"env": env(**what["env"])} if "env" in what else {})}

    was, now = template(), template(**container({**change, **({"env": {"A": "1", "ODD": ODD} | change["env"]} if "env" in change else {})}))
    theirs = {"spec": {"containers": [{"name": "app", **container(file)}]}}
    assert named_in(theirs, was, now) is named
    assert named_in(NOTHING, was, now) is False and named_in({"spec": {"containers": [{"name": "other"}]}}, was, now) is False


def patched(there, was, now):
    """The template after the JSON patch of the jobs in the cluster; None where the server refuses it."""
    cluster = Cluster()
    cluster.add("deployment", {"metadata": {"name": "x", "namespace": "shop"}, "spec": {"template": copy.deepcopy(there)}})
    try:
        return cluster.patch("deployment", "x", "shop", out_ops(was, now, "/spec/template"))["spec"]["template"]
    except ApiError as exc:
        assert exc.status == 422
        return None


def still_there(there, was, now, **kw):
    try:
        go_template.run(unless_all_there(was, now, "it still has the change"), {"metadata": {"generation": 3}, "spec": {"template": there}}, **kw)
        return False
    except go_template.Failed as exc:
        assert "it still has the change" in str(exc)
        return True


@pytest.mark.parametrize("case", CASES)
def test_only_the_tests_own_edits_come_out(case):
    now, theirs, left = CASES[case]
    was, there = template(), copy.deepcopy(now)
    if theirs:
        theirs(there)
    assert taken_out(there, was, now) == left
    if case == "the same setting":  # theirs by now: there is nothing to take out
        assert patched(there, was, now) is None and not still_there(there, was, now)
    else:
        assert patched(there, was, now) == left and still_there(there, was, now) and still_there(there, was, now, fractions=True)
    assert not still_there(left, was, now) and patched(left, was, now) is None and taken_out(left, was, now) == left


def test_a_change_is_as_small_as_it_can_be():
    was = template()
    assert edits(was, template(env=env(A="2", ODD=ODD, NEW="n"))) == [
        (("spec", "containers", Entry(0, "app"), "env", Entry(0, "A"), "value"), "1", "2"),
        (("spec", "containers", Entry(0, "app"), "env", 2), NOTHING, {"name": "NEW", "value": "n"})]
    assert edits(was, was) == [] and taken_out({"other": 1}, was, was) == {"other": 1}


@pytest.mark.parametrize("file,left", [
    (NOTHING, "512Mi"), ({"spec": {"containers": [{"name": "app", "image": "shop/x:2"}]}}, "512Mi"),
    ({"spec": {"containers": [{"name": "side"}, {"name": "app", "resources": {"limits": {"memory": "1024Mi"}}}]}}, "1Gi")])
def test_what_is_in_the_file_somebody_has_applied_since_is_theirs(file, left):
    was, now = template(), template(resources={"limits": {"memory": "1Gi"}})
    there = template(resources={"limits": {"memory": "1Gi"}}, image="shop/x:2")
    assert taken_out(there, was, now, file) == template(resources={"limits": {"memory": left}}, image="shop/x:2")


def test_here_and_in_the_cluster_the_same_is_found_whatever_was_edited():
    """The merge on this side, the patch in the cluster, and the template that asks before the hold is let go."""
    rng, mixed, refused = random.Random(11), 0, 0

    def edited(t, who):
        t = copy.deepcopy(t)
        for _ in range(rng.choice((1, 1, 2, 3))):
            c = rng.choice(t["spec"]["containers"])
            what = rng.randrange(7)
            if what == 0:
                c["image"] = f"shop/{who}:{rng.randrange(3)}"
            elif what == 1 and c.get("env"):
                rng.choice(c["env"])["value"] = f"{who}{rng.randrange(3)}"
            elif what == 2:
                c.setdefault("env", []).append({"name": f"{who}{len(c['env'])}{rng.randrange(99)}", "value": "1"})
            elif what == 3:
                c.setdefault("resources", {}).setdefault("limits", {})[rng.choice(("memory", "cpu"))] = f"{who}-{rng.randrange(3)}"
            elif what == 4:
                t["metadata"].setdefault("annotations", {})[f"{who}/at"] = str(rng.randrange(3))
            elif what == 5:
                t["spec"]["securityContext"] = {"runAsUser": rng.choice((1000650000, 7))}
            else:
                c["args"] = [who, str(rng.randrange(2))]
        return t

    for _ in range(600):
        was = template()
        now = edited(was, "test")
        there = edited(now, "them") if rng.random() < 0.8 else now
        if was == now:
            continue
        by_patch, by_merge = patched(there, was, now), taken_out(there, was, now)
        assert still_there(there, was, now) == (by_patch is not None)
        if by_patch is None:
            refused += 1
            assert taken_out(by_merge, was, now) == by_merge  # what is left of the change here is taken out one by one
        else:
            mixed += there != now
            assert by_patch == by_merge
    assert mixed > 100 and refused > 50, (mixed, refused)


def test_a_text_for_go_is_plain_ascii():
    assert go_text(ODD).isascii() and go_text('a"b') == '"a\\u0022b"' and "\\U0001f600" in go_text("😀")

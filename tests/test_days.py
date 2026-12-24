"""`sniffdog brief --live` for days: what it does when the network, the login, the disk or the computer itself goes away for a
while. Against a pretend cluster over real HTTP, whose watches forget, end and fall silent as real ones do."""

import json
import os
import sqlite3
import threading
import time
from types import SimpleNamespace as NS

import pytest

from backend.harness import kube
from sniffdog import blackbox as B
from sniffdog import kit

from .pretend_days import Watched
from .test_slack import until


@pytest.fixture()
def cluster(monkeypatch):
    with Watched() as c:
        c.workload("shop", "checkout")
        monkeypatch.setenv("KUBECONFIG", c.kubeconfig)
        monkeypatch.setattr(kube, "cluster_mark", lambda context=None: "ca:1")
        kit.forget()
        yield c
        kit.forget()


@pytest.fixture()
def recorder(cluster, monkeypatch, tmp_path):
    """The recorder, with its loop in a thread of its own."""
    made = []

    def make(namespaces=None, store=None, clients=None, **kw):
        said, gaps = [], []
        clients = clients or kit._real_kube()
        rec = B.Recorder(clients.core, clients.apps, store or B.Store(tmp_path / "box.sqlite3"), namespaces, on_death=said.append,
                         on_gap=lambda *g: gaps.append(g), fresh=kit._real_kube, cluster="ca:1", **kw)
        rec.said, rec.gaps = said, gaps
        rec.start()

        def loop():
            while not rec.stop.is_set():
                rec.pump(0.05)

        thread = threading.Thread(target=loop, daemon=True)
        thread.start()
        until(lambda: cluster.watches >= sum(f.what == "pod" for f in rec._feeds) or rec.problem)
        made.append((rec, thread))
        return rec

    yield make
    for rec, thread in made:
        rec.close()
        thread.join(3)
        rec.store.close()


def test_a_death_is_recorded_once_with_its_last_words(cluster, recorder):
    rec = recorder()
    cluster.dies("shop", "checkout", "OOMKilled", logs="one\nthe last words\n")
    until(lambda: rec.said)
    cluster.hang_up()  # the watch is opened again and tells it once more
    cluster.dies("shop", "checkout", "OOMKilled", logs="again\n")
    until(lambda: len(rec.said) == 2)
    cluster.compact()
    cluster.hang_up()
    until(lambda: cluster.lists > 2)
    time.sleep(0.3)
    kept = rec.store.deaths(0)
    assert len(rec.said) == len(kept) == 2 and kept[0]["logs"][-1] == "the last words" and kept[0]["workload"] == "checkout"
    assert kept[0]["cluster"] == "ca:1" and kept[0]["exit_code"] == 137


def test_a_quiet_cluster_is_no_trouble(cluster, recorder, monkeypatch):
    """The watch had the ten seconds of an ordinary request, so a quiet cluster looked like a broken one six times a minute."""
    monkeypatch.setattr(B, "SILENCE", 0.6)
    cluster.bookmarks = 9999.0  # and this server sends no bookmarks either
    rec = recorder()
    seen, end = [], time.monotonic() + 3
    while time.monotonic() < end:
        seen.append(rec.problem)
        time.sleep(0.05)
    assert set(seen) == {""} and cluster.watches > 4 and not rec.gaps
    cluster.dies("shop", "checkout")
    until(lambda: rec.said)


def test_a_connection_that_went_dead_is_noticed_and_nothing_is_lost(cluster, recorder, monkeypatch):
    monkeypatch.setattr(B, "SILENCE", 1.0)
    rec = recorder()
    cluster.mute = True
    cluster.dies("shop", "checkout", "OOMKilled")
    time.sleep(0.5)
    assert not rec.said
    cluster.mute = False
    cluster.hang_up()
    until(lambda: rec.said)
    assert len(rec.said) == 1


def test_what_happened_while_the_cluster_was_away_is_read_afterwards_and_said(cluster, recorder):
    rec = recorder()
    cluster.away = True
    cluster.hang_up()
    until(lambda: rec.problem)
    assert "127.0.0.1" in rec.problem or "reach" in rec.problem or "connection" in rec.problem.lower()
    for i in range(3):
        cluster.dies("shop", "checkout", "Error", logs=f"death {i}")
    cluster.compact()
    for f in rec._feeds:
        f.heard = (f.heard or time.time()) - 400  # it was away for longer than that took here
    cluster.away = False
    until(lambda: rec.gaps, 40)
    since, till, why, deaths = rec.gaps[0]
    time.sleep(1)
    assert len(rec.gaps) == 1 and deaths == 1 and till - since > 400 and why and not rec.problem
    until(lambda: rec.said)
    assert rec.said[0]["missed"] == 2 and rec.said[0]["logs"] == ["death 2"]


def test_a_login_that_ends_is_made_anew(cluster, recorder, monkeypatch):
    def as_user(token):
        cluster.write_kubeconfig("config", [cluster.context(user={"token": token})])

    cluster.tokens = {"first"}
    as_user("first")
    rec = recorder()
    assert not rec.problem
    cluster.tokens = {"second"}  # an hour later
    cluster.hang_up()
    until(lambda: rec.problem)
    as_user("second")  # the person's tools have written a new one
    until(lambda: not rec.problem, 30)
    cluster.dies("shop", "checkout")
    until(lambda: rec.said)


def test_a_full_disk_loses_no_death(cluster, recorder, tmp_path):
    class Full(B.Store):
        full = False

        def _check(self):
            if self.full:
                raise sqlite3.OperationalError("database or disk is full")

        def add_death(self, d):
            self._check()
            return super().add_death(d)

        def set_meta(self, *a):
            self._check()
            super().set_meta(*a)

        def watching(self, *a):
            self._check()
            super().watching(*a)

    store = Full(tmp_path / "full.sqlite3")
    rec = recorder(store=store)
    store.full = True
    cluster.dies("shop", "checkout", "OOMKilled")
    until(lambda: rec.full)
    rec.beat("everything")  # what it does twice a minute ended the program before
    assert rec.full == "the disk is full" and len(rec.said) == 1 and not store.deaths(0)
    store.full, rec._retry = False, 0
    until(lambda: not rec.full)
    assert len(store.deaths(0)) == 1 and not rec.unsaved


def test_only_the_last_deaths_of_a_crash_loop_keep_their_logs(tmp_path):
    store = B.Store(tmp_path / "b.sqlite3")
    store.con.execute("PRAGMA synchronous=OFF")
    line = "x" * 290
    for i in range(1000):
        store.add_death({"namespace": "shop", "workload": "checkout", "pod": "checkout-1", "container": "app", "reason": "Error", "restart_count": i,
                         "finished": time.time() - 14 * 86400 + i * 300, "logs": [line] * 200, "events": ["e" * 200] * 15})
    kept = store.deaths(0, cluster="")
    assert len(kept) == 1000 and sum(bool(d["logs"]) for d in kept) == B.WHOLE and kept[-1]["logs"] and not kept[0]["logs"]
    assert store.size() < 4 * 2 ** 20


def test_an_old_store_is_read_and_knows_clusters_from_then_on(tmp_path):
    old = sqlite3.connect(tmp_path / "old.sqlite3")
    old.executescript("""CREATE TABLE deaths (id INTEGER PRIMARY KEY AUTOINCREMENT, recorded REAL NOT NULL, finished REAL, started REAL,
      namespace TEXT NOT NULL, workload TEXT, kind TEXT, pod TEXT NOT NULL, container TEXT NOT NULL DEFAULT '', reason TEXT, exit_code INTEGER,
      restart_count INTEGER NOT NULL DEFAULT 0, image TEXT, resources TEXT, env_names TEXT, node TEXT, message TEXT, logs TEXT, events TEXT,
      revision TEXT, since_rollout REAL, UNIQUE(namespace, pod, container, restart_count, reason));
      CREATE TABLE events (uid TEXT PRIMARY KEY, namespace TEXT, kind TEXT, name TEXT, reason TEXT, message TEXT, count INTEGER, first REAL, last REAL);
      CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);""")
    old.execute("INSERT INTO deaths (recorded, finished, namespace, workload, pod, container, reason, logs) VALUES (?,?,'shop','db','db-0','app','Error',?)",
                [time.time(), time.time(), json.dumps(["old words"])])
    old.commit()
    old.close()
    store = B.Store(tmp_path / "old.sqlite3")
    assert [d["logs"] for d in store.deaths(0, cluster="ca:1")] == [["old words"]]  # its cluster is not known: it is shown everywhere
    same = {"namespace": "shop", "workload": "db", "pod": "db-0", "container": "app", "reason": "OOMKilled", "restart_count": 4, "finished": time.time()}
    assert store.add_death({**same, "cluster": "ca:1"}) and store.add_death({**same, "cluster": "ca:2"})
    assert not store.add_death({**same, "cluster": "ca:1"})
    assert [len(store.deaths(0, cluster=c)) for c in ("ca:1", "ca:2", "ca:3", "")] == [2, 2, 1, 3]
    store.add_event({"uid": "e1", "namespace": "shop", "last": time.time(), "cluster": "ca:2"})
    assert not store.events(0, "ca:1") and store.events(0, "ca:2")


def test_secrets_are_masked_before_they_are_cut():
    token = "ghp_" + "a1B2" * 9
    assert "a1B2" not in "".join(B.clean_logs("x " * 145 + token + " done"))
    assert "a1B2" not in B.masked("y " * 249 + token, 505)
    began = time.monotonic()
    said = B.clean_logs("\n".join(["Zm9vYmFy" * 500] * 200))  # an encoded file in a log took minutes
    assert time.monotonic() - began < 3 and said[0] == "[…]"


@pytest.mark.parametrize("state,news", [({"finishedAt": 3 * 86400}, 0), ({"finishedAt": 30}, 1)])
def test_a_pod_that_failed_long_ago_did_not_die_when_the_recorder_began(state, news):
    from .pretend import iso

    pod = {"metadata": {"namespace": "shop", "name": "nightly-1"}, "spec": {"containers": [{"name": "app"}]}, "status": {
        "phase": "Failed", "containerStatuses": [{"name": "app", "state": {"terminated": {"exitCode": 2, "reason": "Error", "finishedAt": iso(state["finishedAt"])}}}]}}
    found = B.Tracker().deaths(pod)
    assert len(found) == news and all(d["container"] == "app" and d["exit_code"] == 2 and d["current"] for d in found)


def test_what_is_older_than_two_weeks_is_forgotten_and_so_are_logs_when_there_are_too_many(tmp_path, monkeypatch):
    store, now = B.Store(tmp_path / "p.sqlite3"), time.time()
    store.con.execute("PRAGMA synchronous=OFF")
    for i in range(60):
        store.add_death({"namespace": "shop", "workload": f"w{i}", "pod": f"p{i}", "container": "app", "reason": "Error", "finished": now - i * 86400 / 2,
                         "logs": ["x" * 290] * 200})
    store.watching("r", now - 20 * 86400, now - 15 * 86400)
    assert store.prune(now) == 31 and len(store.deaths(0, cluster="")) == 29 and store.last_watched() is None
    monkeypatch.setattr(B, "MOST_BYTES", 2 ** 20)
    store.prune(now)
    kept = store.deaths(0, cluster="")
    assert len(kept) == 29 and store.size() <= 2 ** 20 + 60_000 and (not kept[0]["logs"])


def test_an_init_container_that_fails_is_a_death_too(cluster, recorder):
    rec = recorder()
    cluster.dies("shop", "checkout", "Error", init="migrate", logs="no such table\n")
    until(lambda: rec.said)
    assert rec.said[0]["container"] == "migrate" and rec.said[0]["logs"] == ["no such table"]


def test_a_thousand_events_do_not_keep_a_death_waiting(cluster, recorder):
    rec = recorder()
    for i in range(3000):
        cluster.warning("shop", f"pod-{i % 50}", "FailedScheduling", f"0/3 nodes are available: {i}", uid=f"e{i}")
    cluster.dies("shop", "checkout")
    began = time.monotonic()
    until(lambda: rec.said, 15)
    assert time.monotonic() - began < 5
    until(lambda: len(rec.store.events(0, "ca:1")) == 3000, 20)


def test_the_memory_does_not_grow_with_pods_that_are_gone(cluster, recorder):
    rec = recorder()
    for i in range(300):
        cluster.add("v1", "pods", {**json.loads(json.dumps(cluster.pods_of("shop", "checkout")[0])), "metadata": {
            "name": f"job-{i}", "namespace": "shop", "labels": {}}})
    until(lambda: len(rec.tracker.seen) >= 300)
    with cluster.lock:
        for i in range(300):
            cluster.objects[("v1", "pods")].pop(("shop", f"job-{i}"))
        cluster._lists.clear()
        cluster.add("v1", "configmaps", {"metadata": {"name": "x", "namespace": "shop"}})  # things went on
        cluster.compact()  # their end was never told
    cluster.hang_up()
    until(lambda: len(rec.tracker.seen) < 5)


def test_an_account_that_sees_one_namespace_records_that_one(cluster, recorder):
    cluster.workload("cart", "cart")
    cluster.may = lambda verb, group, resource, ns: ns in ("shop", "cart") and resource != "events"
    rec = recorder(namespaces=["shop", "cart"])
    cluster.dies("cart", "cart")
    until(lambda: rec.said)
    until(lambda: rec.notes)
    assert "events" in rec.notes[0] and "without the cluster's warnings" in rec.notes[0] and not rec.problem


def test_a_namespace_that_is_made_later_is_recorded_too(cluster, recorder):
    rec = recorder(known=["shop"])
    cluster.workload("preview-42", "web")
    cluster.dies("preview-42", "web", "OOMKilled")
    until(lambda: rec.said)
    assert rec.said[0]["namespace"] == "preview-42"


def test_who_may_not_watch_the_whole_cluster_watches_each_namespace(cluster, recorder):
    cluster.workload("cart", "cart")
    cluster.may = lambda verb, group, resource, ns: bool(ns) or resource == "namespaces"
    rec = recorder(known=["shop", "cart"])
    until(lambda: len(rec._feeds) == 4 and cluster.watches >= 4)
    cluster.dies("cart", "cart")
    until(lambda: rec.said)
    assert "2 namespaces are watched one by one" in rec.notes[0] and not rec.problem


def test_one_gap_is_said_once_for_all_namespaces(cluster, recorder):
    cluster.workload("cart", "cart")
    rec = recorder(namespaces=["shop", "cart"])
    until(lambda: cluster.watches >= 4)
    cluster.dies("cart", "cart")
    until(lambda: rec.said)
    cluster.away = True
    cluster.hang_up()
    until(lambda: rec.problem)
    cluster.dies("shop", "checkout")
    cluster.dies("cart", "cart")
    cluster.compact()
    for f in rec._feeds:
        f.heard = (f.heard or time.time()) - 400
    cluster.away = False
    until(lambda: rec.gaps, 40)
    time.sleep(1)
    assert len(rec.gaps) == 1 and rec.gaps[0][3] == 2 and "reach" in rec.gaps[0][2]


def test_the_time_it_was_blind_is_never_written_down_as_watched(tmp_path):
    store, now = B.Store(tmp_path / "box.sqlite3"), time.time()
    rec = B.Recorder(None, None, store, None, cluster="ca:1")
    rec.since = now - 7200
    store.watching(rec.run, rec.since, now - 3600, "ca:1")  # the last note before the network went
    rec._caught_up(B._Feed("pod", None), {"there": set(), "since": now - 3600, "at": now})
    rec._say_gap()
    rec.beat()
    assert rec._gap  # it is back, and another watch may follow at once: neither told yet, nor counted as watched
    until(lambda: rec._say_gap() or not rec._gap, 3)
    rec.beat()
    holes = store.unwatched(now - 7200, time.time(), "ca:1")
    assert len(holes) == 1 and 3590 < holes[0][1] - holes[0][0] < 3610


def test_what_died_before_it_ran_again_is_read_when_it_starts(cluster, recorder, tmp_path):
    store = B.Store(tmp_path / "box.sqlite3")
    store.watching("r1", time.time() - 7200, time.time() - 3600, "ca:1", "everything")
    cluster.dies("shop", "checkout", "OOMKilled", ago=1800, logs="in the night")
    rec = recorder(store=store)
    until(lambda: rec.said and rec.gaps)
    assert rec.gaps[0][2] == "" and rec.gaps[0][3] == 1 and rec.said[0]["logs"] == ["in the night"] and not rec.said[0]["missed"]
    rec.beat("everything")
    holes = store.unwatched(time.time() - 86400, time.time(), "ca:1")
    assert len(holes) == 1 and 3500 < holes[0][1] - holes[0][0] < 3700


def test_nothing_died_is_only_said_of_a_time_that_was_watched_throughout(monkeypatch):
    from sniffdog import presence

    now, store = time.time(), B.Store()
    store.watching("a", now - 9 * 3600, now - 5 * 3600, "ca:1")
    store.watching("b", now - 2 * 3600, now, "ca:1")  # the laptop slept for three hours
    assert not presence.recorder_covers(now - 8 * 3600, now) and presence.recorder_covers(now - 3600, now)
    store.watching("c", now - 5 * 3600, now - 2 * 3600, "ca:1")
    assert presence.recorder_covers(now - 8 * 3600, now) and not presence.recorder_covers(now - 8 * 3600, now + 3600)
    assert not presence.recorder_covers(now - 20 * 3600, now)


def test_what_nobody_saw_is_counted_over_a_new_start(cluster, recorder, tmp_path):
    rec = recorder()
    cluster.dies("shop", "checkout", "Error")
    until(lambda: rec.said)
    rec.close()
    for _ in range(5):
        cluster.dies("shop", "checkout", "Error")
    again = recorder(store=B.Store(tmp_path / "box.sqlite3"))
    until(lambda: again.said)
    assert again.said[0]["missed"] == 4 and again.said[0]["restart_count"] == 6


def test_a_login_that_ends_every_hour_is_no_news(cluster, recorder):
    token = cluster.folder / "token"
    token.write_text("t0")
    cluster.tokens = {"t0"}
    cluster.program("login", f"import json\nprint(json.dumps({{'apiVersion': 'client.authentication.k8s.io/v1', 'kind': 'ExecCredential', "
                             f"'status': {{'token': open({str(token)!r}).read()}}}}))\n")
    os.environ["PATH"], before = str(cluster.bin) + os.pathsep + os.environ["PATH"], os.environ["PATH"]
    try:
        cluster.write_kubeconfig("config", [cluster.context(user={"exec": {"apiVersion": "client.authentication.k8s.io/v1", "command": "login",
                                                                           "interactiveMode": "Never"}})])
        rec = recorder()
        troubles = []
        said = rec._trouble
        rec._trouble = lambda feed, exc: (troubles.append(getattr(exc, "status", None)), said(feed, exc))
        for i in range(1, 4):
            token.write_text(f"t{i}")
            cluster.tokens = {f"t{i}"}
            cluster.hang_up()
            cluster.dies("shop", "checkout", "Error")
            until(lambda: len(rec.said) == i, 90)  # each login is a program of its own, and starts slowly on a busy machine
            until(lambda: not any(f.problem for f in rec._feeds), 90)
        assert 401 not in troubles
        until(lambda: not rec.problem)
    finally:
        os.environ["PATH"] = before


def test_a_copy_that_a_test_made_is_not_a_death_of_the_service(cluster, recorder):
    rec = recorder()
    pod = json.loads(json.dumps(cluster.pods_of("shop", "checkout")[0]))
    pod["metadata"].update(name="checkout-copy", labels={"sniffdog.io/arm": "treatment"})
    pod["status"]["containerStatuses"][0].update(restartCount=1, lastState={"terminated": {"reason": "OOMKilled", "exitCode": 137, "finishedAt": cluster.iso()}})
    cluster.add("v1", "pods", pod)
    cluster.dies("shop", "checkout")
    until(lambda: rec.said)
    time.sleep(0.2)
    assert len(rec.said) == 1 and rec.said[0]["pod"] != "checkout-copy"


def test_two_windows_show_each_death_and_keep_it_once(cluster, recorder, tmp_path):
    one, two = recorder(), recorder(store=B.Store(tmp_path / "box.sqlite3"))
    cluster.dies("shop", "checkout")
    until(lambda: one.said and two.said)
    assert len(one.store.deaths(0, cluster="ca:1")) == 1


def test_no_kind_of_failure_ends_the_loop(cluster, monkeypatch, tmp_path):
    rec = B.Recorder(NS(), NS(), B.Store(tmp_path / "x.sqlite3"), None, cluster="ca:1")
    feed = B._Feed("pod", None)
    for bad in ({"type": "ADDED", "object": {"metadata": None, "status": {"containerStatuses": [None]}}}, {"type": "ADDED", "object": {}}):
        rec._q["pod"].put((feed, bad))
    assert rec.pump(0.01) == 2
    rec.close()

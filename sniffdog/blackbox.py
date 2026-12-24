"""`sniffdog brief --live`: record every death at the moment it happens, so the morning brief has the evidence.

When a container dies, Kubernetes keeps its previous logs only until the pod goes, and its events for an hour.
The recorder watches pods and warning events, and on a death stores a dossier on this machine: what died, how,
its last log lines (credentials masked), its events, its settings (env names only, never values), and the rollout before it.

It is made to stay open for days. A connection that has gone silent is noticed and opened again, a login that ended is made anew,
and after a time in which it could not see the cluster it reads what the cluster still remembers of it, once, and says from when to
when that was.

The store is SQLite at ``HOME/blackbox/blackbox.sqlite3``, kept 14 days. The last 20 deaths of a container keep their log lines;
of older ones stays what, when and how, so a crash loop does not fill a disk. Nothing leaves this machine.
"""

from __future__ import annotations

import collections
import json
import queue
import random
import re
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Iterable

from backend.harness import casualties as C
from backend.harness.db import set_up

RETENTION_DAYS = 14
LOG_LINES = 200
WHOLE = 20  # how many deaths of one container keep their log lines and events
MOST_BYTES = 200 * 2 ** 20  # over this, the oldest log lines go first
SILENCE = 90.0  # a watch that says nothing for this long is asked whether it is still there: a healthy one sends a bookmark a minute
AT_ONCE = 2.0  # seconds the recorder works on what came in before it looks after everything else
FIRST_SIGHT = 180.0  # a death older than this, in a pod never seen before, is history and not news


def db_path() -> Path:
    from . import backends

    return Path(backends.HOME) / "blackbox" / "blackbox.sqlite3"


_DEATHS = """(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  recorded REAL NOT NULL,
  finished REAL,
  started REAL,
  cluster TEXT NOT NULL DEFAULT '',
  namespace TEXT NOT NULL,
  workload TEXT,
  kind TEXT,
  pod TEXT NOT NULL,
  container TEXT NOT NULL DEFAULT '',
  reason TEXT,
  exit_code INTEGER,
  restart_count INTEGER NOT NULL DEFAULT 0,
  image TEXT,
  resources TEXT,
  env_names TEXT,
  node TEXT,
  message TEXT,
  logs TEXT,
  events TEXT,
  revision TEXT,
  since_rollout REAL,
  UNIQUE(cluster, namespace, pod, container, restart_count, reason)
)"""
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS deaths {_DEATHS};
CREATE INDEX IF NOT EXISTS deaths_when ON deaths(finished);
CREATE INDEX IF NOT EXISTS deaths_whose ON deaths(namespace, workload, container);
CREATE TABLE IF NOT EXISTS events (
  uid TEXT PRIMARY KEY,
  namespace TEXT,
  kind TEXT,
  name TEXT,
  reason TEXT,
  message TEXT,
  count INTEGER,
  first REAL,
  last REAL,
  cluster TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS events_when ON events(last);
CREATE TABLE IF NOT EXISTS watched (run TEXT, start REAL, until REAL, cluster TEXT, scope TEXT, PRIMARY KEY (run, start));
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def _bring_up_to_date(con: sqlite3.Connection) -> None:
    """A store written before 0.4.2 does not say which cluster a death was in. What it holds is kept, and shown everywhere."""
    def columns(table: str) -> list[str]:
        return [r[1] for r in con.execute(f"PRAGMA table_info({table})")]

    old = columns("deaths")
    if old and "cluster" not in old:
        shared = ",".join(old)
        con.executescript(f"BEGIN IMMEDIATE; ALTER TABLE deaths RENAME TO deaths_before; CREATE TABLE deaths {_DEATHS}; "
                          f"INSERT INTO deaths ({shared}) SELECT {shared} FROM deaths_before; DROP TABLE deaths_before; COMMIT;")
    if (old := columns("events")) and "cluster" not in old:
        con.execute("ALTER TABLE events ADD COLUMN cluster TEXT NOT NULL DEFAULT ''")
        con.commit()


def this_cluster() -> str:
    from backend.harness import kube

    try:
        return kube.cluster_mark()
    except Exception:  # noqa: BLE001
        return ""


class Store:
    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path or db_path())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(str(self.path), timeout=5, check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        _bring_up_to_date(self.con)
        set_up(self.con, SCHEMA)
        self.lock = threading.Lock()

    @classmethod
    def existing(cls) -> "Store | None":
        return cls() if db_path().is_file() else None

    def close(self) -> None:
        self.con.close()

    def add_death(self, d: dict) -> bool:
        """True when this death is new (the same death seen again after a re-list is ignored)."""
        cols = ["recorded", "finished", "started", "cluster", "namespace", "workload", "kind", "pod", "container", "reason",
                "exit_code", "restart_count", "image", "resources", "env_names", "node", "message", "logs", "events",
                "revision", "since_rollout"]
        row = {**{k: None for k in cols}, **d, "recorded": d.get("recorded") or time.time()}
        for k in ("resources", "env_names", "logs", "events"):
            if row[k] is not None and not isinstance(row[k], str):
                row[k] = json.dumps(row[k])
        row["container"], row["cluster"] = row["container"] or "", row["cluster"] or ""
        row["restart_count"] = row["restart_count"] or 0
        whose = [row["namespace"], row["workload"], row["container"]]
        with self.lock, self.con:
            new = self.con.execute(f"INSERT OR IGNORE INTO deaths ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                                   [row[k] for k in cols]).rowcount == 1
            if new:
                same = "namespace=? AND workload IS ? AND container=?"
                self.con.execute(f"UPDATE deaths SET logs=NULL, events=NULL WHERE {same} AND logs IS NOT NULL AND id NOT IN (SELECT id FROM "
                                 f"deaths WHERE {same} ORDER BY COALESCE(finished, recorded) DESC LIMIT {WHOLE})", [*whose, *whose])
            return new

    def just_recorded(self, d: dict, within: float = 60.0) -> bool:
        """Another window on this machine wrote this death down a moment before."""
        row = self.con.execute("SELECT recorded FROM deaths WHERE cluster=? AND namespace=? AND pod=? AND container=? AND restart_count=? "
                               "AND reason=?", [d.get("cluster") or "", d["namespace"], d["pod"], d.get("container") or "",
                                                d.get("restart_count") or 0, d.get("reason")]).fetchone()
        return bool(row) and time.time() - row["recorded"] < within

    def last_count(self, d: dict) -> int | None:
        """How often this container had been started again when its last death before this one was recorded."""
        return self.con.execute("SELECT MAX(restart_count) FROM deaths WHERE cluster=? AND namespace=? AND pod=? AND container=? AND "
                                "restart_count<?", [d.get("cluster") or "", d["namespace"], d["pod"], d.get("container") or "",
                                                    d.get("restart_count") or 0]).fetchone()[0]

    def add_event(self, e: dict) -> None:
        self.add_events([e])

    def add_events(self, events: list[dict]) -> None:
        """All of them in one go: a cluster in trouble has thousands a minute."""
        with self.lock, self.con:
            self.con.executemany(
                "INSERT INTO events (uid, namespace, kind, name, reason, message, count, first, last, cluster) VALUES "
                "(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(uid) DO UPDATE SET count=excluded.count, last=excluded.last, "
                "message=excluded.message",
                [[e["uid"], e.get("namespace"), e.get("kind"), e.get("name"), e.get("reason"), e.get("message"),
                  e.get("count") or 1, e.get("first"), e.get("last"), e.get("cluster") or ""] for e in events])

    def deaths(self, since: float, namespaces: Iterable[str] | None = None, cluster: str | None = None) -> list[dict]:
        """Those of the cluster in use (``cluster``: of another one; "" of all). Those whose cluster is not known are always there."""
        where = this_cluster() if cluster is None else cluster
        rows = self.con.execute("SELECT * FROM deaths WHERE COALESCE(finished, recorded) >= ? AND (?='' OR cluster IN ('', ?)) "
                                "ORDER BY finished", [since, where, where]).fetchall()
        out = []
        wanted = set(namespaces) if namespaces is not None else None
        for r in rows:
            d = dict(r)
            if wanted is not None and d["namespace"] not in wanted:
                continue
            for k in ("resources", "env_names", "logs", "events"):
                try:
                    d[k] = json.loads(d[k]) if d[k] else ([] if k != "resources" else {})
                except ValueError:
                    d[k] = [] if k != "resources" else {}
            d["at"] = d.get("finished") or d.get("recorded")
            out.append(d)
        return out

    def events(self, since: float, cluster: str | None = None) -> list[dict]:
        where = this_cluster() if cluster is None else cluster
        rows = self.con.execute("SELECT * FROM events WHERE last >= ? AND (?='' OR cluster IN ('', ?))", [since, where, where]).fetchall()
        return [{"type": "Warning", "reason": r["reason"], "message": r["message"], "count": r["count"],
                 "lastTimestamp": r["last"], "involvedObject": {"namespace": r["namespace"], "kind": r["kind"],
                                                                "name": r["name"]},
                 "metadata": {"namespace": r["namespace"]}} for r in rows]

    # when somebody was watching
    def watching(self, run: str, start: float, now: float, cluster: str = "", scope: str = "") -> None:
        with self.lock, self.con:
            self.con.execute("INSERT INTO watched (run, start, until, cluster, scope) VALUES (?,?,?,?,?) ON CONFLICT(run, start) DO UPDATE "
                             "SET until=excluded.until", [run, start, now, cluster, scope])

    def last_watched(self, cluster: str = "") -> float | None:
        return self.con.execute("SELECT MAX(until) FROM watched WHERE cluster=?", [cluster]).fetchone()[0]

    def unwatched(self, since: float, now: float, cluster: str | None = None, short: float = 120.0) -> list[tuple[float, float]]:
        """The times nobody was recording this cluster, from the first time somebody did; pauses under ``short`` seconds are none."""
        where = this_cluster() if cluster is None else cluster
        rows = self.con.execute("SELECT start, until FROM watched WHERE (?='' OR cluster=?) ORDER BY start", [where, where]).fetchall()
        if not rows:
            return []
        out, seen = [], max(since, rows[0]["start"])
        for r in rows:
            if r["start"] - seen >= short:
                out.append((seen, r["start"]))
            seen = max(seen, r["until"])
        if now - seen >= short:
            out.append((seen, now))
        return out

    def prune(self, now: float | None = None) -> int:
        cut = (now or time.time()) - RETENTION_DAYS * 86400
        with self.lock, self.con:
            n = self.con.execute("DELETE FROM deaths WHERE COALESCE(finished, recorded) < ?", [cut]).rowcount
            n += self.con.execute("DELETE FROM events WHERE last < ?", [cut]).rowcount
            self.con.execute("DELETE FROM watched WHERE until < ?", [cut])
            while self.size() > MOST_BYTES and self.con.execute(
                    "UPDATE deaths SET logs=NULL, events=NULL WHERE id IN (SELECT id FROM deaths WHERE logs IS NOT NULL ORDER BY "
                    "COALESCE(finished, recorded) LIMIT 200)").rowcount:
                pass
        return n

    def size(self) -> int:
        """Bytes in use, without the pages that are free to be written again."""
        pages, free, each = (self.con.execute(f"PRAGMA {p}").fetchone()[0] for p in ("page_count", "freelist_count", "page_size"))
        return (pages - free) * each

    def set_meta(self, key: str, value) -> None:
        with self.lock, self.con:
            self.con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", [key, json.dumps(value)])

    def meta(self, key: str, default=None):
        row = self.con.execute("SELECT value FROM meta WHERE key=?", [key]).fetchone()
        return json.loads(row["value"]) if row else default

    def summary(self) -> dict:
        n, first, last = self.con.execute(
            "SELECT COUNT(*), MIN(COALESCE(finished, recorded)), MAX(COALESCE(finished, recorded)) FROM deaths"
        ).fetchone()
        events = self.con.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        return {"deaths": n, "first": first, "last": last, "events": events, "heartbeat": self.meta("heartbeat"),
                "started": self.meta("started"), "scope": self.meta("scope")}


# ── turning watch events into deaths ─────────────────────────────────────────

def env_names(container: dict) -> list[str]:
    return [e.get("name", "") for e in container.get("env") or []]


def _ended_at(st: dict) -> float | None:
    """When a failed pod failed, as far as it says: an evicted one is kept for weeks."""
    ends = [C.ts(((c.get("state") or {}).get("terminated") or {}).get("finishedAt")) for c in st.get("containerStatuses") or []]
    ends = [e for e in ends if e] or [C.ts(c.get("lastTransitionTime")) for c in st.get("conditions") or []
                                      if c.get("type") in ("DisruptionTarget", "Ready", "ContainersReady")]
    return max((e for e in ends if e), default=None) or C.ts(st.get("startTime"))


class Tracker:
    """Remembers each container's restart count, so a re-list or a duplicate event never makes a second dossier."""

    def __init__(self) -> None:
        self.seen: dict[tuple[str, str, str], tuple[int, float | None]] = {}
        self.failed: set[tuple[str, str]] = set()

    def deaths(self, pod: dict, *, first_sight_window: float = FIRST_SIGHT, now: float | None = None) -> list[dict]:
        """New deaths in this pod since it was last seen. A pod seen for the first time contributes only a death that happened
        in the last few minutes (its logs are still there to capture), or since the cluster was last watched."""
        now = now or time.time()
        meta, st, spec = pod.get("metadata") or {}, pod.get("status") or {}, pod.get("spec") or {}
        ns, name = meta.get("namespace", ""), meta.get("name", "")
        specs = {c.get("name"): c for k in ("initContainers", "containers") for c in spec.get(k) or []}
        statuses = [c for k in ("initContainerStatuses", "containerStatuses") for c in st.get(k) or []]
        known = (ns, name) in self.failed or any((ns, name, c.get("name", "")) in self.seen for c in statuses)

        def one(c: dict, end: dict, finished: float, **more) -> dict:
            sc = specs.get(c.get("name"), {})
            return {"namespace": ns, "pod": name, "container": c.get("name", ""), "reason": end.get("reason") or "Error",
                    "exit_code": end.get("exitCode"), "restart_count": c.get("restartCount") or 0, "started": C.ts(end.get("startedAt")),
                    "finished": finished, "message": end.get("message") or "", "image": sc.get("image") or c.get("image"),
                    "resources": sc.get("resources") or {}, "env_names": env_names(sc), "node": spec.get("nodeName"), "owned_by": meta,
                    "alone": len(specs) == 1, **more}

        out = []
        for c in statuses:
            key = (ns, name, c.get("name", ""))
            restarts = c.get("restartCount") or 0
            last = (c.get("lastState") or {}).get("terminated") or {}
            finished = C.ts(last.get("finishedAt"))
            prev = self.seen.get(key)
            self.seen[key] = (restarts, finished)
            if not last or finished is None:
                continue
            if prev is None:
                if now - finished > first_sight_window:
                    continue
            elif restarts <= prev[0] and finished == prev[1]:
                continue
            out.append(one(c, last, finished, missed=max(0, restarts - prev[0] - 1) if prev else 0, new_here=prev is None))
        if (st.get("reason") == "Evicted" or st.get("phase") == "Failed") and (ns, name) not in self.failed:
            self.failed.add((ns, name))
            at = _ended_at(st) or now
            if known or now - at <= first_sight_window:  # a container that is not started again: its logs are the current ones
                ends = [(c, t) for c in statuses if (t := (c.get("state") or {}).get("terminated") or {}) and t.get("exitCode")]
                out += [one(c, t, C.ts(t.get("finishedAt")) or at, current=True) for c, t in ends] or [
                    {"namespace": ns, "pod": name, "container": "", "reason": st.get("reason") or "Failed", "restart_count": 0,
                     "finished": at, "message": st.get("message") or "", "node": spec.get("nodeName"), "owned_by": meta}]
        return out

    def forget(self, pod: dict) -> None:
        meta = pod.get("metadata") or {}
        ns, name = meta.get("namespace", ""), meta.get("name", "")
        for key in [k for k in self.seen if k[:2] == (ns, name)]:
            self.seen.pop(key, None)
        self.failed.discard((ns, name))

    def keep_only(self, there: set[tuple[str, str]], namespace: str | None = None) -> None:
        """After everything was read anew: what is gone is forgotten, or a cluster that makes pods all day fills the memory."""
        def gone(ns: str, name: str) -> bool:
            return (ns, name) not in there and namespace in (None, ns)
        self.seen = {k: v for k, v in self.seen.items() if not gone(*k[:2])}
        self.failed = {k for k in self.failed if not gone(*k)}


_RUN = re.compile(r"[\w.-]{160,}")  # an encoded file, a hex dump, a line of dashes: nobody reads it, and a token could sit in it


def masked(text: str, most: int) -> str:
    """Text without credentials, cut to ``most`` signs. Masked before it is cut, because half a token is no longer recognised as one."""
    from backend.harness.masking import mask_text

    return mask_text(_RUN.sub("[…]", (text or "")[:most + 400]), random=False)[:most]


def archived_event(e: dict) -> dict | None:
    if e.get("type") != "Warning":
        return None
    meta, obj = e.get("metadata") or {}, e.get("involvedObject") or {}
    return {"uid": meta.get("uid") or f"{meta.get('namespace')}/{meta.get('name')}",
            "namespace": obj.get("namespace") or meta.get("namespace"), "kind": obj.get("kind"),
            "name": obj.get("name"), "reason": e.get("reason"), "message": masked(e.get("message") or "", 500), "count": e.get("count") or 1,
            "first": C.ts(e.get("firstTimestamp")) or C.ts(e.get("eventTime")),
            "last": C.ts(e.get("lastTimestamp")) or C.ts((e.get("series") or {}).get("lastObservedTime")) or C.ts(e.get("eventTime"))
            or time.time()}


def clean_logs(raw: str) -> list[str]:
    from backend.harness.masking import mask_text
    from backend.harness.model import sanitize_log_lines

    lines = [_RUN.sub("[…]", x[:700]) for x in (raw or "").splitlines()[-LOG_LINES:]]
    return sanitize_log_lines(mask_text("\n".join(lines), random=False).splitlines(), max_lines=LOG_LINES, max_len=300)


# ── the recorder ─────────────────────────────────────────────────────────────

class _Feed:
    """One watch: what it reads, how far it has come, and when it last heard anything."""

    def __init__(self, what: str, ns: str | None, heard: float | None = None) -> None:
        self.what, self.ns, self.rv = what, ns, None
        self.heard = heard  # the last sign of life
        self.problem, self.began = "", 0.0  # what is wrong, and since when
        self.pause = 1.0  # seconds until it is opened again after a failure, more each time until it works
        self.was = ""  # the last problem, after it is over
        self.uses: object = None  # the clients it asked with
        self.renewed = False  # whether it has just been given new ones


class Recorder:
    """Watches pods and warning events and turns deaths into dossiers. Clients are duck-typed (tests pass fakes). ``fresh`` makes
    new clients, for when a login has ended."""

    def __init__(self, core, apps, store: Store, namespaces: list[str] | None,
                 on_death: Callable[[dict], None] | None = None, stream: Callable | None = None, *, fresh: Callable | None = None,
                 on_gap: Callable[[float, float, str, int], None] | None = None, cluster: str = "", known: list[str] | None = None) -> None:
        self.core, self.apps, self.store = core, apps, store
        self.namespaces = namespaces  # None = every namespace, those that are made later as well (minus system ones)
        self.known = known or []  # the namespaces there are now: watched one by one when the account may not watch them all at once
        self.on_death = on_death or (lambda d: None)
        self.on_gap = on_gap or (lambda since, until, why, deaths: None)
        self.fresh, self.cluster = fresh, cluster
        self.tracker = Tracker()
        self.captured = 0
        self.last: dict | None = None
        self.stop = threading.Event()
        self.slept_at = 0.0  # when this computer last woke up
        self.include_system = False
        self.run, self.since = uuid.uuid4().hex[:8], time.time()  # of the time watched without a break
        self.notes: list[str] = []
        self.unsaved: "collections.deque[dict]" = collections.deque(maxlen=1000)
        self.full = ""  # why nothing can be written
        self._stream = stream  # a function (list_fn, **kw) -> iterable of watch events; default kubernetes.watch
        # pods before events: a death must not wait behind ten thousand warnings. Full: the watches wait, nothing is dropped
        self._q: "dict[str, queue.Queue[tuple[_Feed, dict]]]" = {what: queue.Queue(maxsize=20_000) for what in ("pod", "event")}
        self._events: list[dict] = []
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="dossier")
        self._feeds: list[_Feed] = []
        self._found, self._busy, self._retry = 0, 0, 0.0
        self._gap: tuple[float, float, str, float] | None = None
        self._lock, self._login, self._said_odd = threading.Lock(), threading.Lock(), set()

    @property
    def problem(self) -> str:
        """Why the cluster can't be seen now; empty when it can."""
        return next((f.problem for f in self._feeds if f.what == "pod" and f.problem), "")

    @property
    def blind_since(self) -> float | None:
        return min((f.began for f in self._feeds if f.what == "pod" and f.problem), default=None)

    # where to look
    def _wanted(self, ns: str) -> bool:
        if self.namespaces is not None:
            return ns in self.namespaces
        return self.include_system or not C.is_system(ns)

    def _list(self, feed: _Feed) -> tuple[Callable, dict]:
        """Asked for each time: after a new login the clients are others."""
        name = "pod" if feed.what == "pod" else "event"
        kw = {"field_selector": "type=Warning"} if feed.what == "event" else {}
        feed.uses = self.core
        if feed.ns:
            return getattr(self.core, f"list_namespaced_{name}"), {"namespace": feed.ns, **kw}
        return getattr(self.core, f"list_{name}_for_all_namespaces"), kw

    # capturing a dossier
    def capture(self, d: dict) -> dict:
        from backend.harness.executors import _api_dict

        ns, pod, meta = d["namespace"], d["pod"], d.pop("owned_by", None) or {}
        d["cluster"] = self.cluster
        if d.get("container"):
            try:
                d["logs"] = clean_logs(self.core.read_namespaced_pod_log(pod, ns, container=d["container"], tail_lines=LOG_LINES,
                                                                         previous=not d.get("current")))
            except Exception:  # noqa: BLE001 - the pod may be gone already; the rest of the dossier still helps
                d["logs"] = []
        try:
            evs = _api_dict(self.core.list_namespaced_event(ns, field_selector=f"involvedObject.name={pod}")).get("items") or []
            d["events"] = [masked(f"{e.get('reason')}: {e.get('message') or ''}", 260) for e in evs[-15:]]
        except Exception:  # noqa: BLE001
            d["events"] = []
        try:
            p = {"metadata": meta} if meta else _api_dict(self.core.read_namespaced_pod(pod, ns))
            kind, name = C.owner_of(p, {})
            refs = (p.get("metadata") or {}).get("ownerReferences") or []
            rs_name = next((r.get("name") for r in refs if r.get("kind") == "ReplicaSet"), None)
            if rs_name and self.apps is not None:
                rs = _api_dict(self.apps.read_namespaced_replica_set(rs_name, ns))
                rmeta = rs.get("metadata") or {}
                d["revision"] = (rmeta.get("annotations") or {}).get("deployment.kubernetes.io/revision")
                created = C.ts(rmeta.get("creationTimestamp"))
                if created and d.get("finished"):
                    d["since_rollout"] = d["finished"] - created
                dep = next((r.get("name") for r in rmeta.get("ownerReferences") or [] if r.get("kind") == "Deployment"), None)
                if dep:
                    kind, name = "Deployment", dep
            d.setdefault("kind", kind)
            d.setdefault("workload", name)
        except Exception:  # noqa: BLE001
            d.setdefault("kind", "Deployment")
            d.setdefault("workload", C.workload_of_pod_name(pod))
        d["message"] = masked(d.get("message") or "", 500)
        return d

    def _record(self, d: dict) -> None:
        try:
            self._keep(self.capture(d))
        except Exception as exc:  # noqa: BLE001 - one odd death never ends the recorder
            self._odd(exc, f"the death of {d.get('namespace')}/{d.get('pod')}")
        finally:
            with self._lock:
                self._busy -= 1

    def _odd(self, exc: BaseException, what: str) -> None:
        """Something that can't be read, said once for each kind of error."""
        if (kind := f"{type(exc).__name__}: {str(exc)[:100]}") not in self._said_odd and len(self._said_odd) < 20:
            self._said_odd.add(kind)
            self.notes.append(f"{what} could not be read ({kind}). Recording goes on.")

    def _keep(self, d: dict) -> None:
        try:
            if d.get("new_here") and (known := self.store.last_count(d)) is not None:
                d["missed"] = max(0, d["restart_count"] - known - 1)
            if not (self.store.add_death(d) or self.store.just_recorded(d)):
                return  # recorded by an earlier run: known already, and no news
        except (sqlite3.Error, OSError) as exc:
            self._cannot_write(exc)
            self.unsaved.append(d)
        with self._lock:
            self.captured += 1
        self.last = d
        self.on_death(d)

    def _cannot_write(self, exc: BaseException) -> None:
        said = str(exc)
        self.full = ("the disk is full" if "full" in said or getattr(exc, "errno", None) == 28 else f"the record can't be written ({said[:80]})")
        self._retry = time.monotonic() + 10

    def write(self, what: Callable[[], object]) -> None:
        """Something for the store that must not end the recorder when the disk is full or the file is locked."""
        try:
            what()
        except (sqlite3.Error, OSError) as exc:
            self._cannot_write(exc)

    def _write_again(self) -> None:
        if self.full and time.monotonic() >= self._retry:
            try:
                while self.unsaved:
                    self.store.add_death(self.unsaved[0])
                    self.unsaved.popleft()
                self.store.set_meta("written", time.time())
                self.full = ""
            except (sqlite3.Error, OSError) as exc:
                self._cannot_write(exc)

    def handle_pod(self, kind: str, pod: dict, since: float | None = None) -> int:
        """``since``: until when the cluster was last seen, when it is read anew. Returns how many deaths that were."""
        meta = pod.get("metadata") or {}
        if not self._wanted(meta.get("namespace", "")):
            return 0
        if kind == "DELETED":
            self.tracker.forget(pod)
            return 0
        window = max(FIRST_SIGHT, time.time() - since + 60) if since else FIRST_SIGHT
        found = self.tracker.deaths(pod, first_sight_window=window)
        if any(k.startswith("sniffdog.io/") and k.endswith("arm") for k in meta.get("labels") or {}):
            return 0  # a copy that Sniffdog made to test a change: how it ends is the test's business
        for d in found:
            with self._lock:
                self._busy += 1
            self._pool.submit(self._record, d)
        return len(found)

    def handle_event(self, e: dict) -> None:
        a = archived_event(e)
        if a and self._wanted(a.get("namespace") or ""):
            self._events.append({**a, "cluster": self.cluster})

    # the watches
    def _put(self, feed: _Feed, item: dict) -> None:
        while not self.stop.is_set():
            try:
                return self._q[feed.what].put((feed, item), timeout=1)
            except queue.Full:
                continue

    def _catch_up(self, feed: _Feed) -> None:
        """Read everything there is, in pages, and go on from there."""
        from backend.harness.executors import _api_dict

        list_fn, kw = self._list(feed)
        since, token, there = feed.heard, None, set()
        while True:
            page = _api_dict(list_fn(limit=500, **({"_continue": token} if token else {}), **kw))
            meta = page.get("metadata") or {}
            for item in page.get("items") or []:
                m = item.get("metadata") or {}
                there.add((m.get("namespace", ""), m.get("name", "")))
                self._put(feed, {"type": "LISTED", "object": item, "since": since})
            token = meta.get("continue")
            if not token or self.stop.is_set():
                break
        self._put(feed, {"type": "END", "there": there, "since": since, "at": time.time()})
        feed.rv, feed.heard = meta.get("resourceVersion"), time.time()

    def _watch(self, feed: _Feed) -> None:
        """One watch, resumed where it was, read anew on 410 Gone, opened again with more and more patience."""
        from backend.harness.executors import _api_dict

        while not self.stop.is_set():
            try:
                if feed.rv is None:
                    self._catch_up(feed)
                    self._fine(feed)
                list_fn, kw = self._list(feed)
                for ev in (self._stream or _kube_stream)(list_fn, resource_version=feed.rv, timeout_seconds=240, allow_watch_bookmarks=True,
                                                         _request_timeout=(5, SILENCE), **kw):
                    if self.stop.is_set():
                        return
                    if ev.get("type") == "OPEN":
                        self._fine(feed)
                        continue
                    obj = ev.get("object")
                    obj = _api_dict(obj) if obj is not None and not isinstance(obj, dict) else (obj or {})
                    if ev.get("type") == "ERROR":
                        raise _Said(obj.get("code") or 0, obj.get("message") or "the watch ended")
                    feed.rv, feed.heard = (obj.get("metadata") or {}).get("resourceVersion") or feed.rv, time.time()
                    self._fine(feed)
                    if ev.get("type") != "BOOKMARK":
                        self._put(feed, {"type": ev.get("type"), "object": obj})
                self._fine(feed)
                self.stop.wait(0.05)
            except Exception as exc:  # noqa: BLE001 - keep recording: wait a little and open it again
                if getattr(exc, "status", None) == 410:  # what happened meanwhile is no longer told: read everything anew
                    feed.rv = None
                    continue
                if "timed out" in str(exc).lower() and feed.rv is not None and self._there(feed):
                    continue  # nothing happened, and no bookmark came: a quiet cluster behind a server that sends none
                if getattr(exc, "status", None) == 403 and feed.ns is None and self.known:
                    return self._one_by_one(feed)
                if (refused := getattr(exc, "status", None) == 401) and not feed.renewed and self._log_in_again(feed):
                    feed.renewed = True
                    continue  # a login that ends every hour is no news
                self._trouble(feed, exc)
                self.stop.wait(feed.pause * random.uniform(0.7, 1.3))
                feed.pause = min(30.0, feed.pause * 2)
                if refused or feed.pause >= 8:
                    self._log_in_again(feed)

    def _one_by_one(self, feed: _Feed) -> None:
        if feed.what == "pod":
            self.namespaces = self.known[:40]
            self.notes.append(f"This account may not watch the whole cluster, so {len(self.namespaces)} namespaces are watched one by one. "
                              "One that is made later is not among them.")
        with self._lock:
            self._feeds.remove(feed)
            more = [_Feed(feed.what, ns, feed.heard) for ns in self.known[:40]]
            self._feeds += more
        self._open(more)

    def _open(self, feeds: list[_Feed]) -> list[threading.Thread]:
        threads = [threading.Thread(target=self._watch, args=(f,), daemon=True, name=f"watch-{f.what}") for f in feeds]
        for t in threads:
            t.start()
        return threads

    def _there(self, feed: _Feed) -> bool:
        list_fn, kw = self._list(feed)
        try:
            list_fn(limit=1, **kw)
        except Exception:  # noqa: BLE001 - the next turn says what is wrong
            return False
        feed.heard = time.time()
        return True

    def _fine(self, feed: _Feed) -> None:
        feed.renewed, feed.pause = False, 1.0
        if feed.problem:
            from backend.harness import kube

            kube.note_up()
            feed.problem, feed.was = "", feed.problem

    def _trouble(self, feed: _Feed, exc: BaseException) -> None:
        from backend.harness import kube

        said = kube.note_down(exc, kube.current_context())[0]
        if feed.what == "event" and getattr(exc, "status", None) == 403:
            if not feed.problem:
                self.notes.append("This account may not read events here, so deaths are recorded without the cluster's warnings.")
            self.stop.wait(600)
        if not feed.problem:
            feed.began = time.time()
        feed.problem = said

    def _log_in_again(self, feed: _Feed) -> bool:
        """New clients from the kubeconfig as it is now, for all watches; False when that did not work. Nobody is asked for anything:
        a browser must not open at night."""
        if self.fresh is None:
            return False
        from backend.harness import login

        with self._login:
            if feed.uses is not self.core:
                return True  # another watch has done it meanwhile
            try:
                with login.nobody_asked(20.0):
                    made = self.fresh()
                self.core, self.apps = made.core, made.apps
                return True
            except Exception as exc:  # noqa: BLE001 - tried again; the person reads what the login says
                self._trouble(feed, exc)
                return False

    def start(self) -> list[threading.Thread]:
        """One pair of watches for all namespaces, or a pair for each when only a few are wanted (an account may be let into those alone)."""
        try:
            before = self.store.last_watched(self.cluster)
        except sqlite3.Error:
            before = None
        before = before if before and time.time() - before < 86400 else None
        few = self.namespaces if self.namespaces and len(self.namespaces) <= 10 else [None]
        self._feeds = [_Feed(what, ns, before if what == "pod" else None) for ns in few for what in ("pod", "event")]
        return self._open(list(self._feeds))

    def _caught_up(self, feed: _Feed, ev: dict) -> None:
        self.tracker.keep_only(ev["there"], feed.ns)
        since, now = ev["since"], ev["at"]
        if since is not None and now - since >= 60:
            before = self._gap or (since, now, feed.was, 0.0)
            self._gap = (min(before[0], since), max(before[1], now), before[2] or feed.was, time.monotonic() + 5)
        elif not self._gap:
            self._found = 0

    def _say_gap(self) -> None:
        """Once, however many watches it cut off: a second after the last came back, or a few seconds while another still cannot see the
        cluster. That second, because a watch is fine again a moment before it has handed over what it missed."""
        if not self._gap or self._q["pod"].qsize() or time.monotonic() < self._gap[3] - (0 if self.problem else 4):
            return
        (since, now, was, _), self._gap = self._gap, None
        deaths, self._found = self._found, 0  # those that were read, not those that were told
        first = since < self.since and not was  # it was not running
        slept = self.slept_at > since
        why = "" if first else "this computer was asleep" if slept else was or "the connection was lost"
        if not first:
            self.run, self.since = uuid.uuid4().hex[:8], now  # the record of when somebody watched has a hole here
        self.on_gap(since, now, why, deaths)

    def pump(self, timeout: float = 0.5, most: int = 5000) -> int:
        """Handle what the watches delivered; returns how many items were handled. Never longer than about two seconds, so that
        whoever calls it can do something else in between."""
        n, until = 0, time.monotonic() + max(AT_ONCE, timeout)
        while n < most and (n == 0 or time.monotonic() < until):
            try:
                feed, ev = self._q["pod"].get(timeout=timeout) if n == 0 and self._q["event"].empty() else self._q["pod"].get_nowait()
            except queue.Empty:
                try:
                    feed, ev = self._q["event"].get_nowait()
                except queue.Empty:
                    break
            n += 1
            try:
                if ev["type"] == "END":
                    if feed.what == "pod":
                        self._caught_up(feed, ev)
                elif feed.what == "pod":
                    deaths = self.handle_pod(ev["type"], ev["object"], ev.get("since"))
                    self._found += deaths if ev["type"] == "LISTED" else 0
                elif ev["type"] != "DELETED":
                    self.handle_event(ev["object"])
            except Exception as exc:  # noqa: BLE001 - one bad object never stops the recorder
                self._odd(exc, f"a {feed.what} from the cluster")
        if self._events:
            batch, self._events = self._events[-10_000:], []
            if not self.full:
                self.write(lambda: self.store.add_events(batch))
        self._write_again()
        self._say_gap()
        return n

    def settle(self, patience: float = 10.0) -> bool:
        """Wait until the dossiers that were begun are finished."""
        until = time.monotonic() + patience
        while self._busy and time.monotonic() < until:
            time.sleep(0.01)
        return not self._busy

    def beat(self, scope: str = "") -> None:
        """Somebody is watching, now: for the brief, and for `doctor`."""
        def down() -> None:
            now = time.time()
            if not self.problem and not self._gap:  # while a gap waits to be told, this run ends where the gap began
                self.store.watching(self.run, self.since, now, self.cluster, scope)
            self.store.set_meta("heartbeat", now)
            self.store.set_meta("scope", scope)
        self.write(down)

    def close(self) -> None:
        """What was told already is still written down, for a few seconds at most."""
        self.stop.set()
        until = time.monotonic() + 5
        while time.monotonic() < until and not self._q["pod"].empty():
            self.pump(0.01)
        self.settle(5)
        self._pool.shutdown(wait=False, cancel_futures=True)
        self._write_again()


class _Said(Exception):
    """An error that came through the watch itself."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status, self.reason = status, reason


def _kube_stream(list_fn, **kw):
    """The events of a watch as plain data. The client library's own reader makes an object of its own out of each, and one field it
    does not expect empty would end the watch at the same place every time."""
    from kubernetes.watch.watch import iter_resp_lines

    answer = list_fn(watch=True, _preload_content=False, **kw)
    try:
        if not 200 <= answer.status <= 299:
            raise _Said(answer.status, answer.reason or f"answered {answer.status}")
        yield {"type": "OPEN"}
        for line in iter_resp_lines(answer):
            if line and line.strip():
                yield json.loads(line)
    finally:
        answer.close()
        answer.release_conn()


def heartbeat(store: Store, scope: str) -> None:
    store.set_meta("heartbeat", time.time())
    store.set_meta("scope", scope)


def scope_words(namespaces: list[str] | None, include_system: bool) -> str:
    if namespaces:
        return ", ".join(namespaces)
    return "every namespace" + ("" if include_system else " except system ones")

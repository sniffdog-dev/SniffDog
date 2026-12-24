"""A pretend cluster that can be watched, for whatever stays open for days: every change is an event with a revision, old
revisions are forgotten, connections end, and one can go dead without a word.

    with Watched() as cluster:
        cluster.workload("shop", "checkout")
        cluster.dies("shop", "checkout", "OOMKilled", logs="last words")
        cluster.restart(seconds=2)      # the API server is away for a while
        cluster.compact()               # what happened before is only in the objects, not in the feed any more
        cluster.mute = True             # connections stay open and nothing comes through them
"""

from __future__ import annotations

import copy
import json
import threading
import time
import urllib.parse

from .pretend import KINDS, PATH, Pretend, _field, _Handler, _matches, _status, iso


class Watched(Pretend):
    def __init__(self, **kw) -> None:
        self.feed: list[tuple[int, str, str, dict]] = []  # (revision, plural, type, object)
        self.oldest, self.news = 0, threading.Condition()
        self.away, self.mute, self.watches, self.lists, self.bookmarks = False, False, 0, 0, 10.0
        self.tokens: set[str] | None = None  # who may come in; None: everybody
        self.runs_jobs = lambda job: not job["metadata"]["name"].endswith("-now")  # which jobs run, and end well
        self.longest = 3600.0  # seconds after which the server ends a watch, whatever was asked for
        super().__init__(**kw)
        self.server.RequestHandlerClass = _Watching

    # ── what happens ──

    def _tell(self, plural: str, kind: str, obj: dict) -> None:
        with self.news:
            self.feed.append((int(obj["metadata"]["resourceVersion"]), plural, kind, copy.deepcopy(obj)))
            self.news.notify_all()

    def add(self, version: str, plural: str, obj: dict) -> dict:
        with self.lock:
            meta = obj.get("metadata") or {}
            before = self.objects.get((version, plural), {}).get((meta.get("namespace") or ("default" if KINDS[version][plural][1] else ""),
                                                                  meta.get("name")))
            if plural == "deployments" and before and before["spec"]["template"] != obj["spec"]["template"]:  # what its controller does
                notes = meta.setdefault("annotations", {})
                notes["deployment.kubernetes.io/revision"] = str(int(notes.get("deployment.kubernetes.io/revision") or 1) + 1)
                obj["status"] = {**(obj.get("status") or {}), "observedGeneration": meta.get("generation") or 1}
            made = super().add(version, plural, obj)
            self._tell(plural, "MODIFIED" if before else "ADDED", made)
            if plural == "jobs" and self.runs_jobs(made) and not (made.get("status") or {}).get("succeeded") and made["spec"].get("parallelism") != 0:
                threading.Timer(0.05, lambda: self.add(version, plural, {**made, "status": {"succeeded": 1, "conditions": [
                    {"type": "Complete", "status": "True"}]}})).start()
            return made

    def remove(self, plural: str, ns: str, name: str, version: str = "v1") -> None:
        with self.lock:
            obj = self.objects.get((version, plural), {}).pop((ns, name), None)
            if obj is None:
                return
            self._made += 1
            obj = {**obj, "metadata": {**obj["metadata"], "resourceVersion": str(1000 + self._made)}}
            self._lists.clear()
            self._tell(plural, "DELETED", obj)

    def pods_of(self, ns: str, name: str) -> list[dict]:
        return [p for (space, _), p in self.objects.get(("v1", "pods"), {}).items()
                if space == ns and (p["metadata"].get("labels") or {}).get("app") == name]

    def dies(self, ns: str, name: str, reason: str = "Error", *, code: int = 0, logs: str | None = None, ago: float = 0.0, pod: int = 0,
             init: str = "", message: str = "") -> dict:
        """A container of the workload ends and is started again. Returns the pod."""
        with self.lock:
            p = copy.deepcopy(self.pods_of(ns, name)[pod])
            st = p["status"]
            if init and not st.get("initContainerStatuses"):
                st["initContainerStatuses"] = [{"name": init, "restartCount": 0, "ready": False, "state": {}, "lastState": {}}]
                p["spec"]["initContainers"] = [{"name": init, "image": f"{init}:1"}]
            c = (st["initContainerStatuses"] if init else st["containerStatuses"])[0]
            c["restartCount"] = (c.get("restartCount") or 0) + 1
            ended = {"reason": reason, "exitCode": code or (137 if reason == "OOMKilled" else 1), "startedAt": self.iso(ago + 60),
                     "finishedAt": self.iso(ago), **({"message": message} if message else {})}
            c["lastState"], c["state"] = {"terminated": ended}, {"running": {"startedAt": self.iso(ago)}}
            if logs is not None:
                self.logs[f"{ns}/{p['metadata']['name']}"] = logs
            return self.add("v1", "pods", p)

    def iso(self, ago: float = 0.0) -> str:
        return iso(ago)

    def warning(self, ns: str, name: str, reason: str, message: str, *, count: int = 1, uid: str = "", kind: str = "Pod") -> dict:
        return self.add("v1", "events", {"metadata": {"name": uid or f"{name}.{self._made}", "namespace": ns}, "type": "Warning",
                                         "reason": reason, "message": message, "count": count, "firstTimestamp": self.iso(60),
                                         "lastTimestamp": self.iso(), "involvedObject": {"kind": kind, "namespace": ns, "name": name}})

    # ── its moods ──

    def compact(self) -> None:
        """What happened until now is no longer in the feed: who asks for it hears 410 Gone."""
        with self.news:
            self.oldest = 1000 + self._made
            self.feed.clear()
            self.news.notify_all()

    def hang_up(self) -> None:
        """Every open watch ends in the middle."""
        with self.news:
            self._hung = getattr(self, "_hung", 0) + 1
            self.news.notify_all()

    def restart(self, seconds: float = 1.0) -> None:
        self.away = True
        self.hang_up()
        time.sleep(seconds)
        self.away = False


class _Watching(_Handler):
    def _handle(self) -> None:
        c: Watched = self.server.cluster  # type: ignore[assignment]
        if c.away:
            self.close_connection = True
            return self.connection.close()
        token = self.headers.get("Authorization", "").removeprefix("Bearer ")
        if c.tokens is not None and token not in c.tokens:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            c.asked.append((self.command, self.path))
            return self._send(401, _status(401, "Unauthorized", "Unauthorized"))
        url = urllib.parse.urlsplit(self.path)
        params = dict(urllib.parse.parse_qsl(url.query, keep_blank_values=True))
        m = PATH.match(url.path)
        if self.command == "GET" and m and not m["name"] and params.get("watch", "").lower() in ("true", "1"):
            return self._watch(c, m, params)
        if self.command == "GET" and m and not m["name"] and m["plural"] in ("pods", "events"):
            c.lists += 1
        super()._handle()

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _handle

    def _watch(self, c: Watched, m, params: dict) -> None:
        c.asked.append(("WATCH", self.path))
        answer = c.fault("WATCH", self.path) if c.fault else None
        if answer in ("hang", "cut"):
            if answer == "hang":
                c._closed.wait(600)
            self.close_connection = True
            return self.connection.close()
        if answer:
            return self._send(*answer)
        group, ns, plural = m["group"] or "", m["ns"] or "", m["plural"]
        if not c.may("watch", group, plural, ns):
            return self._send(403, _status(403, "Forbidden", f'{plural} is forbidden: User "dev" cannot watch resource "{plural}"'))
        c.watches += 1
        at = int(params.get("resourceVersion") or 0)
        ends = time.time() + min(float(params.get("timeoutSeconds") or 1800), c.longest)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        hung, marked = getattr(c, "_hung", 0), time.time()

        def say(kind: str, obj: dict) -> None:
            raw = json.dumps({"type": kind, "object": obj}).encode() + b"\n"
            self.wfile.write(f"{len(raw):x}\r\n".encode() + raw + b"\r\n")
            self.wfile.flush()

        try:
            while not c._closed.is_set():
                with c.news:
                    told = 1000 + c._made  # all of it is in ``rows``: a bookmark may name nothing that was not sent
                    if at < c.oldest and at:
                        gone, rows = True, []
                    else:
                        gone, rows = False, [r for r in c.feed if r[0] > at]
                        if not rows:
                            c.news.wait(min(0.25, max(0.0, ends - time.time())))
                if c.mute:  # the connection is open, and nothing comes through it any more
                    c._closed.wait(0.1)
                    continue
                if gone:
                    say("ERROR", _status(410, "Expired", f"too old resource version: {at} ({c.oldest})"))
                    break
                for rev, what, kind, obj in rows:
                    at = max(at, rev)
                    if what != plural or ns and obj["metadata"].get("namespace") != ns:
                        continue
                    if params.get("labelSelector") and not _matches(obj["metadata"].get("labels") or {}, params["labelSelector"]):
                        continue
                    if any(str(_field(obj, k)) != v.lstrip("=") for k, _, v in (p.partition("=") for p in filter(None, params.get(
                            "fieldSelector", "").split(",")))):
                        continue
                    say(kind, obj)
                if params.get("allowWatchBookmarks", "").lower() == "true" and time.time() - marked > c.bookmarks:
                    marked = time.time()
                    say("BOOKMARK", {"kind": "Pod", "apiVersion": "v1", "metadata": {"resourceVersion": str(max(at, told))}})
                if getattr(c, "_hung", 0) != hung or c.away:
                    self.close_connection = True
                    return self.connection.close()
                if time.time() >= ends:
                    break
            self.wfile.write(b"0\r\n\r\n")
        except OSError:
            pass
        self.close_connection = True

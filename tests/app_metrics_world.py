"""What apps, meshes and tools say about the requests of their pods, as test data; and a real Prometheus to put it into.

``tests/app_metrics`` holds what twenty real apps wrote on their own metrics pages (December 2026), each built with one of the
common libraries and sent the same 400 requests: a bad one, where 80 failed and the slowest took 400 ms, and a good one, where 8
failed and the slowest took 60 ms. Only lines about other things were left out. What could not be run is written here after its
documentation, for the same requests."""

from __future__ import annotations

import http.client
import os
import pathlib
import random
import re
import shutil
import struct
import subprocess
import time

from backend.harness import families

HERE = pathlib.Path(__file__).parent / "app_metrics"
_LINE = re.compile(r"^([a-zA-Z_:][\w:]*)(?:\{(.*)\})?\s+(\S+)$")
_LABEL = re.compile(r'([a-zA-Z_]\w*)="((?:[^"\\]|\\.)*)"')
KINDS = ("bad", "good")


def parse(text: str) -> list[tuple[str, dict, float]]:
    """The series of a metrics page: (name, labels, value)."""
    found = (_LINE.match(line.strip()) for line in text.splitlines() if not line.startswith("#"))
    return [(m[1], dict(_LABEL.findall(m[2] or "")), float(m[3].replace("+Inf", "inf"))) for m in found if m]


def requests(kind: str) -> tuple[list[int], int]:
    """(how many milliseconds each of the 400 requests took, how many of them failed)."""
    r, slow = random.Random(7), 400 if kind == "bad" else 60
    took = [slow if i % 100 >= 96 or i % 100 < 1 else r.choice((3, 5, 8, 12)) for i in range(400)]
    r.shuffle(took)
    return took, 80 if kind == "bad" else 8


# ── written after the documentation ──────────────────────────────────────────

def _labels(labels: dict) -> str:
    return "{" + ",".join(f'{k}="{v}"' for k, v in labels.items()) + "}"


def counter(name: str, labels: dict, n: float) -> list[str]:
    return [f"{name}{_labels(labels)} {n}"]


def histogram(name: str, labels: dict, values: list, bounds: tuple) -> list[str]:
    ends = [(repr(b), sum(v <= b for v in values)) for b in bounds] + [("+Inf", len(values))]
    return [*(f"{name}_bucket{_labels({**labels, 'le': end})} {n}" for end, n in ends),
            f"{name}_sum{_labels(labels)} {sum(values)}", f"{name}_count{_labels(labels)} {len(values)}"]


ISTIO = (0.5, 1, 5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 30000, 60000, 300000, 600000, 1800000, 3600000)
LINKERD = (1, 2, 3, 4, 5, 10, 20, 30, 40, 50, 100, 200, 300, 400, 500, 1000, 2000, 3000, 4000, 5000, 10000, 20000, 30000, 40000, 50000)
USUAL = (.005, .01, .025, .05, .1, .25, .5, 1, 2.5, 5, 10)
OTEL = (.005, .01, .025, .05, .075, .1, .25, .5, .75, 1, 2.5, 5, 7.5, 10)


def istio(took: list, failed: int, grpc: bool = False) -> list[str]:
    out = []
    side = {"reporter": "destination", "source_workload": "web", "destination_workload": "checkout", "request_protocol": "grpc" if grpc else "http"}
    for values, code, ended in ((took[failed:], "200", "0"), (took[:failed], "200" if grpc else "503", "14")):
        labels = {**side, "response_code": code, **({"grpc_response_status": ended} if grpc else {})}
        out += counter("istio_requests_total", labels, len(values)) + histogram("istio_request_duration_milliseconds", labels, values, ISTIO)
    away = {**side, "reporter": "source", "source_workload": "checkout", "destination_workload": "bank", "response_code": "500"}
    return out + counter("istio_requests_total", away, 900) + histogram("istio_request_duration_milliseconds", away, [9000] * 900, ISTIO)  # its own calls


def linkerd(took: list, failed: int) -> list[str]:
    out = []
    for values, code, how in ((took[failed:], "200", "success"), (took[:failed], "500", "failure")):
        labels = {"direction": "inbound", "tls": "true", "status_code": code}
        out += counter("response_total", {**labels, "classification": how}, len(values)) + histogram("response_latency_ms", labels, values, LINKERD)
    away = {"direction": "outbound", "tls": "true", "status_code": "500"}
    return out + counter("response_total", {**away, "classification": "failure"}, 700) + histogram("response_latency_ms", away, [8000] * 700, LINKERD)


def library(count: str, time_: str, status: str, codes=("200", "500"), scale=.001, bounds=USUAL, on_time=True, more=None):
    """A counter and a histogram; ``on_time``: the histogram has the status too."""
    def write(took: list, failed: int) -> list[str]:
        out, always = [], more or {}
        for values, code in ((took[failed:], codes[0]), (took[:failed], codes[1])):
            if count:
                out += counter(count, {**always, status: code}, len(values))
            if time_ and on_time:
                out += histogram(time_, {**always, status: code}, [v * scale for v in values], bounds)
        return out if on_time or not time_ else out + histogram(time_, always, [v * scale for v in took], bounds)
    return write


GRPC = {"grpc_service": "pay.Pay", "grpc_method": "Do", "grpc_type": "UNARY"}
WRITTEN = {
    "istio": istio, "istio-grpc": lambda took, failed: istio(took, failed, grpc=True), "linkerd": linkerd,
    "vertx": library("vertx_http_server_requests_total", "vertx_http_server_response_time_seconds", "code", more={"route": "/pay"}),
    "ktor": library("", "ktor_http_server_requests_seconds", "status", more={"route": "/pay", "throwable": "n/a"}),
    "rack": library("http_server_requests_total", "http_server_request_duration_seconds", "code", on_time=False, more={"path": "/pay"}),
    "rails-yabeda": library("rails_requests_total", "rails_request_duration_seconds", "status", more={"controller": "pay", "action": "show"}),
    "axum": library("axum_http_requests_total", "axum_http_requests_duration_seconds", "status", more={"endpoint": "/pay"}),
    "phoenix": library("shop_web_prom_ex_phoenix_http_requests_total", "shop_web_prom_ex_phoenix_http_request_duration_milliseconds", "status",
                       scale=1, bounds=(10, 100, 500, 1000, 5000, 10000, 30000)),
    "traefik": library("traefik_entrypoint_requests_total", "traefik_entrypoint_request_duration_seconds", "code", bounds=(.1, .3, 1.2, 5), more={"entrypoint": "web"}),
    "ingress-nginx": library("nginx_ingress_controller_requests", "nginx_ingress_controller_request_duration_seconds", "status", more={"ingress": "shop"}),
    "grpc-java": library("grpc_server_handled_total", "grpc_server_handled_latency_seconds", "grpc_code", ("OK", "UNAVAILABLE"), more=GRPC),
    "grpc-otel": library("", "rpc_server_call_duration_seconds", "rpc_status_code", ("OK", "INTERNAL"), more={"rpc_method": "pay.Pay/Do"}),
    "grpc-otel-old": library("", "rpc_server_duration_milliseconds", "rpc_grpc_status_code", ("0", "13"), scale=1,
                             bounds=(0, 5, 10, 25, 50, 75, 100, 250, 500, 750, 1000, 2500, 5000), more={"rpc_system": "grpc"}),
    "own-prefix": library("checkout_http_requests_total", "checkout_http_request_duration_seconds", "code", more={"path": "/pay"}),
    "beyla": library("", "http_server_request_duration_seconds", "http_response_status_code", bounds=OTEL, more={"service_name": "checkout"}),
    "hubble": library("hubble_http_requests_total", "hubble_http_request_duration_seconds", "status", on_time=False, more={"method": "GET", "reporter": "server"}),
}
# measured by a pod of their own, which names the pod it is about: (label of the pod, of its namespace)
FROM_OUTSIDE = {"beyla": ("k8s_pod_name", "k8s_namespace_name"), "hubble": ("destination_pod", "destination_namespace")}


def everything() -> dict[str, dict[str, list]]:
    """{family: {"bad": series, "good": series}}"""
    real = sorted({f.name.split(".")[0] for f in HERE.glob("*.txt")})
    return {**{n: {k: parse((HERE / f"{n}.{k}.txt").read_text("utf-8")) for k in KINDS} for n in real},
            **{n: {k: parse("\n".join(write(*requests(k)))) for k in KINDS} for n, write in WRITTEN.items()}}


def rows(series: list, at: int = 0) -> list[dict]:
    """What Prometheus answers to ``families.first_question`` for pods with these series."""
    asked, out = families._LABELS.split(", ")[1:], {}
    for name, labels, _ in series:
        if labels.get("le", "+Inf") == "+Inf" and re.fullmatch(families.WORDS, name) and not re.fullmatch(families.NOT_WORDS, name):
            kept = {k: labels[k] for k in asked if labels.get(k)}
            out[(name, tuple(kept.items()))] = {"metric": {"__name__": name, "at": str(at), **kept}, "value": [0, "1"]}
    return list(out.values())


# ── a real Prometheus, filled by hand ────────────────────────────────────────

STEP, BACK, AHEAD = 15, 50 * 60, 8 * 60  # it takes nothing further ahead than ten minutes, and nothing an hour older than the newest


def binary() -> str:
    return os.getenv("SNIFFDOG_PROMETHEUS_BIN") or shutil.which("prometheus") or ""


def _varint(n: int) -> bytes:
    out = b""
    while True:
        n, low = n >> 7, n & 127
        out += bytes([low | (128 if n else 0)])
        if not n:
            return out


def _field(i: int, data: bytes) -> bytes:
    return bytes([i << 3 | 2]) + _varint(len(data)) + data


class Prometheus:
    """The program itself, with an empty store that takes what it is sent (remote write: protobuf in snappy, both by hand)."""

    def __init__(self, folder: pathlib.Path, port: int) -> None:
        self.port, self.now = port, time.time()
        self.url = f"http://127.0.0.1:{port}"
        (folder / "p.yml").write_text("global: {}\n")
        self.process = subprocess.Popen([binary(), f"--config.file={folder / 'p.yml'}", f"--storage.tsdb.path={folder / 'data'}",
                                         f"--web.listen-address=127.0.0.1:{port}", "--web.enable-remote-write-receiver", "--log.level=warn"],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(120):
            try:
                if self._call("GET", "/-/ready")[0] == 200:
                    return
            except OSError:
                pass
            time.sleep(0.25)
        self.stop()
        raise RuntimeError("Prometheus did not start")

    def _call(self, method: str, path: str, body: bytes = b"", headers: dict | None = None) -> tuple[int, bytes]:
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        try:
            c.request(method, path, body, headers or {})
            r = c.getresponse()
            return r.status, r.read()
        finally:
            c.close()

    def stop(self) -> None:
        self.process.terminate()
        self.process.wait()

    def pod(self, namespace: str, pod: str, series: list, *, speed: float = 1 / 60, container: str = "app", restarted: float | None = None,
            named: tuple[str, str] | None = None, steady: list | None = None, up: bool = True, until: float | None = None, **labels: str) -> None:
        """One pod whose counters grew to ``series`` times ``speed`` every second. ``restarted``: so many seconds ago they began
        at 0 again. ``named``: it was measured from outside, and these labels say which pod it is about. ``steady``: what stays as it
        is. ``until``: the last sample is this many seconds old, as when Prometheus itself stands still."""
        once: dict[tuple, float] = {}
        for name, own, value in series:
            key = (name, tuple(sorted(own.items())))
            once[key] = once.get(key, 0.0) + value
        if named:
            where = {named[0]: pod, named[1]: namespace, "namespace": "watchers", "pod": f"watcher-{pod}"}
        else:
            where = {"namespace": namespace, "pod": pod, "container": container}
        still = [i for i, t in enumerate(self._times()) if until is None or t <= self.now - until]
        out = [self._series({"__name__": "up", **where, **labels}, [1.0] * len(still))] if up else []
        for name, own, value in steady or []:
            out.append(self._series({"__name__": name, **where, **own, **labels}, [value] * len(still)))
        for (name, own), value in once.items():
            grown = [t - self.now + BACK + 5 for t in self._times()][:len(still)]
            back = BACK + 5 - restarted if restarted else None
            out.append(self._series({"__name__": name, **{(f"exported_{k}" if k in where else k): v for k, v in own}, **where, **labels},
                                    [value * speed * (g - back if back is not None and g > back else g) for g in grown]))
        data = b"".join(out)
        packed = [_varint(len(data))]
        for i in range(0, len(data), 60000):
            part = data[i:i + 60000]
            packed += [bytes([61 << 2]) + struct.pack("<H", len(part) - 1), part]
        status, said = self._call("POST", "/api/v1/write", b"".join(packed), {
            "Content-Encoding": "snappy", "Content-Type": "application/x-protobuf", "X-Prometheus-Remote-Write-Version": "0.1.0"})
        assert status in (200, 204), said[:300]

    def _times(self) -> list[float]:
        return [self.now - BACK + i * STEP for i in range((BACK + AHEAD) // STEP + 1)]

    def _series(self, labels: dict, values: list[float]) -> bytes:
        named = b"".join(_field(1, _field(1, k.encode()) + _field(2, v.encode())) for k, v in sorted(labels.items()) if v)
        return _field(1, named + b"".join(_field(2, b"\x09" + struct.pack("<d", v) + b"\x10" + _varint(int(t * 1000)))
                                          for t, v in zip(self._times(), values)))

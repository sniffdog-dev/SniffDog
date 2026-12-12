"""Listen to production: hours of metrics as twenty seconds of sound.

An ear catches what an eye skims over: a rhythm that stumbles, a note going sour. The mapping is always the same, so it can be
learned:

    the beat        traffic: more requests, a faster pulse; no pulse, no traffic
    the note        latency: the normal level is a steady low note, and it climbs as requests slow down
    sourness        errors: a second note a hair's breadth off rubs against the first, harsher as the error rate rises
    a thud          something died

A healthy service is a calm hum over a steady beat. During a test there is a better trick: **the unchanged copy in the left ear, the
one with the fix in the right**. When a fix works, one ear goes quiet.

Nothing but arithmetic: the file is plain WAV, written on this machine and played by the system's own player.
"""

from __future__ import annotations

import math
import os
import subprocess
import sys
import time
import wave
from pathlib import Path

RATE = 22050
SECONDS = 20.0
LOW, HIGH = 196.0, 392.0  # the note: G3 when latency is normal, an octave up at four times that
SOUR_AT = 10.0  # an error rate of 10% is as sour as it gets


def _spread(values: list[float | None], n: int):
    """A series stretched over n samples, gaps held at the last known value (silence before the first)."""
    import numpy as np

    known = [(i, v) for i, v in enumerate(values) if v is not None and v == v]
    if not known:
        return np.zeros(n)
    xs = np.array([k[0] for k in known], dtype=float) / max(1, len(values) - 1) * (n - 1)
    return np.interp(np.arange(n), xs, np.array([k[1] for k in known], dtype=float))


def _median(values: list[float | None]) -> float:
    known = sorted(v for v in values if v is not None and v == v)
    return known[len(known) // 2] if known else 0.0


def voice(traffic: list, latency: list, errors: list, deaths: list[float] = (), seconds: float = SECONDS, normal: float | None = None):
    """One ear's sound, as samples in [-1, 1]. ``deaths`` are positions between 0 and 1."""
    import numpy as np

    n = int(RATE * seconds)
    t = np.arange(n) / RATE
    out = np.zeros(n)
    base = normal or _median(latency) or 1.0
    ratio = np.clip(_spread(latency, n) / base, 0.5, 4.0) if any(v is not None for v in latency) else np.ones(n)
    note = LOW * (HIGH / LOW) ** np.clip(np.log2(np.maximum(ratio, 1.0)) / 2, 0, 1)
    phase = 2 * math.pi * np.cumsum(note) / RATE
    out += 0.16 * np.sin(phase) + 0.05 * np.sin(2 * phase)
    sour = np.clip(_spread(errors, n) / SOUR_AT, 0, 1) if any(v is not None for v in errors) else np.zeros(n)
    rub = 2 * math.pi * np.cumsum(note * 1.06) / RATE
    out += sour * (0.22 * np.sin(rub) + 0.10 * np.sign(np.sin(rub * 2.01)))
    if any(v for v in traffic if v):
        level = _spread(traffic, n)
        top = np.percentile(level[level > 0], 95) if (level > 0).any() else 1.0
        speed = np.where(level > 0, 1.0 + 4.0 * np.clip(level / top, 0, 1), 0.0)  # beats a second
        beat = np.cumsum(speed) / RATE
        since = (beat - np.floor(beat)) / np.maximum(speed, 1e-6)  # seconds since the last beat
        out += np.where(speed > 0, 0.34 * np.exp(-since * 22) * np.sin(2 * math.pi * 82 * since), 0.0)
    rng = np.random.default_rng(3)
    for at in deaths:
        i = int(min(max(at, 0.0), 0.995) * n)
        m = min(n - i, int(RATE * 0.5))
        s = np.arange(m) / RATE
        out[i:i + m] += 0.6 * np.exp(-s * 7) * np.sin(2 * math.pi * (58 - 22 * s) * s) + 0.12 * np.exp(-s * 30) * rng.standard_normal(m)
    edge = np.minimum(1, np.minimum(t, seconds - t) / 0.15)
    return np.tanh(out * 1.1) * edge


def write(path: Path, left, right=None) -> Path:
    import numpy as np

    right = left if right is None else right
    both = np.stack([left, right], axis=1)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as f:
        f.setnchannels(2)
        f.setsampwidth(2)
        f.setframerate(RATE)
        f.writeframes((np.clip(both, -1, 1) * 30000).astype("<i2").tobytes())
    return path


def play(path: Path) -> bool:
    """Start playing on this machine. False when there is nothing to play it with."""
    try:
        if sys.platform == "win32":
            import winsound

            winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_ASYNC)
            return True
        import shutil

        player = next((p for p in (("afplay",) if sys.platform == "darwin" else ("paplay", "pw-play", "aplay")) if shutil.which(p)), None)
        if player is None or (sys.platform != "darwin" and not (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")
                                                                  or os.getenv("XDG_RUNTIME_DIR"))):
            return False
        subprocess.Popen([player, str(path)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception:  # noqa: BLE001 - no sound device
        return False


def _folder() -> Path:
    from . import guard_context

    return Path(guard_context.home()) / "sounds"


def _moments(values: list, errors: list, deaths: list[float], start: float, end: float, base: float) -> list[dict]:
    """What to listen for, and when: the sourest stretch, the highest note, the thuds. Seconds into the sound, and the real time."""
    out, span = [], end - start

    def add(at: float, what: str) -> None:
        out.append({"second": round(at * SECONDS, 1), "clock": time.strftime("%a %H:%M", time.localtime(start + at * span)), "what": what})

    for series, floor, word in ((errors, 1.0, "errors at {:.3g}%: the sour note"), (values, base * 1.5 if base else 1e18,
                                                                                     "latency at {:.3g} ms: the note climbs")):
        known = [(v, i) for i, v in enumerate(series) if v is not None]
        if known and max(known)[0] >= floor:
            v, i = max(known)
            add(i / max(1, len(series) - 1), word.format(v))
    groups: list[list[float]] = []
    for d in sorted(deaths):
        if groups and d - groups[-1][-1] < 0.04:
            groups[-1].append(d)
        else:
            groups.append([d])
    for g in groups[:6]:
        add(g[0], "a thud: something died" if len(g) == 1 else f"{len(g)} thuds: it keeps dying")
    return sorted(out, key=lambda m: m["second"])


def workload(namespace: str, deployment: str, hours: float = 24, aloud: bool = True) -> dict:
    """The last hours of one workload, as sound."""
    from backend.harness.prometheus import k8s_entity_id

    from . import kit, presence
    from .alibi import _series

    k, now = kit.kube(quiet=True), time.time()
    metrics = kit.metrics(k)
    if metrics is None:
        raise ValueError("there is nothing to hear: no Prometheus with the workload's history was found")
    span = max(0.25, min(float(hours), 24 * 14)) * 3600
    step = max(30.0, span / 400)
    end = now - now % step
    start = end - span
    source, entity = metrics.endpoint.source(), k8s_entity_id(namespace, deployment)
    traffic, latency, errors = (_series(metrics, source, entity, m, start, end, step)
                                for m in ("requests_per_second", "p99_latency", "error_rate"))
    if not any(v is not None for s in (traffic, latency, errors) for v in s):
        raise ValueError(f"Prometheus has no traffic, latency or error history for {namespace}/{deployment}")
    dead = [(r["at"] - start) / span for r in presence.C._rows(
        presence._blackbox(), "SELECT COALESCE(finished, recorded) AS at FROM deaths WHERE namespace=? AND workload=? AND "
                              "COALESCE(finished, recorded) BETWEEN ? AND ?", (namespace, deployment, start, end))]
    path = write(_folder() / f"{namespace}-{deployment}.wav", voice(traffic, latency, errors, dead))
    return {"playing": aloud and play(path), "file": str(path), "seconds": SECONDS, "covers": f"the last {hours:g} hours",
            "one_second_is": f"{span / SECONDS / 60:.0f} minutes", "listen_for": _moments(latency, errors, dead, start, end, _median(latency)),
            "key": {"beat": "traffic", "note": "latency (higher is slower)", "sourness": "errors", "thud": "a death"}}


def race(sid: str = "", aloud: bool = True) -> dict:
    """A test in stereo: the unchanged copy in the left ear, the one with the fix in the right."""
    from . import guard_context
    from . import race as R

    r = guard_context._read(os.path.join("races", f"{sid}.json")) if sid else R.current(linger=7 * 86400)
    points = (r or {}).get("points") or []
    if len(points) < 4:
        raise ValueError("there is no test to listen to yet: it needs a few readings of both copies")
    same, fix = [p["same"] for p in points], [p["fix"] for p in points]
    metric = r["metric"]
    if metric == "error_rate":
        left, right = voice([], [], same), voice([], [], fix)
    else:  # any other measure is the note; both ears share what "normal" is, or the difference would be lost
        normal = max(1e-9, min(_median(same), _median(fix)))
        left, right = voice([], same, [], normal=normal), voice([], fix, [], normal=normal)
    path = write(_folder() / f"{r['id']}.wav", left, right)
    what = "sourness is the error rate" if metric == "error_rate" else f"a higher note is more {metric.replace('_', ' ')}"
    return {"playing": aloud and play(path), "file": str(path), "seconds": SECONDS, "left_ear": "the copy without the fix",
            "right_ear": "the copy with the fix", "key": what, "workload": r["workload"],
            "verdict": (r.get("verdict") or {}).get("sentence") or "no verdict yet: what you hear is not the result",
            "best_with": "headphones"}

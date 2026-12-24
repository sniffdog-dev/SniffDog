"""A week of `sniffdog brief --live` in fast motion: the program itself as a process of its own, a pretend cluster and a pretend
Slack, and one clock for all of them that runs 1,200 times faster. Not part of the suite; takes about nine minutes:

    python -m tests.pretend_week            # or: python -m tests.pretend_week 2     (days)

What is made to happen: crash loops and failed jobs, roll-outs every few hours, the API server restarting, two hours without a
network, a laptop that sleeps through a night, a login that ends every hour, a node that dies, ten thousand events at once, a full
disk, a second window, and Ctrl-C with a new start. The ledger of every death is held against the store in the end.
"""

from __future__ import annotations

import json
import os
import random
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time as real
from pathlib import Path

K = 1200.0


class Fast:
    """What the programs here use of ``time``, faster."""

    def __init__(self, start: float) -> None:
        self.start = start

    def time(self) -> float:
        return self.start + (real.time() - self.start) * K

    def monotonic(self) -> float:
        return self.time() - self.start

    def sleep(self, seconds: float) -> None:
        real.sleep(max(0.0, seconds) / K)

    def __getattr__(self, name):
        return getattr(real, name)


class FastThreading:
    """``threading``, whose events are waited for in fast seconds."""

    class Event(threading.Event):
        def wait(self, timeout=None):
            return super().wait(None if timeout is None else max(0.002, timeout / K))

    def __getattr__(self, name):
        return getattr(threading, name)


def child(start: float) -> None:
    """`sniffdog brief --live` with the fast clock."""
    from sniffdog import blackbox as B
    from sniffdog import live, slack, slack_post
    from sniffdog.cli import app

    fast = Fast(start)
    for m in (B, live, slack, slack_post):
        m.time, m.threading = fast, FastThreading()
    live.NOW, live.EVERY, B.SILENCE = fast.time, 0.02, 2.0  # (what waits for the network waits in real seconds)
    live.ASLEEP, B.AT_ONCE = 900.0, K  # three quarters of a second and one second here
    if os.name == "nt":
        signal.signal(signal.SIGBREAK, signal.default_int_handler)
    full, real_add = Path(os.environ["WEEK_FULL"]), B.Store.add_death

    def add_death(self, d):  # a disk without room, by the database's own means
        pages = self.con.execute("PRAGMA page_count").fetchone()[0]
        self.con.execute(f"PRAGMA max_page_count={pages if full.exists() else 1 << 30}")
        return real_add(self, d)

    B.Store.add_death = add_death
    sys.argv = ["sniffdog", "brief", "--live", "--since", "1h"]
    app()


def main(days: float = 7) -> int:
    import psutil

    from . import pretend, pretend_days, pretend_slack
    from .pretend_slack import BOT, PretendSlack

    fast = Fast(real.time())
    for m in (pretend, pretend_days, pretend_slack):
        m.time = fast
    random.seed(7)
    slack, cluster = PretendSlack(), pretend_days.Watched()
    slack.channel("oncall")
    names = [f"svc-{i}" for i in range(60)]
    for n in names:
        cluster.workload("shop", n, replicas=2, service=False)
    home = cluster.sniffdog_home
    home.mkdir(parents=True, exist_ok=True)
    (home / "llm-keys.json").write_text(json.dumps({"slack_bot": BOT}), encoding="utf-8")
    (home / "slack.json").write_text(json.dumps({"channel": "#oncall", "approvers": []}), encoding="utf-8")
    token = home.parent / "token"
    token.write_text("t0")
    cluster.tokens = {"t0"}
    cluster.program("login", f"import json\nprint(json.dumps({{'apiVersion': 'client.authentication.k8s.io/v1', 'kind': 'ExecCredential', "
                             f"'status': {{'token': open({str(token)!r}).read()}}}}))\n")
    cluster.write_kubeconfig("config", [cluster.context(user={"exec": {
        "apiVersion": "client.authentication.k8s.io/v1", "command": "login", "interactiveMode": "Never"}})])
    full, log = home.parent / "full", open(home.parent / "live.log", "wb")
    env = cluster.env(WEEK_FULL=str(full), SNIFFDOG_SLACK_API=slack.url, PYTHONUTF8="1")

    def begin() -> subprocess.Popen:
        flags = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        return subprocess.Popen([sys.executable, "-m", "tests.pretend_week", "--child", repr(fast.start)], stdin=subprocess.DEVNULL, stdout=log,
                                stderr=log, env=env, cwd=str(pretend.ROOT), **flags)

    def end(p: subprocess.Popen) -> None:
        p.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT)
        p.wait(30)

    def itself(p: subprocess.Popen) -> psutil.Process:
        """In a virtual environment on Windows, python.exe only starts the real one."""
        real.sleep(1)
        inner = psutil.Process(p.pid).children()
        return inner[0] if inner else psutil.Process(p.pid)

    made: dict[tuple, float] = {}  # (pod, restarts) -> when
    gone: set[str] = set()
    program = begin()
    while cluster.watches < 2:
        real.sleep(0.1)
    first, second, asleep = fast.time(), None, None
    ps, memory, revisions = itself(program), [], []
    hour, said = 0.0, []

    def at(day: float, hours: float = 0.0, lasts: float = 0.0) -> bool:
        """Whether this is the moment (or the time) in the plan."""
        t = day * 24 + hours
        return t <= hour < t + (lasts or 1 / 12)

    def die(name: str, reason: str = "OOMKilled", **kw) -> None:
        p = cluster.dies("shop", name, reason, pod=random.randrange(2), logs="\n".join(f"line {i} of {name}" for i in range(200)), **kw)
        made[(p["metadata"]["name"], p["status"]["containerStatuses"][0]["restartCount"])] = fast.time()

    for tick in range(int(days * 288)):  # five minutes each
        hour = tick / 12
        if tick % 12 == 0 and hour % 24 == 0:
            memory.append(ps.memory_info().rss / 2 ** 20)
            said.append(len(slack.messages))
        if at(0, 2, 9) or at(1, 0, 20) or at(4, 0, 24) or at(6, 0, 12):
            die("svc-1")
        if at(0, 5, 3) or at(3, 10, 6) or at(5, 2, 8):
            die("svc-2", "Error")
        if tick % 288 == 37:
            die(f"svc-{10 + tick // 288}", "Error")
        for i in range(8):
            cluster.warning("shop", random.choice(names), "Unhealthy", "Readiness probe failed", uid=f"w{i}-{tick // 6}", count=tick % 6 + 1)
        if tick % 48 == 47:  # a roll-out: the old pods are gone, others are there
            for n in random.sample(names[3:], 6):
                old = cluster.pods_of("shop", n)
                for j, p in enumerate(old):
                    fresh = json.loads(json.dumps(p))
                    fresh["metadata"].update(name=f"{n}-{tick:05d}-{j}", uid=f"u{tick}-{n}-{j}")
                    fresh["status"]["containerStatuses"][0].update(restartCount=0, lastState={})
                    cluster.remove("pods", "shop", p["metadata"]["name"])
                    gone.add(p["metadata"]["name"])
                    cluster.add("v1", "pods", fresh)
        revisions.append(1000 + cluster._made)  # the server forgets what is older than a few minutes
        if len(revisions) > 2:
            with cluster.news:
                cluster.oldest = max(cluster.oldest, revisions[-3])
                cluster.feed = [r for r in cluster.feed if r[0] > cluster.oldest]
        if tick % 72 == 5:
            threading.Thread(target=cluster.restart, args=(0.15,)).start()  # the API server is restarted: three minutes
        if at(1, 8):
            cluster.mute = cluster.away = True  # two hours without a network
        if at(1, 10):
            cluster.mute = cluster.away = False
        if at(2, 22) and asleep is None:
            asleep = (fast.time(), 0.0)
            ps.suspend()
        if at(3, 7) and asleep and not asleep[1]:
            ps.resume()
            asleep = (asleep[0], fast.time())
        if (at(3, 8, 16) or at(4, 0, 24)) and tick % 12 == 0:  # the login ends every hour
            token.write_text(f"t{tick}")
            cluster.tokens = {f"t{tick}"}
            cluster.hang_up()
        if at(4, 6):  # a node dies: forty pods are elsewhere
            for n in names[20:40]:
                for j, p in enumerate(cluster.pods_of("shop", n)):
                    moved = json.loads(json.dumps(p))
                    moved["metadata"].update(name=f"{n}-moved-{j}", uid=f"m-{n}-{j}")
                    moved["spec"]["nodeName"] = "node-2"
                    cluster.remove("pods", "shop", p["metadata"]["name"])
                    cluster.add("v1", "pods", moved)
            for i in range(10_000):
                cluster.warning("shop", names[i % 60], "FailedScheduling", f"0/2 nodes are available ({i})", uid=f"n{i}")
        if at(5, 3):
            full.touch()
        if at(5, 5):
            full.unlink()
        if at(5, 12):
            second = begin()
        if at(5, 18) and second:
            end(second)
        if at(6, 4):
            end(program)
        if at(6, 5):
            program = begin()
            ps = itself(program)
        until = fast.start + (tick + 1) * 300 / K + (first - fast.start) / K
        real.sleep(max(0.0, until - real.time()))
    real.sleep(3)
    memory.append(ps.memory_info().rss / 2 ** 20)
    cpu = ps.cpu_times()
    end(program)
    log.close()
    return report(home, cluster, slack, made, gone, memory, said, days, cpu, asleep)


def report(home, cluster, slack, made, gone, memory, said, days, cpu, asleep) -> int:
    con = sqlite3.connect(home / "blackbox" / "blackbox.sqlite3")
    kept = con.execute("SELECT pod, restart_count, finished, logs IS NOT NULL FROM deaths").fetchall()
    text = (home.parent / "live.log").read_text(encoding="utf-8", errors="replace")
    keys = [(r[0], r[1]) for r in kept]
    unseen = sorted(set(made) - set(keys), key=made.get)
    told = [int(m) for m in re.findall(r"\(and (\d+) before it that nobody saw\)", text)]
    holes = re.findall(r"not watched from .*", text)
    print("\n".join(line[:190] for line in text.splitlines() if "●" not in line or "cluster" in line)[-5200:])
    messages = [m for m in slack.messages if "died" in m.text or "had deaths" in m.text]
    counted = sum(int(m) for x in messages for m in re.findall(r", (\d+) times since", x.words)) + sum(
        line.count("*") >= 2 and " at <!date" in line for x in messages for line in x.words.splitlines())
    inside = [d for d in unseen if d[0] in gone]
    print(f"""
A week of {days:g} days
  deaths            {len(made)} made, {len(kept)} kept, {len(keys) - len(set(keys))} twice, {len(set(keys) - set(made))} invented
  not kept          {len(unseen)}; {sum(told)} of them said on the screen as "nobody saw", {len(inside)} in pods that were gone when it looked again
  gaps said         {len(holes)}
  events kept       {con.execute('SELECT COUNT(*) FROM events').fetchone()[0]}
  memory            {' '.join(f'{m:.0f}' for m in memory)} MB (each midnight)
  store             {(home / 'blackbox' / 'blackbox.sqlite3').stat().st_size / 2 ** 20:.1f} MB, {sum(r[3] for r in kept)} deaths with their log lines
  processor         {cpu.user + cpu.system:.0f} s since the last start, for {days * 24 / 7:.0f} hours
  Slack             {len(slack.messages)} messages ({len(messages)} about deaths, which count {counted}); by midnight {said}
  tracebacks        {text.count('Traceback')}""")
    return 0 if len(keys) == len(set(keys)) and "Traceback" not in text else 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        child(float(sys.argv[2]))
    else:
        sys.exit(main(float(sys.argv[1]) if len(sys.argv) > 1 else 7))

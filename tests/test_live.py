"""`sniffdog brief --live` as the program people start: at a terminal, in a second window, into a file, and as a service."""

import os
import plistlib
import re
import signal
import subprocess
import threading
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from sniffdog import live
from sniffdog.cli import app

from .pretend import ROOT
from .pretend import command
from .pretend_days import Watched
from .pretend_slack import APP, BOT, PretendSlack
from .test_slack import until


class Program:
    """One running `sniffdog brief --live`, with its output in a file as a service has it."""

    def __init__(self, cluster, *args, **env):
        self.file = cluster.folder / f"out-{time.monotonic_ns()}.txt"
        flags = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        with open(self.file, "wb") as out:
            self.p = subprocess.Popen([*command(), "brief", "--live", *args], stdin=subprocess.DEVNULL, stdout=out,
                                      stderr=out, env=cluster.env(**env), cwd=str(cluster.home), **flags)

    @property
    def text(self):
        return self.file.read_text(encoding="utf-8", errors="replace")

    def says(self, words, patience=25):
        return until(lambda: words in self.text, patience)

    def stop(self):
        if self.p.poll() is None:
            self.p.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGTERM)
            self.p.wait(25)
        return self.p.returncode


@pytest.fixture()
def there():
    with PretendSlack() as slack, Watched() as cluster:
        slack.channel("oncall")
        cluster.workload("shop", "checkout", env=[{"name": "POOL", "value": "10"}])
        cluster.sniffdog_home.mkdir(parents=True, exist_ok=True)
        (cluster.sniffdog_home / "slack.json").write_text('{"channel": "#oncall", "approvers": []}', encoding="utf-8")
        cluster.with_slack = {"SNIFFDOG_SLACK_API": slack.url, "SNIFFDOG_SLACK_BOT_TOKEN": BOT, "SNIFFDOG_SLACK_APP_TOKEN": APP}
        cluster.slack, cluster.programs = slack, []
        yield cluster
        for p in cluster.programs:
            if p.p.poll() is None:
                p.p.kill()


def start(there, *args, **env):
    p = Program(there, *args, **env)
    there.programs.append(p)
    p.says("live: recording")
    return p


def test_it_runs_as_a_service_and_the_channel_hears_it(there):
    slack = there.slack
    p = start(there, **there.with_slack)
    p.says("buttons work in the channel")
    until(lambda: slack.scheduled)
    there.dies("shop", "checkout", "OOMKilled", logs="one\nthe last words\n")
    p.says("log lines kept")  # the whole line has arrived
    line = next(x for x in p.text.splitlines() if "shop/checkout" in x and "OOMKilled" in x)
    assert re.match(r"\s+\d{4}-\d\d-\d\d \d\d:\d\d:\d\d ● shop/checkout  OOMKilled \(exit 137\)  2 log lines kept$", line), line
    until(lambda: any("*shop/checkout* OOMKilled" in m.words for m in slack.messages), 15)
    assert "the last words" not in "".join(m.words for m in slack.messages)
    assert p.stop() == 0 and "deaths recorded" in p.text or "death recorded" in p.text
    assert not slack.scheduled and not slack.wires and "Traceback" not in p.text


def test_a_second_window_says_so_and_the_channel_hears_each_death_once(there):
    one = start(there, **there.with_slack)
    until(lambda: there.slack.scheduled)
    time.sleep(1)
    two = start(there, **there.with_slack)
    two.says("another window records this too")
    two.says("watches this cluster too and tells the channel")
    for i in range(3):
        there.dies("shop", "checkout", "OOMKilled")
        one.says(f"● shop/checkout") and time.sleep(0.4)
    until(lambda: one.text.count("shop/checkout") >= 3 and two.text.count("shop/checkout") >= 3)
    until(lambda: any("3 times since" in m.words for m in there.slack.messages), 40)
    assert len(there.slack.messages) == 1
    assert one.stop() == 0 and two.stop() == 0


def test_without_a_way_to_the_cluster_it_says_from_when_to_when(there):
    p = start(there)
    until(lambda: there.watches)
    there.away = True
    there.hang_up()
    p.says("can't see the cluster")
    there.away = False
    p.says("sees the cluster again", 40)
    there.dies("shop", "checkout", "OOMKilled")
    p.says("● shop/checkout")
    assert p.stop() == 0


@pytest.mark.parametrize("name", ["SIGTERM", "SIGINT"] + (["SIGHUP"] if hasattr(signal, "SIGHUP") else []))
def test_a_stopped_service_ends_as_ctrl_c_does(name):
    before = signal.getsignal(getattr(signal, name))
    with pytest.raises(KeyboardInterrupt), live._ends_cleanly():
        signal.raise_signal(getattr(signal, name))
        time.sleep(1)
    assert signal.getsignal(getattr(signal, name)) == before


def test_it_can_be_used_outside_the_main_thread():
    done = []

    def go():
        with live._ends_cleanly():
            done.append(1)

    t = threading.Thread(target=go)
    t.start()
    t.join()
    assert done


# ── a service on each system ─────────────────────────────────────────────────

@pytest.fixture()
def machine(monkeypatch):
    monkeypatch.setattr(live.shutil, "which", lambda name: "/home/ana lee/bin/sniffdog")
    monkeypatch.setenv("KUBECONFIG", "/home/ana lee/100%/kube.yaml")
    monkeypatch.setenv("PATH", "/usr/bin:/opt/google & co/bin")


def test_a_systemd_unit_with_everything_a_service_does_not_inherit(machine):
    text = "\n".join(live.service_lines(["-n=shop"], "linux")[1])
    unit = text.split("<<'EOF'\n")[1].split("\nEOF\n")[0]
    assert 'ExecStart="/home/ana lee/bin/sniffdog" brief --live -n=shop' in unit
    assert 'Environment="KUBECONFIG=/home/ana lee/100%%/kube.yaml"' in unit and 'Environment="PATH=/usr/bin:/opt/google & co/bin"' in unit
    assert "Restart=on-failure" in unit and "WantedBy=default.target" in unit and "loginctl enable-linger" in text


def test_a_launch_agent_that_is_a_valid_property_list(machine):
    lines = live.service_lines(["-n=shop"], "darwin")[1]
    plist = plistlib.loads("\n".join(lines[1:lines.index("EOF")]).encode())
    assert plist["ProgramArguments"] == ["/home/ana lee/bin/sniffdog", "brief", "--live", "-n=shop"] and plist["KeepAlive"] is True
    assert plist["EnvironmentVariables"] == {"PATH": "/usr/bin:/opt/google & co/bin", "KUBECONFIG": "/home/ana lee/100%/kube.yaml"}
    assert "launchctl bootstrap gui/$(id -u)" in lines[-1]


@pytest.mark.skipif(os.name != "nt", reason="needs Windows' own commands")
def test_a_scheduled_task_that_neither_ends_after_three_days_nor_on_battery(monkeypatch):
    """Everything but the registration is done for real: these commands only make objects in PowerShell's memory."""
    monkeypatch.setattr(live.shutil, "which", lambda name: r"C:\Users\Ana O'Lee\bin\sniffdog.exe")
    monkeypatch.setenv("KUBECONFIG", r"C:\Users\Ana O'Lee\kube.yaml")
    lines = live.service_lines(["-n=shop"], "win32")[1]
    assert lines[3].startswith("Register-ScheduledTask") and lines[4].startswith("Start-ScheduledTask")
    show = "$run.Arguments; $how.ExecutionTimeLimit; $how.DisallowStartIfOnBatteries; $how.StopIfGoingOnBatteries; $when.CimClass.CimClassName"
    out = subprocess.run(["powershell", "-NoProfile", "-Command", "; ".join([*lines[:3], show])], capture_output=True, text=True, timeout=60)
    args, limit, start_, stop_, trigger = [x for x in out.stdout.splitlines() if x.strip()]
    assert (limit, start_, stop_, trigger) == ("PT0S", "False", "False", "MSFT_TaskLogonTrigger"), out.stdout + out.stderr
    # and what the task would run is one command PowerShell understands, up to the program itself
    inner = args.split('-Command "', 1)[1].rstrip('"')
    check = subprocess.run(["powershell", "-NoProfile", "-Command", f"[void][scriptblock]::Create(@'\n{inner}\n'@); 'fine'"], capture_output=True,
                           text=True, timeout=60)
    assert check.stdout.strip() == "fine" and "'C:\\Users\\Ana O''Lee\\bin\\sniffdog.exe' brief --live -n=shop *>>" in inner


def test_the_command_prints_it_and_installs_nothing():
    out = CliRunner().invoke(app, ["brief", "--live", "--schedule", "login", "-n", "shop"])
    said = " ".join(out.output.split())
    assert out.exit_code == 0 and "-n=shop" in said and "Paste this into" in said and "To end it:" in said
    assert CliRunner().invoke(app, ["brief", "--live", "--schedule", "08:30"]).exit_code == 2
    assert not (Path.home() / ".config" / "systemd" / "user" / "sniffdog-live.service").exists() and ROOT.exists()

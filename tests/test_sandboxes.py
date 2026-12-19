"""The sandbox's walls check: what the probe pod prints must be read back correctly."""

import shutil
import subprocess

import pytest

from backend.harness import sandboxes as S

TARGETS = [("internet", "shut:443"), ("the real cluster's API", "shut:443"), ("the original web Service", "shut:80")]


def run_probe(targets):
    """The probe's own script in a real shell; `knock` stands in for agnhost: it connects to addresses named open."""
    script = S.probe_pod(targets, "open:53")["spec"]["containers"][0]["command"][2]
    fake = 'knock() { case "$2" in open*) return 0;; *) return 1;; esac; }\n'
    sh = shutil.which("sh")
    if not sh:
        pytest.skip("no shell here")
    run = subprocess.run([sh, "-c", fake + script.replace("/agnhost connect", "knock connect")],
                         capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    return S.read_probe(run.stdout, targets)


def test_walls_hold_when_nothing_outside_answers():
    assert run_probe(TARGETS) == (True, [])


def test_only_what_answered_is_reported():
    targets = [TARGETS[0], TARGETS[1], ("the original web Service", "open:80")]
    assert run_probe(targets) == (False, ["the original web Service"])


def test_a_probe_without_dns_says_nothing():
    assert S.read_probe("dns=closed\n", TARGETS)[0] is None

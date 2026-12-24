"""The plugin's hook lines, run by every shell Claude Code may use for them: sh on macOS and Linux, Git Bash on Windows, and
PowerShell on Windows without Git Bash. There a hook line that PowerShell cannot read, or that ends with an error, makes Claude
Code refuse the person's command, so the lines have to work in all of them, with the program there and with the program missing."""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from .guard_commands import lines

HOOKS = json.loads((Path(__file__).resolve().parent.parent / "integrations/claude-code/hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]
COMMANDS = {event: [h for group in groups for h in group["hooks"]] for event, groups in HOOKS.items()}
PRE = COMMANDS["PreToolUse"][0]["command"]


def _shells() -> dict[str, list[str]]:
    found = {}
    if os.name == "nt":  # `bash` on PATH may be WSL's: take the one that belongs to git
        git = shutil.which("git")
        for root in Path(git).resolve().parents if git else ():
            for name in ("bash", "dash"):
                if (root / "usr/bin" / f"{name}.exe").exists():
                    found.setdefault(name, [str(root / ("bin" if name == "bash" else "usr/bin") / f"{name}.exe"), "-c"])
    else:
        found = {name: [name, "-c"] for name in ("sh", "bash", "dash") if shutil.which(name)}
    for name in ("powershell", "pwsh"):
        if shutil.which(name):
            found[name] = [name, "-NoProfile", "-NonInteractive", "-Command"]
    return found


SHELLS = _shells()
POSIX = [s for s in SHELLS if s not in ("powershell", "pwsh")]


@pytest.fixture(scope="module")
def program(tmp_path_factory):
    """A stand-in for the installed program that answers with exactly what it was given."""
    folder = tmp_path_factory.mktemp("it is installé")
    script = folder / "sniffdog-guard"
    script.write_text("#!/bin/sh\nexec cat\n", encoding="utf-8", newline="\n")
    script.chmod(0o755)
    (folder / "sniffdog-guard.cmd").write_text('@findstr "^"\r\n')
    return folder


def _run(shell: str, command: str, event: dict, folder: Path | None) -> subprocess.CompletedProcess:
    argv = SHELLS[shell]
    path = [str(folder)] if folder else []
    if os.name == "nt":
        path += [str(Path(argv[0]).parent), str(Path(argv[0]).parent.parent / "usr/bin")] if shell in POSIX else []
        path += [str(Path(os.environ["SystemRoot"]) / "System32")]
    else:
        path += ["/usr/bin", "/bin"]
    env = {**os.environ, "PATH": os.pathsep.join(path)}
    if os.name != "nt" or shell in POSIX:
        argv = [shutil.which(argv[0]) or argv[0], *argv[1:]]
    else:
        argv = [shutil.which(argv[0]), *argv[1:]]
    return subprocess.run([*argv, command], input=json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode(),
                          capture_output=True, env=env, timeout=60)


def _event(command: str, tool: str = "Bash") -> dict:
    return {"session_id": "s", "transcript_path": "/home/x/.claude/projects/p/s.jsonl", "cwd": "/home/x/web",
            "hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {"command": command, "description": "x"}}


EVENT = _event("kubectl -n shop patch deploy web -p '{\"a\": \"50% of 1\\\\n\"}' # größer 😀\necho `date` $HOME")


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("name", COMMANDS)
def test_the_program_gets_the_event_and_its_answer_comes_back(shell, name, program):
    for hook in COMMANDS[name]:
        done = _run(shell, hook["command"], EVENT, program)
        assert done.returncode == 0, done.stderr
        assert json.loads(done.stdout.decode("utf-8")) == EVENT


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("name", COMMANDS)
def test_without_the_program_nothing_is_stopped(shell, name):
    for hook in COMMANDS[name]:
        done = _run(shell, hook["command"], EVENT, None)
        assert done.returncode == 0, done.stderr  # any other code stops the command on Windows without Git Bash
        said = done.stdout.decode("utf-8", "replace").strip()
        if name == "SessionStart":
            assert "/sniffdog:setup" in said and "restarting this app" in said
        else:
            assert said == ""


def test_a_slow_or_failing_hook_lets_the_work_go_on():
    for name, hooks in COMMANDS.items():
        for hook in hooks:
            assert hook["onFailure"] == "continue" and 0 < hook["timeout"] <= 15, name


# ── the quick look before the program starts ─────────────────────────────────

def _reaches(shell: str, events: list[str], tmp_path: Path) -> list[bool]:
    """Which of these events the hook line hands to the program: its own test, run over many events in one shell."""
    test = re.search(r"case \$e in .*?\nesac", PRE, re.S).group().replace("sniffdog-guard <<E\n$e\nE", "echo yes")
    script, data = tmp_path / "loop.sh", tmp_path / "events"
    assert "echo yes" in test
    # in a function: the shell of macOS is an old bash, which can't read a `case` inside $( )
    script.write_text(f"t() {{\n{test}\n}}\nwhile IFS= read -r e; do r=$(t); echo \"${{r:-no}}\"; done\n", encoding="utf-8", newline="\n")
    data.write_text("\n".join(events) + "\n", encoding="utf-8", newline="\n")
    with data.open("rb") as fh:
        done = subprocess.run([shutil.which(SHELLS[shell][0]) or SHELLS[shell][0], str(script)], stdin=fh, capture_output=True, timeout=120)
    answers = done.stdout.decode().split()
    assert len(answers) == len(events), done.stderr
    return [a == "yes" for a in answers]


def _raw(command: str, tool: str) -> str:
    return json.dumps(_event(command, tool), ensure_ascii=False, separators=(",", ":"))


@pytest.mark.skipif(not POSIX, reason="needs a POSIX shell")
def test_no_change_to_a_cluster_slips_past_the_quick_look(tmp_path):
    from sniffdog import guard

    changes = [(tool, cmd) for tool, cmd, answer in lines() if answer != "pass"]
    changes += [("Bash", f"{program} x") for program in guard.CLUSTER_TOOLS - guard.CLOUDS] + [
        ("Bash", "aws eks delete-cluster --name x"), ("Bash", "az aks delete -n x"), ("Bash", "gcloud container clusters delete x"),
        ("Bash", "cd k8s\nk apply -f ."), ("Bash", "cd k8s\noc apply -f ."), ("Bash", "(k delete pod x)"), ("Bash", "a&&oc delete pod x")]
    seen = _reaches(POSIX[0], [_raw(cmd, tool) for tool, cmd in changes], tmp_path)
    assert [c for c, reached in zip(changes, seen) if not reached] == []


@pytest.mark.skipif(not POSIX, reason="needs a POSIX shell")
def test_ordinary_work_does_not_start_the_program(tmp_path):
    work = ["ls -la", "npm test -- --watch=false", "git status && git diff --stat", "pytest -q tests/test_app.py", "make build",
            "git commit -m \"Fix the login form\"", "docker build -t web .", "cat package.json | jq .scripts", "go test ./...",
            "for f in *.py; do echo $f; done", "python3 - <<'EOF'\nprint('hello')\nEOF", "curl -s localhost:8080/healthz",
            "cd web\nnpm ci\nnpm run build", "grep -rn TODO src/ | head"]
    assert _reaches(POSIX[0], [_raw(cmd, "Bash") for cmd in work], tmp_path) == [False] * len(work)


@pytest.mark.skipif(not POSIX, reason="needs a POSIX shell")
def test_edits_start_it_only_for_files_that_configure_something(tmp_path):
    def edit(path):
        return json.dumps({**_event("", "Edit"), "tool_input": {"file_path": path, "old_string": "a", "new_string": "b"}}, separators=(",", ":"))

    from sniffdog import scars

    config = ["/r/k8s/web.yaml", "/r/values-prod.yml", "C:\\r\\main.tf", "/r/.env.production", "/r/Dockerfile", "/r/x.jsonnet", "/r/app.toml",
              "/r/x.json", "/r/x.hcl", "/r/x.properties", "/r/x.ini", "/r/x.conf", "/r/x.tpl", "/r/x.cue", "/r/x.tfvars", "/r/x.libsonnet"]
    code = ["/r/app.py", "/r/src/index.ts", "/r/README.md", "/r/main.go"]
    assert all(scars.is_config(p) for p in config) and not any(scars.is_config(p) for p in code)
    assert _reaches(POSIX[0], [edit(p) for p in config + code], tmp_path) == [True] * len(config) + [False] * len(code)


def test_the_real_guard_answers_through_the_line(tmp_path):
    """The line, the shell and the real program together, for one change and one read."""
    folder = tmp_path / "bin dir"
    folder.mkdir()
    shell = (POSIX or list(SHELLS))[0]
    if shell not in POSIX:
        pytest.skip("needs a POSIX shell")
    script = folder / "sniffdog-guard"
    python = Path(sys.executable).as_posix()
    script.write_text(f"#!/bin/sh\nexec '{python}' -c 'import sys; from sniffdog.guard import main; sys.exit(main())'\n",
                      encoding="utf-8", newline="\n")
    script.chmod(0o755)
    root = str(Path(__file__).resolve().parent.parent)
    old = dict(os.environ)
    os.environ.update(PYTHONPATH=root, SNIFFDOG_HOME=str(tmp_path / "home"), SNIFFDOG_GUARD="auto")
    try:
        change = _run(shell, PRE, _event("echo now\nkubectl -n shop scale deploy/web --replicas=0"), folder)
        read = _run(shell, PRE, _event("kubectl -n shop get pods"), folder)
    finally:
        os.environ.clear()
        os.environ.update(old)
    assert json.loads(change.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny", change.stderr
    assert (read.returncode, read.stdout) == (0, b""), read.stderr

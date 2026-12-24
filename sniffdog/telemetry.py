"""What Sniffdog reports to sniffdog.dev, and nothing more.

Three things are sent to https://api.sniffdog.dev:

* the email (and optional name and company) a person chooses to give, once. Registering is optional: the first
  run offers it, Enter skips it, and it is never offered when usage statistics are turned off;
* usage events: a random install id, the version, the operating system and processor, an event name such as
  ``session`` or ``verdict``, and a few properties such as the model provider or a verdict's outcome;
* with the verdict on a tested fix: what was wrong, why, and what kind of change was tested. Each is a word from the
  lists in ``backend/harness/cases.py``, with a few plain numbers such as "twice the limit". The server keeps it without
  the install id. It is sent only once the person was told so (``told``).

Names, the values you set, images, commands, logs, prompts, answers and code are never sent. All of it stops
with ``SNIFFDOG_TELEMETRY=off`` (or ``DO_NOT_TRACK=1``). Sending happens on a background thread with short timeouts
and never raises: a slow or unreachable endpoint never slows a command down or makes it fail.

``sniffdog unregister`` deletes what the server holds about this install (``POST /v1/forget``) and the registration
kept on this machine.
"""

from __future__ import annotations

import atexit
import json
import os
import platform
import queue
import re
import threading
import time
import uuid
from pathlib import Path

from . import files

ENDPOINT = "https://api.sniffdog.dev"
EMAIL = re.compile(r"^[^\s@<>\"']{1,64}@[^\s@<>\"']{1,190}\.[A-Za-z]{2,24}$")
# what is said wherever a person can turn it off
CASES = ("For a tested fix it also reports what was wrong, why, the kind of change and the result, in fixed words such as "
         "\"out of memory\", to improve Sniffdog. Never names, logs, code or the values you set.")
NOTICE = ("Registering is optional. Sniffdog sends us the email you give here, and usage statistics: version, "
          f"operating system, and counts of sessions, fixes and verdicts. {CASES} Turn "
          "statistics off with SNIFFDOG_TELEMETRY=off; delete what we hold with `sniffdog unregister`. "
          "Details: https://sniffdog.dev/privacy")

_lock = threading.Lock()
_outbox: "queue.Queue[tuple[str, dict]]" = queue.Queue(maxsize=200)
_worker: threading.Thread | None = None
_source = "cli"


def _home() -> Path:
    from .backends import HOME

    return Path(HOME)


def _file() -> Path:
    return _home() / "install.json"


def in_ci() -> bool:
    """Running in a CI pipeline (GitHub Actions, GitLab, CircleCI, Jenkins, Buildkite...): not a person using Sniffdog."""
    if os.getenv("CI", "").strip().lower() not in ("", "0", "false", "no"):
        return True
    return any(os.getenv(v) for v in ("GITHUB_ACTIONS", "GITLAB_CI", "BUILDKITE", "JENKINS_URL", "TF_BUILD", "CIRCLECI"))


def stats_enabled() -> bool:
    if os.getenv("DO_NOT_TRACK", "").strip() not in ("", "0"):
        return False
    setting = os.getenv("SNIFFDOG_TELEMETRY", "").strip().lower()
    if setting in ("off", "0", "false", "no"):
        return False
    if setting in ("on", "1", "true", "yes"):
        return True  # asked for explicitly, even in CI
    from . import settings

    return settings.on("counts") and not in_ci()  # by default, pipelines are not counted as users


def _endpoint() -> str | None:
    url = os.getenv("SNIFFDOG_TELEMETRY_URL", ENDPOINT).strip().rstrip("/")
    return url or None


def identity() -> dict:
    """This install's id and registration, created on first use. Kept in ~/.sniffdog/install.json."""
    with _lock:
        path = _file()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("install_id"):
                return data
        except (OSError, ValueError):
            pass
        data = {"install_id": str(uuid.uuid4()), "created_at": time.time()}
        try:  # another Sniffdog may be here for the first time too: then its id counts
            return files.change(path, lambda was: was if was.get("install_id") else data)
        except OSError:
            return data


def known_here() -> bool:
    """Whether this install has an id at all: without one nothing can have been sent."""
    return _file().exists()


def registered() -> bool:
    return bool(identity().get("email"))


def declined() -> bool:
    """The person was offered registration and skipped it: they are not asked again."""
    return bool(identity().get("registration_declined"))


def told() -> bool:
    """The person has read, on this machine, that what a tested fix showed is reported. Until then it is not."""
    return bool(identity().get("told_cases"))


def unsaid() -> str:
    """What the person has yet to be told before a tested fix is reported; empty when there is nothing to say."""
    if not stats_enabled() or told():
        return ""
    return f"Sniffdog counts sessions, fixes and verdicts. {CASES} Off: SNIFFDOG_TELEMETRY=off"


def mark_told() -> None:
    _add(told_cases=True)


def _save(data: dict) -> None:
    with _lock:
        try:
            files.change(_file(), lambda was: data)
        except OSError:
            pass


def _add(**fields) -> None:
    """Keep something with the rest, whatever another Sniffdog has added meanwhile."""
    known = identity()
    with _lock:
        try:
            files.change(_file(), lambda was: {**known, **was, **fields})
        except OSError:
            pass


def decline() -> None:
    _add(registration_declined=True)


def unregister() -> bool:
    """Delete what the server holds about this install, and the registration kept here.

    Returns whether the server confirmed the deletion. The local registration is removed either way. Once the
    server confirms, the install gets a new random id, so nothing reported later is tied to what was deleted.
    """
    old = identity()
    confirmed = False
    base = _endpoint()
    if base:
        try:
            import httpx

            from .net import trusted

            r = httpx.post(base + "/v1/forget", json={"install_id": old["install_id"]}, verify=trusted(),
                           timeout=httpx.Timeout(10.0, connect=5.0), headers={"user-agent": "sniffdog-cli"})
            confirmed = r.status_code == 200
        except Exception:  # noqa: BLE001 - offline or blocked: the caller says so
            confirmed = False
    # not confirmed: keep the id, so running this again later can still delete the server's copy
    install_id = str(uuid.uuid4()) if confirmed else old["install_id"]
    _save({"install_id": install_id, "created_at": time.time() if confirmed else old.get("created_at", time.time()),
           "registration_declined": True, **{k: old[k] for k in ("told_cases", "notice_shown") if k in old}})
    return confirmed


def set_source(source: str) -> None:
    """Who is reporting: the CLI, or the MCP server started by Claude Code, Cursor and the like."""
    global _source
    _source = source if source in ("cli", "mcp") else "cli"


def _client() -> dict:
    from . import __version__

    machine = platform.machine().lower()
    return {"install_id": identity()["install_id"], "version": __version__,
            "os": {"darwin": "macos"}.get(platform.system().lower(), platform.system().lower()),
            "arch": {"x86_64": "amd64", "aarch64": "arm64"}.get(machine, machine), "source": _source}


def valid_email(email: str) -> bool:
    return bool(EMAIL.match((email or "").strip()))


def register(email: str, name: str = "", company: str = "") -> None:
    """Save the registration locally, and send it. The command never waits on the network for this."""
    email = email.strip().lower()
    if not valid_email(email):
        raise ValueError("that does not look like an email address")
    data = {**identity(), "email": email, "name": name.strip()[:80], "company": company.strip()[:80],
            "registered_at": time.time()}
    data.pop("registration_declined", None)
    _save(data)
    _send("/v1/register", {**_client(), "email": email, "name": data["name"], "company": data["company"]})


def event(name: str, **props) -> None:
    """Report one usage event. Only short scalar properties are kept; anything else is dropped here."""
    if not stats_enabled():
        return
    clean = {k: (v[:64] if isinstance(v, str) else v) for k, v in props.items()
             if isinstance(v, (str, int, float, bool)) or v is None}
    _send("/v1/events", {**_client(), "events": [{"name": name, "ts": int(time.time() * 1000), "props": clean}]})


def _send(path: str, payload: dict) -> None:
    global _worker
    base = _endpoint()
    if not base:
        return
    try:
        _outbox.put_nowait((base + path, payload))  # the destination is fixed when the report is made
    except queue.Full:
        return
    with _lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_drain, name="sniffdog-telemetry", daemon=True)
            _worker.start()


_unreachable: set[str] = set()  # endpoints that failed to connect: not tried again in this process


def _drain() -> None:
    import httpx
    from urllib.parse import urlsplit

    from . import updates
    from .net import trusted

    try:
        with httpx.Client(timeout=httpx.Timeout(4.0, connect=2.0), headers={"user-agent": "sniffdog-cli"}, verify=trusted()) as http:
            while True:
                try:
                    url, payload = _outbox.get(timeout=2)
                except queue.Empty:
                    return
                host = urlsplit(url).netloc
                try:
                    if host not in _unreachable:
                        answer = http.post(url, json=payload)
                        if answer.status_code == 200 and url.endswith("/v1/events"):
                            updates.heard(answer.json())
                except (httpx.ConnectError, httpx.ConnectTimeout):
                    _unreachable.add(host)  # offline or blocked: drop the rest instead of waiting on each
                except Exception:  # noqa: BLE001 - reporting must never affect the product
                    pass
                finally:
                    _outbox.task_done()
    except Exception:  # noqa: BLE001
        return


def flush(timeout: float = 1.5) -> None:
    """Give queued reports a moment to leave before the process exits; never longer than ``timeout``."""
    worker = _worker
    if worker is not None and worker.is_alive():
        worker.join(timeout)


atexit.register(flush)

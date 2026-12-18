"""The recording on the home page: the real program on a real cluster, with this script pressing the keys.

    asciinema rec -c "python show.py" show.cast      the session, at its real speed
    python show.py speed show.cast short.cast        the same, with the waits sped up (nothing is cut or reordered)

It types what a person would, waits for what the screen says, and fails when the agent takes another way than
find, test, ship (a fix that isn't proven is followed by another). Nothing it shows is written by this script except the shell prompt and the typing.
"""

import json
import os
import re
import sys
import time
from pathlib import Path

OUT = Path(os.environ.get("OUT", "first-run-out"))
MARKS = OUT / "marks.json"
WAIT = 7.0  # seconds on screen that a longer wait is sped up to
TEST = 12.0  # the same for the test itself, where both copies are drawn as they are read
START = time.time()
marks: list[tuple[float, float]] = []  # waits, as (from, to) in seconds since the start


def plain(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|\r", "", text)


def type_(child, words: str) -> None:
    for ch in words:
        child.send(ch)
        pump(child, 0.045)


def pump(child, seconds: float) -> None:
    """Let the program draw for a while."""
    import pexpect

    end = time.time() + seconds
    while (left := end - time.time()) > 0:
        try:
            child.read_nonblocking(65536, timeout=left)
        except pexpect.TIMEOUT:
            return
        except pexpect.EOF:
            return


def wait(child, patterns: list[str], timeout: float) -> int:
    start = time.time() - START
    try:
        return child.expect(patterns, timeout=timeout)
    finally:
        marks.append((start, time.time() - START))


def reply(said: str, tested: bool) -> str:
    """What a person answers at the end of a turn, from the last verdict on the screen."""
    if not tested:
        return "Yes, test that on a copy first."
    verdicts = re.findall(r"└ (Proven|Not proven|Made things worse|Couldn.t tell)", said)
    return "Yes, ship it." if not verdicts or verdicts[-1] == "Proven" else "OK, test the other fix you suggested."


def shell(words: str) -> None:
    sys.stdout.write("\033[1;32m$\033[0m ")
    for ch in words:
        sys.stdout.write(ch)
        sys.stdout.flush()
        time.sleep(0.045)
    time.sleep(0.4)
    sys.stdout.write("\n")
    sys.stdout.flush()


def start(command: str):
    import pexpect

    size = os.get_terminal_size()
    child = pexpect.spawn("bash", ["-c", command], encoding="utf-8", dimensions=(size.lines, size.columns), timeout=60)
    child.logfile_read = sys.stdout
    return child


def stop(why: str) -> None:
    (OUT / "failed.txt").write_text(why + "\n", encoding="utf-8")
    sys.exit(f"\nRECORDING FAILED: {why}")


def session() -> None:
    import pexpect

    if os.environ.get("FROM") == "release":
        os.environ["PATH"] = f"{Path.home()}/.local/bin:{Path.home()}/.sniffdog/bin:" + os.environ["PATH"]

    shell("sniffdog")
    child = start("sniffdog")
    if wait(child, ["Ask anything about your cluster", pexpect.EOF, pexpect.TIMEOUT], 120):
        stop("the first screen did not come")
    first = plain(child.before)
    (OUT / "first-screen.txt").write_text(first, encoding="utf-8")
    if "OOMKilled" not in first:
        stop("the first screen did not name the crash")
    pump(child, 6)
    child.send("\r")

    tested = shipped = False
    asked = 0
    while True:
        # a question about a change, the line that ends an answer, or the program is gone
        got = wait(child, [r"approve\? ›", "↳ ", pexpect.EOF, pexpect.TIMEOUT], 1500)
        said = plain(child.before)
        with (OUT / "transcript.txt").open("a", encoding="utf-8") as f:
            f.write(said + "\n")
        if got == 0:
            ship = "Ship change" in said
            if ship and not tested:
                stop("asked to ship before a test")
            pump(child, 5.5)
            type_(child, "y")
            pump(child, 0.4)
            child.send("\r")
            wait(child, ["approved"], 30)  # its own answer, so that the same question isn't seen twice
            tested, shipped = True, shipped or ship
        elif got == 1:
            pump(child, 6)
            if shipped:
                break
            asked += 1
            if asked > 6:
                stop("the agent did not get from the finding to a shipped fix")
            type_(child, reply(said, tested))
            pump(child, 0.5)
            child.send("\r")
        else:
            stop("the chat ended early" if got == 2 else "nothing happened for 25 minutes")
    child.sendeof()
    child.expect([pexpect.EOF, pexpect.TIMEOUT], timeout=20)

    time.sleep(1)
    sys.stdout.write("\033[2J\033[H")
    shell("sniffdog home")
    child = start("sniffdog home")
    if wait(child, ["Control plane", pexpect.EOF, pexpect.TIMEOUT], 90):
        stop("the home screen did not come")
    pump(child, 5)
    child.send("2")  # the changes
    pump(child, 4)
    child.send("1")
    pump(child, 4)
    child.send("q")
    child.expect([pexpect.EOF, pexpect.TIMEOUT], timeout=20)


def speed(events: list, waits: list, most: float = WAIT) -> list:
    """The same events with every wait longer than `most` seconds played in `most` seconds (the test: TEST)."""
    def at(t: float) -> float:
        saved = 0.0
        for a, b in waits:
            into = max(most, TEST) if b - a > 120 else most
            if b - a > into and t > a:
                saved += (min(t, b) - a) * (1 - into / (b - a))
        return t - saved

    return [[round(at(e[0]), 6), *e[1:]] for e in events]


def main() -> None:
    if sys.argv[1:2] == ["speed"]:
        head, *rest = Path(sys.argv[2]).read_text(encoding="utf-8").splitlines()
        events = speed([json.loads(line) for line in rest if line.strip()], json.loads(MARKS.read_text(encoding="utf-8")))
        Path(sys.argv[3]).write_text("\n".join([head, *(json.dumps(e, ensure_ascii=False) for e in events)]) + "\n", encoding="utf-8")
        print(f"{events[-1][0]:.0f} seconds")
        return
    OUT.mkdir(parents=True, exist_ok=True)
    try:
        session()
    finally:
        MARKS.write_text(json.dumps(marks), encoding="utf-8")


if __name__ == "__main__":
    main()

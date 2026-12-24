"""Commands, hooks and the MCP server start side by side, also on a machine that has never seen Sniffdog."""

import os
import sqlite3
import subprocess
import sys
import threading

import pytest

from backend.harness.collab import Workspace
from backend.harness.db import Database, _statements, set_up
from backend.harness.memory import FixMemory

START = """import sys, time
from backend.harness import journal
from backend.harness.collab import Workspace
from backend.harness.memory import FixMemory
from backend.harness.referee import RefereeStore
from sniffdog import blackbox
from sniffdog.memory import Notes
print("ready", flush=True)
sys.stdin.readline()
memory = FixMemory(sys.argv[1])
Workspace(memory).ensure_user("alice")
RefereeStore(memory)
journal.write("test.started", "one of them", ref=sys.argv[2])
blackbox.Store()
Notes().add("note " + sys.argv[2])
"""


def test_first_starts_at_the_same_moment(tmp_path):
    env = {**os.environ, "SNIFFDOG_HOME": str(tmp_path), "SNIFFDOG_TELEMETRY": "off", "PYTHONUTF8": "1"}
    several = [subprocess.Popen([sys.executable, "-c", START, str(tmp_path / "memory.sqlite3"), f"n{i}"], env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for i in range(6)]
    for p in several:
        assert p.stdout.readline() == "ready\n", p.stderr.read()[-600:]
    for p in several:
        p.stdin.write("\n")
        p.stdin.flush()
    for p in several:
        _, wrong = p.communicate(timeout=60)
        assert p.returncode == 0, wrong[-600:]
    with sqlite3.connect(tmp_path / "journal.sqlite3") as con:
        assert con.execute("SELECT COUNT(*) FROM events WHERE kind = 'test.started'").fetchone() == (6,)
    with sqlite3.connect(tmp_path / "memory.sqlite3") as con:
        assert con.execute("SELECT handle FROM users").fetchall() == [("alice",)]
        assert con.execute("PRAGMA journal_mode").fetchone() == ("wal",)


def test_a_file_of_an_older_version_gets_what_it_lacks_once(tmp_path):
    old = sqlite3.connect(tmp_path / "old.sqlite3")
    old.executescript("CREATE TABLE users (handle TEXT PRIMARY KEY, name TEXT, token_sha256 TEXT, namespaces TEXT, admin INTEGER, created_at REAL);"
                      "INSERT INTO users VALUES ('bob', 'Bob', NULL, NULL, 1, 5.0);")
    old.close()
    several = [threading.Thread(target=lambda: seen.append(Workspace(FixMemory(tmp_path / "old.sqlite3")).user("bob"))) for _ in range(6)]
    seen: list = []
    for t in several:
        t.start()
    for t in several:
        t.join()
    assert len(seen) == 6 and {u.handle for u in seen} == {"bob"} and all(u.admin for u in seen)


def test_looking_takes_no_lock_while_somebody_writes(tmp_path):
    ddl = "CREATE TABLE IF NOT EXISTS a (x TEXT); -- one; two\nCREATE INDEX IF NOT EXISTS a_x ON a(x);"
    con, other = (sqlite3.connect(tmp_path / "x.sqlite3", isolation_level=None, timeout=0.2) for _ in range(2))
    con.execute("PRAGMA journal_mode=WAL")
    set_up(con, ddl)
    con.execute("BEGIN IMMEDIATE")
    set_up(other, ddl)  # nothing is missing: no waiting, no failure
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        set_up(other, ddl, [("a", "y", "TEXT")])
    con.execute("COMMIT")
    set_up(other, ddl, [("a", "y", "TEXT")])
    assert [r[1] for r in con.execute("PRAGMA table_info(a)")] == ["x", "y"]


def test_what_fails_in_the_middle_leaves_nothing_behind(tmp_path):
    con = sqlite3.connect(tmp_path / "x.sqlite3", isolation_level=None)
    with pytest.raises(sqlite3.OperationalError):
        set_up(con, "CREATE TABLE IF NOT EXISTS a (x TEXT); CREATE INDEX IF NOT EXISTS a_z ON a(z);")
    assert not con.in_transaction and con.execute("SELECT name FROM sqlite_master").fetchall() == []


def test_statements_are_told_apart():
    tables, rest = _statements("-- first; not a statement\nCREATE TABLE IF NOT EXISTS a (x TEXT DEFAULT ';');\nCREATE INDEX IF NOT EXISTS i ON a(x);"
                               "CREATE TABLE IF NOT EXISTS b (y TEXT)\n")
    assert len(tables) == 2 and len(rest) == 1 and "i ON a(x)" in rest[0]
    db = Database()
    db.executescript("CREATE TABLE IF NOT EXISTS a (x TEXT); INSERT INTO a VALUES ('1');")
    db.executescript("CREATE TABLE IF NOT EXISTS a (x TEXT); INSERT INTO a VALUES ('2');")  # more than tables: always run
    assert db.execute("SELECT COUNT(*) FROM a").fetchone()[0] == 2


def test_two_that_add_the_same_name_at_once(tmp_path):
    def add():
        ws = Workspace(FixMemory(tmp_path / "m.sqlite3"))
        ready.wait()
        try:
            ws.create_agent("claude")
            told.append("made")
        except ValueError as exc:
            told.append(str(exc))

    ready, told = threading.Barrier(4), []
    several = [threading.Thread(target=add) for _ in range(4)]
    for t in several:
        t.start()
    for t in several:
        t.join()
    assert sorted(told) == ["agent agent:claude already exists"] * 3 + ["made"]

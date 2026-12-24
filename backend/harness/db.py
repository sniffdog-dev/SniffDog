"""One small database layer for fix memory and the team workspace: SQLite solo, Postgres for teams.

    FixMemory("runs/fix_memory.sqlite3")                 # solo / CLI: a file, zero setup
    FixMemory("postgresql://user:pw@host/sniffdog")      # team server: any Postgres (RDS, Cloud SQL,
                                                         # Supabase, Neon, CloudNativePG in-cluster)

The SQL in this package is written once, in the subset both engines accept (``INSERT ... ON
CONFLICT``, ``COALESCE``, ``?`` placeholders). This layer only bridges what differs:

* placeholders: ``?`` -> ``%s`` (and literal ``%`` escaped) on Postgres;
* DDL: ``REAL`` -> ``DOUBLE PRECISION`` (Postgres ``REAL`` is 4 bytes: epoch timestamps would lose
  seconds), ``INTEGER`` -> ``BIGINT``;
* transactions: ``transaction()`` makes a read-modify-write atomic across processes
  (``BEGIN IMMEDIATE`` on SQLite; a real transaction on Postgres), optionally holding a named
  advisory lock (Postgres) so concurrent servers cannot both append receipt #N;
* ``for_update`` row locks where Postgres needs them and SQLite has no syntax for them.

Rows come back as mappings (``row["col"]``, ``dict(row)``) on both engines.
"""

from __future__ import annotations

import functools
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence


def is_postgres(url: str | Path) -> bool:
    return str(url).startswith(("postgresql://", "postgres://", "postgresql+psycopg://"))


def normalize(url: str) -> str:
    """Accept SQLAlchemy-style URLs (postgresql+psycopg://) wherever a libpq URL is expected."""
    return re.sub(r"^postgres(ql)?\+psycopg2?://", "postgresql://", url)


def database_url(specific_env: str, default: str) -> str:
    """One switch for everything: SNIFFDOG_DATABASE_URL, unless a store-specific variable overrides it."""
    import os

    return normalize(os.getenv(specific_env) or os.getenv("SNIFFDOG_DATABASE_URL") or default)


_CREATES = re.compile(r"\bCREATE\s+(?:UNIQUE\s+)?(TABLE|INDEX)\s+IF\s+NOT\s+EXISTS\s+(\w+)", re.I)


def _statements(ddl: str) -> tuple[list[str], list[str]]:
    """(what creates tables, everything else), one statement each: an index may be on a column that is only added in between."""
    parts, part = [], ""
    for piece in re.split(r"(?<=;)", ddl):
        part += piece
        if sqlite3.complete_statement(part):  # a semicolon in a comment ends nothing
            parts.append(part)
            part = ""
    if re.sub(r"--.*", "", part).strip():  # the last one, without its semicolon
        parts.append(part)
    tables = [p for p in parts if (m := _CREATES.search(p)) and m[1].upper() == "TABLE"]
    return tables, [p for p in parts if p not in tables]


def set_up(con: sqlite3.Connection, ddl: str, columns: Iterable[tuple[str, str, str]] = ()) -> None:
    """Create what a SQLite file does not have yet: its tables and indexes, and each (table, column, type) that files of older
    versions lack.

    Commands, hooks and servers start side by side, and on a new file they would meet in the middle of this. So one of them does
    it, and the others wait and find it done. Where nothing is missing, nothing is locked."""
    tables, rest = _statements(ddl)
    named = [m[2] for m in _CREATES.finditer(ddl)]

    def lacks() -> list[tuple[str, str, str]]:
        return [(t, c, kind) for t, c, kind in columns if c not in {r[1] for r in con.execute(f"PRAGMA table_info({t})")}]

    have = {r[0] for r in con.execute("SELECT name FROM sqlite_master")}
    if len(named) == len(tables) + len(rest) and have.issuperset(named) and not lacks():
        return
    con.execute("BEGIN IMMEDIATE")
    try:
        for statement in tables:
            con.execute(statement)
        for table, column, kind in lacks():
            con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
        for statement in rest:
            con.execute(statement)
        con.execute("COMMIT")
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise


NETWORK_DISKS = frozenset("nfs nfs3 nfs4 cifs smb2 smb3 smbfs afpfs 9p afs lustre glusterfs ceph beegfs gpfs fuse.sshfs fuse.glusterfs "
                          "fuse.rclone fuse.s3fs webdav".split())


@functools.lru_cache(maxsize=64)
def _on_a_network_disk(path: str) -> bool:
    """Whether a file lies on another machine (a home folder on a company's file server). False where that can't be told."""
    full = os.path.realpath(path)
    try:
        if os.name == "nt":
            import ctypes

            root = os.path.splitdrive(full)[0]
            return root.startswith("\\\\") or ctypes.windll.kernel32.GetDriveTypeW(root + "\\") == 4  # DRIVE_REMOTE
        if os.path.exists("/proc/mounts"):
            with open("/proc/mounts", encoding="utf-8", errors="replace") as fh:
                rows = [(line.split()[1].replace("\\040", " "), line.split()[2]) for line in fh if len(line.split()) > 2]
        else:  # macOS: "//sam@files/home on /Volumes/home (smbfs, nodev)"
            import subprocess

            said = subprocess.run(["/sbin/mount"], capture_output=True, text=True, timeout=2).stdout
            rows = re.findall(r"(?m)^.* on (/.*) \((\w+)", said)
        under = [(at, kind) for at, kind in rows if full == at or full.startswith(at.rstrip("/") + "/")]
        return bool(under) and max(under, key=lambda r: len(r[0]))[1] in NETWORK_DISKS
    except Exception:  # noqa: BLE001 - then it is taken for one of this machine, which nearly all are
        return False


def _write_ahead(con: sqlite3.Connection) -> None:
    """Readers and a writer side by side. A file is changed to it once, which fails at once when anybody else is in it; it works
    without too, and the next start tries again. On another machine's disk it would not be safe (SQLite says so): there a reader
    waits for the writer instead."""
    mode = con.execute("PRAGMA journal_mode").fetchone()[0]
    wanted = "delete" if _on_a_network_disk(con.execute("PRAGMA database_list").fetchone()[2]) else "wal"
    if mode == wanted:
        return
    for wait in (0.02, 0.05, 0.1, 0.2, 0.4, 0):
        try:
            con.execute(f"PRAGMA journal_mode={wanted}")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc):
                raise
            time.sleep(wait)


class Database:
    def __init__(self, url: str | Path = ":memory:") -> None:
        self.url = normalize(str(url))
        self.dialect = "postgres" if is_postgres(url) else "sqlite"
        self.lock = threading.RLock()  # one connection, shared by threads of this process
        self._depth = 0  # nested transaction() calls join the outer one
        if self.dialect == "postgres":
            import psycopg
            from psycopg.rows import dict_row

            # autocommit: single statements commit at once; multi-statement work uses transaction().
            # prepare_threshold=None: no server-side prepared statements, so transaction-pooling proxies
            # (PgBouncer, Supabase/Neon poolers) and PGlite work.
            self._conn = psycopg.connect(self.url, autocommit=True, row_factory=dict_row, prepare_threshold=None)
        else:
            if self.url != ":memory:":
                Path(self.url).parent.mkdir(parents=True, exist_ok=True)
            # timeout: wait for another process's write instead of failing
            self._conn = sqlite3.connect(self.url, check_same_thread=False, isolation_level=None, timeout=10)
            self._conn.row_factory = sqlite3.Row
            if self.url != ":memory:":
                _write_ahead(self._conn)

    # ── statements ───────────────────────────────────────────────────────────

    def _sql(self, sql: str) -> str:
        if self.dialect == "postgres":
            return sql.replace("%", "%%").replace("?", "%s")
        return sql

    def execute(self, sql: str, params: Sequence[Any] = ()):
        with self.lock:
            return self._conn.execute(self._sql(sql), tuple(params))

    def executescript(self, ddl: str, columns: Iterable[tuple[str, str, str]] = ()) -> None:
        """Set up the tables, and the (table, column, type) that databases of older versions lack: see ``set_up``."""
        with self.lock:
            if self.dialect == "sqlite":
                set_up(self._conn, ddl, columns)
                return

            def wide(sql: str) -> str:
                return re.sub(r"\bINTEGER\b", "BIGINT", re.sub(r"\bREAL\b", "DOUBLE PRECISION", sql))

            tables, rest = _statements(ddl)
            added = [f"ALTER TABLE {t} ADD COLUMN IF NOT EXISTS {c} {kind}" for t, c, kind in columns]
            with self._conn.transaction():
                self._conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("sniffdog tables",))  # servers start side by side too
                for statement in [*tables, *added, *rest]:
                    self._conn.execute(wide(statement))

    def commit(self) -> None:
        """Kept for callers written against sqlite3; statements outside transaction() already commit."""
        if self.dialect == "sqlite" and self._depth == 0 and self._conn.in_transaction:
            self._conn.commit()

    @property
    def for_update(self) -> str:
        """Row-lock suffix for SELECTs inside transaction() (Postgres only; SQLite locks the whole DB)."""
        return " FOR UPDATE" if self.dialect == "postgres" else ""

    @contextmanager
    def transaction(self, advisory_lock: str | None = None) -> Iterator["Database"]:
        """All statements inside commit together or not at all, serialised across processes."""
        with self.lock:
            if self._depth:  # nested: part of the enclosing transaction
                self._depth += 1
                try:
                    yield self
                finally:
                    self._depth -= 1
                return
            self._depth = 1
            try:
                if self.dialect == "postgres":
                    with self._conn.transaction():
                        if advisory_lock:
                            self._conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (advisory_lock,))
                        yield self
                else:
                    self._conn.execute("BEGIN IMMEDIATE")  # takes the write lock up front: no lost updates
                    try:
                        yield self
                    except BaseException:
                        self._conn.execute("ROLLBACK")
                        raise
                    self._conn.execute("COMMIT")
            finally:
                self._depth = 0

    def close(self) -> None:
        with self.lock:
            self._conn.close()

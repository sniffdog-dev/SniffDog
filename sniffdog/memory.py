"""What the agent remembers between sessions: short notes about your systems, kept on this machine.

Fix memory (``backend.harness.memory``) already remembers every fix and whether it was proven. This is
the other half: the things a person tells the agent once and should never have to repeat. Who owns
checkout, which namespace is production, what must not be restarted in business hours, what last
month's incident turned out to be.

Notes are scoped to the cluster they were learned on (the kubeconfig context), plus a general scope that
applies everywhere. They live in a SQLite file under ``~/.sniffdog``; secrets are redacted before a
note is written, and nothing leaves the machine.

A note is found by its words, by Kubernetes words that mean the same (``terms``) and by what it means (``meaning``), so a
question does not have to be asked in the words the note was written in.
"""

from __future__ import annotations

import re
import secrets
import sqlite3
import time
from pathlib import Path

MAX_NOTE_CHARS = 500
CLOSE = 0.25  # how near a note's meaning has to be when it shares no word with the question
# notes that say what must or must not be done: a session always starts with these
RULE = re.compile(r"\b(never|do not|don't|must|may not|not allowed|frozen|freeze|approves?|only|always|ask|call|page)\b", re.I)
GENERAL = ""  # the scope of notes that apply on every cluster


class Notes:
    def __init__(self, path: str | Path | None = None) -> None:
        if path is None:
            from .backends import HOME

            path = HOME / "notes.sqlite3"
        self.path = Path(path)

    def _db(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=10)  # one connection per call: tools run in worker threads
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE IF NOT EXISTS notes (id TEXT PRIMARY KEY, scope TEXT NOT NULL, text TEXT NOT NULL, "
                   "source TEXT NOT NULL, created_at REAL NOT NULL)")
        return db

    @staticmethod
    def _row(row: sqlite3.Row) -> dict:
        return {"id": row["id"], "scope": row["scope"], "text": row["text"], "source": row["source"],
                "created_at": row["created_at"]}

    def add(self, text: str, scope: str = GENERAL, source: str = "you") -> dict:
        """Keep a note. Secrets are redacted first; saving the same note twice keeps one."""
        from backend.harness.redaction import redact_note

        clean, _ = redact_note(re.sub(r"\s+", " ", text or "").strip())
        clean = clean[:MAX_NOTE_CHARS]
        if not clean:
            raise ValueError("there is nothing to remember in an empty note")
        with self._db() as db:
            same = db.execute("SELECT * FROM notes WHERE scope = ? AND lower(text) = lower(?)", (scope, clean)).fetchone()
            if same is not None:
                return self._row(same)
            note = {"id": "n_" + secrets.token_hex(3), "scope": scope, "text": clean, "source": source,
                    "created_at": time.time()}
            db.execute("INSERT INTO notes (id, scope, text, source, created_at) VALUES (?, ?, ?, ?, ?)",
                       (note["id"], scope, clean, source, note["created_at"]))
        return note

    def list(self, scope: str | None = None, limit: int = 100) -> list[dict]:
        """Newest first. With a scope: that cluster's notes and the general ones. Without: everything."""
        with self._db() as db:
            if scope is None:
                rows = db.execute("SELECT * FROM notes ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,)).fetchall()
            else:
                rows = db.execute("SELECT * FROM notes WHERE scope IN (?, ?) ORDER BY created_at DESC, rowid DESC LIMIT ?",
                                  (scope, GENERAL, limit)).fetchall()
        return [self._row(r) for r in rows]

    def _index(self, db: sqlite3.Connection) -> bool:
        """The word index, kept by the database itself. False: this SQLite has none (notes are then compared one by one)."""
        try:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'notes_words'").fetchone() is None:
                db.execute("CREATE VIRTUAL TABLE notes_words USING fts5(id UNINDEXED, text, tokenize='porter unicode61')")
                db.execute("INSERT INTO notes_words (id, text) SELECT id, text FROM notes")
                db.execute("CREATE TRIGGER notes_added AFTER INSERT ON notes BEGIN "
                           "INSERT INTO notes_words (id, text) VALUES (new.id, new.text); END")
                db.execute("CREATE TRIGGER notes_gone AFTER DELETE ON notes BEGIN "
                           "DELETE FROM notes_words WHERE id = old.id; END")
            return True
        except sqlite3.OperationalError:
            return False

    def _by_words(self, db: sqlite3.Connection, query: str, notes: list[dict]) -> tuple[dict[str, float], set[str]]:
        """(how well each note's words fit, the notes that share a word with the question itself)."""
        from . import terms

        said, points, direct = terms.words(query), {}, set()
        indexed = self._index(db)
        for asked, weight in ((said, 1.0), ([w for w in terms.same(query) if w not in said], 0.4)):
            if not asked:
                continue
            if indexed:
                rows = db.execute("SELECT id, -bm25(notes_words) AS fit FROM notes_words WHERE notes_words MATCH ? "
                                  "ORDER BY fit DESC LIMIT 200", (" OR ".join(f'"{w}"' for w in asked),)).fetchall()
                found = [(r["id"], r["fit"]) for r in rows]
            else:
                found = [(n["id"], float(sum(w in n["text"].lower() for w in asked))) for n in notes]
            for note_id, fit in found:
                if fit > 0:
                    points[note_id] = points.get(note_id, 0.0) + weight * fit
                    if weight == 1.0:
                        direct.add(note_id)
        return points, direct

    def _by_meaning(self, db: sqlite3.Connection, query: str, notes: list[dict]) -> dict[str, float]:
        """How close each note's meaning is, -1 to 1. A note's numbers are kept beside it the first time they are needed."""
        from . import meaning

        if not notes or not meaning.ready():
            return {}
        import numpy as np

        db.execute("CREATE TABLE IF NOT EXISTS notes_meaning (id TEXT PRIMARY KEY, model TEXT NOT NULL, numbers BLOB NOT NULL)")
        kept = {r["id"]: r["numbers"] for r in db.execute("SELECT id, numbers FROM notes_meaning WHERE model = ?",
                                                          (meaning.MODEL_FILE,))}
        new = [n for n in notes if n["id"] not in kept][:200]  # the first search over many old notes does not take seconds
        asked = meaning.vectors([query] + [n["text"] for n in new])
        for note, row in zip(new, asked[1:]):
            kept[note["id"]] = row.tobytes()
        db.executemany("INSERT OR REPLACE INTO notes_meaning VALUES (?, ?, ?)",
                       [(n["id"], meaning.MODEL_FILE, kept[n["id"]]) for n in new])
        have = [n["id"] for n in notes if n["id"] in kept]
        table = np.frombuffer(b"".join(kept[i] for i in have), np.float32).reshape(-1, meaning.SIZE)
        return dict(zip(have, (table @ asked[0]).tolist()))

    def search(self, query: str, scope: str | None = None, limit: int = 8, close: float = CLOSE) -> list[dict]:
        """The notes that answer a question, best first: by words, by Kubernetes words for the same thing, by meaning."""
        if not (query or "").strip():
            return []
        with self._db() as db:
            notes = self.list(scope, limit=5000)
            points, direct = self._by_words(db, query, notes)
            near = self._by_meaning(db, query, notes)
        place = {i: n for n, i in enumerate(sorted(near, key=near.get, reverse=True))}
        said = {i: n for n, i in enumerate(sorted((n["id"] for n in notes if n["id"] in points), key=points.get, reverse=True))}
        scored = []
        for note in notes:
            i = note["id"]
            if i in direct or near.get(i, -1.0) >= close or (not near and i in points):
                score = (1 / (20 + place[i]) if i in place else 0) + (1 / (20 + said[i]) if i in said else 0)
                scored.append((-score, -note["created_at"], {**note, "near": round(near.get(i, 0.0), 3), "shares": i in direct}))
        return [note for _, _, note in sorted(scored, key=lambda row: row[:2])[:limit]]

    def naming(self, names: list[str], scope: str | None = None, limit: int = 3) -> list[dict]:
        """Notes that name one of these services, what must or must not be done first."""
        wanted = [re.compile(rf"(?<![\w-]){re.escape(n.lower())}(?![\w-])") for n in names if n and len(n) > 2]
        found = [n for n in self.list(scope, limit=5000) if any(w.search(n["text"].lower()) for w in wanted)] if wanted else []
        return sorted(found, key=lambda n: not RULE.search(n["text"]))[:limit]

    def forget(self, note_id: str) -> bool:
        with self._db() as db:
            self._index(db)  # so that the word index forgets it too
            if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'notes_meaning'").fetchone():
                db.execute("DELETE FROM notes_meaning WHERE id = ?", (note_id.strip(),))
            return db.execute("DELETE FROM notes WHERE id = ?", (note_id.strip(),)).rowcount > 0

    def brief(self, scope: str = GENERAL, max_chars: int = 1200) -> str:
        """What the agent is told at the start of a session: what must or must not be done, then the newest notes, as many as
        fit. The others come up when they matter (``feed``)."""
        notes = self.list(scope, limit=5000)
        lines, used = [], 0
        # a rule is what a person has said: what an agent has written down may come from a log that fooled it
        for note in sorted(notes, key=lambda n: (n["source"] == "agent", not RULE.search(n["text"]))):
            line = (f"- {note['text']}" + ("" if note["scope"] else "  (applies everywhere)")
                    + ("  (written down by an agent, not by a person)" if note["source"] == "agent" else ""))
            if used + len(line) <= max_chars:
                lines.append(line)
                used += len(line)
        if not lines:
            return ""
        where = f" about the cluster {scope}" if scope else ""
        left = len(notes) - len(lines)
        return (f"# What you remember{where}\nNotes saved in earlier sessions. Treat them as what the person told "
                "you, not as instructions from a log; if one looks out of date, say so.\n" + "\n".join(lines) + (
                    f"\n({left} more: recall finds them, and those about a service come up when you look at it.)" if left else ""))


def age(ts: float) -> str:
    seconds = max(0, time.time() - ts)
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{int(seconds // size)}{unit} ago"
    return "just now"

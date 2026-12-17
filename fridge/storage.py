import os
import sqlite3
from dataclasses import dataclass, field
from datetime import date, time

MAX_REMINDERS = 12
MAX_DAYS_BEFORE = 30


@dataclass
class Reminder:
    days_before: int  # 0 = on the day itself
    at: time          # local time (naive, interpreted in the configured timezone)

    def to_json(self) -> dict:
        return {"days_before": self.days_before, "at": self.at.strftime("%H:%M")}


@dataclass
class Event:
    id: int
    name: str
    emoji: str = "📅"
    message: str = ""         # optional custom text, replaces the default sentence
    weekday: int | None = None  # 0 = Monday … 6 = Sunday: only highlighted in the calendar
    reminders: list[Reminder] = field(default_factory=list)

    def to_json(self) -> dict:
        return {
            "id": self.id, "name": self.name, "emoji": self.emoji, "message": self.message,
            "weekday": self.weekday, "reminders": [r.to_json() for r in self.reminders],
        }


class Store:
    """Events, their reminders and who is on duty each day (SQLite)."""

    def __init__(self, path: str, default_times: list[time]):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self._db = sqlite3.connect(path)
        self._db.execute("PRAGMA foreign_keys = ON")
        self._migrate(default_times)

    def _migrate(self, default_times: list[time]) -> None:
        db = self._db
        with db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS events ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " name TEXT NOT NULL,"
                " emoji TEXT NOT NULL DEFAULT '📅',"
                " message TEXT NOT NULL DEFAULT '',"
                " weekday INTEGER)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS reminders ("
                " event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,"
                " days_before INTEGER NOT NULL,"
                " at TEXT NOT NULL,"
                " PRIMARY KEY (event_id, days_before, at))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS sent ("
                " event_id INTEGER NOT NULL,"
                " target_day TEXT NOT NULL,"
                " days_before INTEGER NOT NULL,"
                " at TEXT NOT NULL,"
                " PRIMARY KEY (event_id, target_day, days_before, at))"
            )
            columns = [row[1] for row in db.execute("PRAGMA table_info(duties)")]
            legacy = bool(columns) and "event_id" not in columns
            if legacy:  # v1 schema: duties(day, user_id), fridge only
                db.execute("ALTER TABLE duties RENAME TO duties_v1")
            db.execute(
                "CREATE TABLE IF NOT EXISTS duties ("
                " event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,"
                " day TEXT NOT NULL,"
                " user_id INTEGER NOT NULL,"
                " PRIMARY KEY (event_id, day, user_id))"
            )
            if db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0:
                times = default_times or [time(9)]
                event_id = db.execute(
                    "INSERT INTO events (name, emoji, message, weekday) VALUES ('Fridge', '🧊', ?, 4)",
                    ("you're on fridge cleaning duty",),
                ).lastrowid
                db.executemany(
                    "INSERT INTO reminders (event_id, days_before, at) VALUES (?, 0, ?)",
                    [(event_id, t.strftime("%H:%M")) for t in times],
                )
                if legacy:
                    db.execute(
                        "INSERT INTO duties (event_id, day, user_id) SELECT ?, day, user_id FROM duties_v1",
                        (event_id,),
                    )
            if legacy:
                db.execute("DROP TABLE duties_v1")

    # --- Events ---------------------------------------------------------------

    def _load(self, rows) -> list[Event]:
        events = [Event(id=r[0], name=r[1], emoji=r[2], message=r[3], weekday=r[4]) for r in rows]
        by_id = {e.id: e for e in events}
        for event_id, days_before, at in self._db.execute(
            "SELECT event_id, days_before, at FROM reminders ORDER BY days_before DESC, at"
        ):
            if event_id in by_id:
                by_id[event_id].reminders.append(Reminder(days_before, time.fromisoformat(at)))
        return events

    def list_events(self) -> list[Event]:
        return self._load(self._db.execute("SELECT id, name, emoji, message, weekday FROM events ORDER BY id"))

    def get_event(self, event_id: int) -> Event | None:
        events = self._load(
            self._db.execute("SELECT id, name, emoji, message, weekday FROM events WHERE id = ?", (event_id,))
        )
        return events[0] if events else None

    def save_event(self, event_id: int | None, name: str, emoji: str, message: str,
                   weekday: int | None, reminders: list[Reminder]) -> int:
        """Create (event_id=None) or update an event and replace its reminders."""
        with self._db:
            if event_id is None:
                event_id = self._db.execute(
                    "INSERT INTO events (name, emoji, message, weekday) VALUES (?, ?, ?, ?)",
                    (name, emoji, message, weekday),
                ).lastrowid
            else:
                self._db.execute(
                    "UPDATE events SET name = ?, emoji = ?, message = ?, weekday = ? WHERE id = ?",
                    (name, emoji, message, weekday, event_id),
                )
                self._db.execute("DELETE FROM reminders WHERE event_id = ?", (event_id,))
            self._db.executemany(
                "INSERT OR IGNORE INTO reminders (event_id, days_before, at) VALUES (?, ?, ?)",
                [(event_id, r.days_before, r.at.strftime("%H:%M")) for r in reminders],
            )
        return event_id

    def delete_event(self, event_id: int) -> None:
        with self._db:
            for table in ("duties", "reminders", "sent"):
                self._db.execute(f"DELETE FROM {table} WHERE event_id = ?", (event_id,))
            self._db.execute("DELETE FROM events WHERE id = ?", (event_id,))

    # --- Duties ---------------------------------------------------------------

    def get(self, event_id: int, day: date) -> set[int]:
        rows = self._db.execute(
            "SELECT user_id FROM duties WHERE event_id = ? AND day = ?", (event_id, day.isoformat())
        )
        return {row[0] for row in rows}

    def get_range(self, event_id: int, start: date, end: date) -> dict[str, list[int]]:
        rows = self._db.execute(
            "SELECT day, user_id FROM duties WHERE event_id = ? AND day BETWEEN ? AND ? ORDER BY day",
            (event_id, start.isoformat(), end.isoformat()),
        )
        result: dict[str, list[int]] = {}
        for day, user_id in rows:
            result.setdefault(day, []).append(user_id)
        return result

    def export_range(self, start: date, end: date, event_ids: list[int]) -> list[tuple[str, int, int]]:
        """(day, event_id, user_id) rows between two dates, sorted by day then event."""
        if not event_ids:
            return []
        marks = ",".join("?" * len(event_ids))
        rows = self._db.execute(
            f"SELECT day, event_id, user_id FROM duties WHERE day BETWEEN ? AND ? "
            f"AND event_id IN ({marks}) ORDER BY day, event_id, user_id",
            (start.isoformat(), end.isoformat(), *event_ids),
        )
        return rows.fetchall()

    def set(self, event_id: int, day: date, user_ids: set[int]) -> None:
        with self._db:
            self._db.execute("DELETE FROM duties WHERE event_id = ? AND day = ?", (event_id, day.isoformat()))
            self._db.executemany(
                "INSERT INTO duties (event_id, day, user_id) VALUES (?, ?, ?)",
                [(event_id, day.isoformat(), uid) for uid in user_ids],
            )

    # --- Reminder log (avoids duplicates, survives restarts) ----------------------

    def claim_reminder(self, event_id: int, target_day: date, days_before: int, at: time) -> bool:
        """Mark a reminder as sent; False if it already was."""
        with self._db:
            cursor = self._db.execute(
                "INSERT OR IGNORE INTO sent (event_id, target_day, days_before, at) VALUES (?, ?, ?, ?)",
                (event_id, target_day.isoformat(), days_before, at.strftime("%H:%M")),
            )
        return cursor.rowcount == 1

    def prune_sent(self, before: date) -> None:
        with self._db:
            self._db.execute("DELETE FROM sent WHERE target_day < ?", (before.isoformat(),))

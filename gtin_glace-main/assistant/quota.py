import math
import sqlite3
import time
from contextlib import closing
from datetime import datetime, time as clock_time, timedelta
from zoneinfo import ZoneInfo


PACIFIC = ZoneInfo("America/Los_Angeles")


def pacific_reset(now):
    tomorrow = datetime.fromtimestamp(now, PACIFIC).date() + timedelta(days=1)
    return datetime.combine(tomorrow, clock_time.min, PACIFIC).timestamp()


class Quota:
    def __init__(self, settings):
        self.settings = settings

    def connect(self):
        path = self.settings.quota_path
        path.parent.mkdir(parents=True, exist_ok=True)
        return sqlite3.connect(path, timeout=2)

    def reserve(self, session_id, request_id):
        now = time.time()
        today = datetime.fromtimestamp(now, PACIFIC).date().isoformat()
        with closing(self.connect()) as conn, conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS calls (
                    session_id TEXT NOT NULL, request_id TEXT NOT NULL,
                    started REAL NOT NULL, day TEXT NOT NULL, lease_until REAL NOT NULL,
                    PRIMARY KEY (session_id, request_id)
                );
                CREATE TABLE IF NOT EXISTS provider_cooldown (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    expires REAL NOT NULL, reason TEXT NOT NULL
                );
            """)
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM calls WHERE started < ?", (now - 172800,))
            if conn.execute(
                "SELECT 1 FROM calls WHERE session_id = ? AND request_id = ?",
                (session_id, request_id),
            ).fetchone():
                return "duplicate", 0
            if conn.execute(
                "SELECT 1 FROM calls WHERE session_id = ? AND lease_until > ?", (session_id, now)
            ).fetchone():
                return "busy", 2
            cooldown = conn.execute(
                "SELECT expires, reason FROM provider_cooldown WHERE expires > ?", (now,)
            ).fetchone()
            if cooldown:
                return cooldown[1], math.ceil(cooldown[0] - now)
            rows = conn.execute(
                "SELECT session_id, started, day FROM calls WHERE day = ? OR started > ? "
                "ORDER BY started DESC", (today, now - 60)
            ).fetchall()
            settings = self.settings
            blocked_until = now
            for group, rpm, rpd in (
                (rows, settings.global_rpm, settings.global_rpd),
                ([row for row in rows if row[0] == session_id], settings.session_rpm, settings.session_rpd),
            ):
                if sum(row[2] == today for row in group) >= rpd:
                    blocked_until = max(blocked_until, pacific_reset(now))
                if len(group) >= rpm and group[rpm - 1][1] > now - 60:
                    blocked_until = max(blocked_until, group[rpm - 1][1] + 60)
            if blocked_until > now:
                return "quota", math.ceil(blocked_until - now)
            conn.execute(
                "INSERT INTO calls VALUES (?, ?, ?, ?, ?)",
                (session_id, request_id, now, today, now + 2 * settings.timeout + 15),
            )
        return None, 0

    def release(self, session_id, request_id, cooldown=None):
        with closing(self.connect()) as conn, conn:
            conn.execute(
                "UPDATE calls SET lease_until = 0 WHERE session_id = ? AND request_id = ?",
                (session_id, request_id),
            )
            if cooldown:
                delay, reason = cooldown
                conn.execute(
                    "INSERT INTO provider_cooldown VALUES (1, ?, ?) "
                    "ON CONFLICT(id) DO UPDATE SET expires = excluded.expires, reason = excluded.reason "
                    "WHERE excluded.expires > provider_cooldown.expires",
                    (time.time() + delay, reason),
                )

"""
Free daily tries of a feature a plan doesn't include (tiers.DAILY_TRIES): Basic's 3 AI Stock Finder questions a day.

The server counts them per account and day in the database, so they can't be got round from the browser. A try is taken
before the question is answered and given back if answering it fails, so a failed answer doesn't use one up. The day
starts at midnight UK time.

    take(user_id, feature, limit)  -> (True, tries left after this one) or (False, 0)
    give_back(user_id, feature)    after a failed answer
    left(user_id, feature, limit)  for the page
"""
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

DAY_ZONE = ZoneInfo("Europe/London")
RESETS = "midnight UK time"

TABLE = """CREATE TABLE IF NOT EXISTS ai_daily_tries (
    user_id INT NOT NULL,
    day DATE NOT NULL,
    feature VARCHAR(40) NOT NULL,
    used INT NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, day, feature)
)"""


def today(now=None):
    return (now or datetime.now(DAY_ZONE)).astimezone(DAY_ZONE).date()


class MySQLStore:
    def __init__(self):
        self._ready = False
        self._lock = threading.Lock()

    def _run(self, work):
        import dbpool
        with dbpool.borrow() as conn:
            if not self._ready:
                with self._lock:
                    if not self._ready:
                        conn.cursor().execute(TABLE)
                        conn.commit()
                        self._ready = True
            return work(conn)

    def take(self, user_id, day, feature, limit):
        """One more try if fewer than `limit` were used: the number used now, or None when none are left."""
        def work(conn):
            cur = conn.cursor()
            for _ in range(2):                               # a second pass covers two first tries of the day at once
                cur.execute("UPDATE ai_daily_tries SET used = used + 1 WHERE user_id = %s AND day = %s AND feature = %s AND used < %s",
                            (user_id, day, feature, limit))
                if cur.rowcount == 1:
                    break
                cur.execute("INSERT IGNORE INTO ai_daily_tries (user_id, day, feature, used) VALUES (%s, %s, %s, 1)",
                            (user_id, day, feature))
                if cur.rowcount == 1:
                    break
                cur.execute("SELECT used FROM ai_daily_tries WHERE user_id = %s AND day = %s AND feature = %s", (user_id, day, feature))
                row = cur.fetchone()
                if row and row[0] >= limit:
                    conn.commit()
                    return None
            else:
                conn.commit()
                return None
            conn.commit()
            cur.execute("SELECT used FROM ai_daily_tries WHERE user_id = %s AND day = %s AND feature = %s", (user_id, day, feature))
            return cur.fetchone()[0]
        return self._run(work)

    def give_back(self, user_id, day, feature):
        def work(conn):
            cur = conn.cursor()
            cur.execute("UPDATE ai_daily_tries SET used = used - 1 WHERE user_id = %s AND day = %s AND feature = %s AND used > 0",
                        (user_id, day, feature))
            conn.commit()
        return self._run(work)

    def used(self, user_id, day, feature):
        def work(conn):
            cur = conn.cursor()
            cur.execute("SELECT used FROM ai_daily_tries WHERE user_id = %s AND day = %s AND feature = %s", (user_id, day, feature))
            row = cur.fetchone()
            return row[0] if row else 0
        return self._run(work)


class MemoryStore:
    """For tests."""
    def __init__(self):
        self.rows = {}

    def take(self, user_id, day, feature, limit):
        k = (user_id, day, feature)
        if self.rows.get(k, 0) >= limit:
            return None
        self.rows[k] = self.rows.get(k, 0) + 1
        return self.rows[k]

    def give_back(self, user_id, day, feature):
        k = (user_id, day, feature)
        self.rows[k] = max(0, self.rows.get(k, 0) - 1)

    def used(self, user_id, day, feature):
        return self.rows.get((user_id, day, feature), 0)


store = MySQLStore()


def take(user_id, feature, limit, now=None):
    used = store.take(int(user_id), today(now), feature, int(limit))
    return (False, 0) if used is None else (True, max(0, int(limit) - used))


def give_back(user_id, feature, now=None):
    store.give_back(int(user_id), today(now), feature)


def left(user_id, feature, limit, now=None):
    return max(0, int(limit) - store.used(int(user_id), today(now), feature))

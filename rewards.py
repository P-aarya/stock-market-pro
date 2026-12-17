"""
Invite rewards as points (the invite links and who invited whom are in referrals.py).

The rule (RULE below, changed in the Admin Center; each rule has a start date, and the one in force when a purchase is paid is
the one used):
  * When someone who joined with a member's invite link makes their FIRST purchase of a plan (Stripe's first bill of a new
    subscription, paid), they get friend_pct (10%) of what they paid as points, and the member who invited them gets
    inviter_pct (10%). Only the first purchase counts; later bills give nothing.
  * 1 point = $1 off a plan (POINT_VALUE). Points are kept in hundredths, so 10% of $9.99 is exactly 1.00 point (rounded to the
    nearest hundredth).
  * Each person has ONE points balance with ONE "use by" date. Their first points set it to first_months (3) months ahead;
    points they get later never shorten it, and always leave at least later_months (1) month to use them. On that date
    whatever is left expires.
  * Points are used, as many as the person likes, to take money off a plan they buy (redeem). Taking them off the price at
    Stripe checkout is billing.start_points_checkout, for whoever looks after payments.

Every change to a balance is a line in reward_ledger (before, change, after, when, why), like a bank statement.

One SQL store, two databases: MySQL on the server (dbpool) and SQLite in memory for tests (SQLiteStore). The few words that
differ (INSERT IGNORE, FOR UPDATE, placeholders) are translated in _sql.
"""
import calendar
import logging
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal

log = logging.getLogger("rewards")

POINT_VALUE = 1                  # US dollars per point
RULE = {"inviter_pct": 10, "friend_pct": 10, "first_months": 3, "later_months": 1}     # the first rule, until an admin changes it
LIMITS = {"inviter_pct": (0, 50), "friend_pct": (0, 50), "first_months": (1, 24), "later_months": (1, 24)}

MYSQL_TABLES = (
    """CREATE TABLE IF NOT EXISTS reward_rules (
        id INT AUTO_INCREMENT PRIMARY KEY,
        inviter_pct DECIMAL(5,2) NOT NULL, friend_pct DECIMAL(5,2) NOT NULL,
        first_months INT NOT NULL, later_months INT NOT NULL,
        starts_at INT NOT NULL, ends_at INT NULL, created_by INT NULL, created_at INT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS reward_purchases (
        friend_id INT NOT NULL PRIMARY KEY,
        referrer_id INT NOT NULL, rule_id INT NOT NULL, invoice_id VARCHAR(80) NOT NULL UNIQUE,
        plan_name VARCHAR(60) NOT NULL, amount_cents INT NOT NULL,
        friend_points INT NOT NULL, inviter_points INT NOT NULL,
        friend_given TINYINT NOT NULL, inviter_given TINYINT NOT NULL,
        joined_at INT NOT NULL, bought_at INT NOT NULL,
        INDEX (referrer_id)
    )""",
    """CREATE TABLE IF NOT EXISTS reward_accounts (
        user_id INT NOT NULL PRIMARY KEY,
        balance INT NOT NULL DEFAULT 0, use_by INT NULL, first_at INT NULL,
        earned INT NOT NULL DEFAULT 0, used INT NOT NULL DEFAULT 0, expired INT NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS reward_ledger (
        id INT AUTO_INCREMENT PRIMARY KEY,
        user_id INT NOT NULL, kind VARCHAR(10) NOT NULL, points INT NOT NULL, before_points INT NOT NULL, after_points INT NOT NULL,
        detail VARCHAR(255) NOT NULL, ref VARCHAR(80) NULL, at INT NOT NULL,
        INDEX (user_id, id)
    )""",
    """CREATE TABLE IF NOT EXISTS reward_redemptions (
        id INT AUTO_INCREMENT PRIMARY KEY,
        user_id INT NOT NULL, ref VARCHAR(80) NOT NULL UNIQUE, points INT NOT NULL,
        plan_name VARCHAR(60) NOT NULL, price_cents INT NOT NULL, paid_cents INT NOT NULL,
        status VARCHAR(10) NOT NULL, at INT NOT NULL,
        INDEX (user_id)
    )""",
)
SQLITE_TABLES = tuple(t.replace("INT AUTO_INCREMENT PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT")
                      .replace(",\n        INDEX (referrer_id)", "").replace(",\n        INDEX (user_id, id)", "")
                      .replace(",\n        INDEX (user_id)", "") for t in MYSQL_TABLES)


# ── amounts ──

def pts(hundredths):
    """Stored hundredths of a point -> the number people see (Decimal with two places)."""
    return (Decimal(int(hundredths or 0)) / 100).quantize(Decimal("0.01"))


def show(hundredths):
    return f"{pts(hundredths):,.2f}"


def share(amount_cents, pct):
    """`pct` percent of a payment, in hundredths of a point (1 point = POINT_VALUE dollars), rounded to the nearest hundredth."""
    value = Decimal(int(amount_cents)) * Decimal(str(pct)) / Decimal(100) / Decimal(POINT_VALUE)
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def add_months(ts, months):
    """The same day `months` calendar months later (31 Jan + 1 month = 28/29 Feb), same time of day, UTC."""
    d = datetime.fromtimestamp(int(ts), timezone.utc)
    m = d.month - 1 + int(months)
    year, month = d.year + m // 12, m % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return int(d.replace(year=year, month=month, day=day).timestamp())


def next_use_by(account, now, rule):
    """The "use by" date after points are added: first points -> first_months ahead; later -> never earlier than it was (while
    there are points left), and at least later_months ahead."""
    if not account or account.get("first_at") is None:
        return add_months(now, rule["first_months"])
    floor = add_months(now, rule["later_months"])
    current = account.get("use_by") if (account.get("balance") or 0) > 0 and (account.get("use_by") or 0) > now else 0
    return max(current or 0, floor)


# ── the store ──

class _Store:
    """The SQL, written once. Subclasses give a connection (`_conn`) and the dialect."""
    sqlite = False

    def __init__(self):
        self._ready = False
        self._init_lock = threading.Lock()

    def _sql(self, sql):
        if self.sqlite:
            sql = sql.replace("INSERT IGNORE", "INSERT OR IGNORE").replace(" FOR UPDATE", "").replace("%s", "?")
        return sql

    @contextmanager
    def tx(self):
        """One transaction: everything inside commits together, or not at all."""
        with self._conn() as conn:
            if not self._ready:
                with self._init_lock:
                    if not self._ready:
                        cur = conn.cursor()
                        for t in (SQLITE_TABLES if self.sqlite else MYSQL_TABLES):
                            cur.execute(t)
                        conn.commit()
                        self._ready = True
            run = _Run(self, conn)
            try:
                yield run
                conn.commit()
            except Exception:
                conn.rollback()
                raise


class _Run:
    def __init__(self, store, conn):
        self.store, self.conn = store, conn

    def _cur(self):
        return self.conn.cursor(dictionary=True) if not self.store.sqlite else self.conn.cursor()

    def all(self, sql, args=()):
        cur = self._cur()
        cur.execute(self.store._sql(sql), tuple(args))
        rows = cur.fetchall()
        if self.store.sqlite:
            names = [d[0] for d in cur.description]
            rows = [dict(zip(names, r)) for r in rows]
        return [{k: (int(v) if isinstance(v, Decimal) and v == int(v) else float(v) if isinstance(v, Decimal) else v) for k, v in r.items()} for r in rows]

    def one(self, sql, args=()):
        rows = self.all(sql, args)
        return rows[0] if rows else None

    def run(self, sql, args=()):
        cur = self.conn.cursor()
        cur.execute(self.store._sql(sql), tuple(args))
        return cur.rowcount, cur.lastrowid


class MySQLStore(_Store):
    @contextmanager
    def _conn(self):
        import dbpool
        with dbpool.borrow() as conn:
            yield conn


class SQLiteStore(_Store):
    """For tests: the same SQL in an in-memory SQLite database. One transaction at a time, like row locks would allow."""
    sqlite = True

    def __init__(self):
        super().__init__()
        self._db = sqlite3.connect(":memory:", check_same_thread=False)
        self._lock = threading.RLock()

    @contextmanager
    def _conn(self):
        with self._lock:
            yield self._db


store = MySQLStore()


def _retrying(work, attempts=8):
    """Run a transaction; if the database picks it to give way to another one (a deadlock or a lock wait), run it again after
    a short, slightly random pause."""
    import random
    for attempt in range(attempts):
        try:
            return work()
        except Exception as e:                       # noqa: BLE001
            if getattr(e, "errno", None) not in (1213, 1205) or attempt == attempts - 1:
                raise
            time.sleep(0.03 * (attempt + 1) + random.random() * 0.05)


def _open_accounts(*user_ids):
    """Make sure these balances exist, in a short transaction of their own, so the main one only locks rows that are there."""
    def work():
        with store.tx() as t:
            for uid in sorted(set(user_ids)):
                if not t.one("SELECT user_id FROM reward_accounts WHERE user_id = %s", (uid,)):
                    t.run("INSERT IGNORE INTO reward_accounts (user_id, balance, use_by, first_at, earned, used, expired) "
                          "VALUES (%s, 0, NULL, NULL, 0, 0, 0)", (uid,))
    _retrying(work)


# ── rules ──

def _rule_of(row):
    return {"id": row["id"], "inviter_pct": float(row["inviter_pct"]), "friend_pct": float(row["friend_pct"]),
            "first_months": int(row["first_months"]), "later_months": int(row["later_months"]),
            "starts_at": int(row["starts_at"]), "ends_at": row["ends_at"], "created_at": row["created_at"]}


def _ensure_rule(t, now):
    if not t.one("SELECT id FROM reward_rules LIMIT 1"):
        t.run("INSERT INTO reward_rules (inviter_pct, friend_pct, first_months, later_months, starts_at, ends_at, created_by, created_at) "
              "VALUES (%s, %s, %s, %s, %s, NULL, NULL, %s)", (RULE["inviter_pct"], RULE["friend_pct"], RULE["first_months"], RULE["later_months"], 0, now))


def _rule_at(t, when):
    _ensure_rule(t, when)
    row = t.one("SELECT * FROM reward_rules WHERE starts_at <= %s AND (ends_at IS NULL OR ends_at > %s) ORDER BY starts_at DESC, id DESC LIMIT 1", (when, when))
    return _rule_of(row) if row else None


def rule_now(now=None):
    now = int(now or time.time())
    with store.tx() as t:
        return _rule_at(t, now)


def rules(now=None):
    """Every rule, newest first, each marked in use / coming / ended."""
    now = int(now or time.time())
    with store.tx() as t:
        _ensure_rule(t, now)
        out = [_rule_of(r) for r in t.all("SELECT * FROM reward_rules ORDER BY starts_at DESC, id DESC")]
    for r in out:
        r["state"] = "coming" if r["starts_at"] > now else "ended" if r["ends_at"] is not None and r["ends_at"] <= now else "in use"
    return out


def set_rule(values, starts_at, admin_id, now=None):
    """A new rule from `starts_at` (now or later). The rule in force until then ends at that moment; a rule that hadn't started
    yet is replaced. Raises ValueError with a plain message when a value is out of range."""
    now = int(now or time.time())
    starts_at = max(int(starts_at or now), now)
    clean = {}
    for key, (low, high) in LIMITS.items():
        try:
            v = float(values.get(key))
        except (TypeError, ValueError):
            raise ValueError(f"Please fill in {key.replace('_', ' ')}.")
        if not low <= v <= high or (key.endswith("months") and v != int(v)):
            raise ValueError({"inviter_pct": f"The inviter's share must be between {low}% and {high}%.",
                              "friend_pct": f"The friend's share must be between {low}% and {high}%.",
                              "first_months": f"How long first points last must be {low} to {high} whole months.",
                              "later_months": f"How long later points last must be {low} to {high} whole months."}[key])
        clean[key] = int(v) if key.endswith("months") else round(v, 2)
    with store.tx() as t:
        _ensure_rule(t, now)
        t.run("DELETE FROM reward_rules WHERE starts_at > %s", (now,))                        # a planned rule is replaced
        t.run("UPDATE reward_rules SET ends_at = %s WHERE ends_at IS NULL OR ends_at > %s", (starts_at, starts_at))
        t.run("INSERT INTO reward_rules (inviter_pct, friend_pct, first_months, later_months, starts_at, ends_at, created_by, created_at) "
              "VALUES (%s, %s, %s, %s, %s, NULL, %s, %s)", (clean["inviter_pct"], clean["friend_pct"], clean["first_months"], clean["later_months"],
                                                        starts_at, admin_id, now))
    return rules(now)


# ── balances ──

def _account(t, user_id, now, lock=False):
    """The account, after letting anything past its "use by" date expire (with a statement line)."""
    acc = t.one("SELECT * FROM reward_accounts WHERE user_id = %s" + (" FOR UPDATE" if lock else ""), (user_id,))
    if not acc:
        t.run("INSERT IGNORE INTO reward_accounts (user_id, balance, use_by, first_at, earned, used, expired) VALUES (%s, 0, NULL, NULL, 0, 0, 0)", (user_id,))
        acc = t.one("SELECT * FROM reward_accounts WHERE user_id = %s" + (" FOR UPDATE" if lock else ""), (user_id,))
    if acc["balance"] > 0 and acc["use_by"] is not None and acc["use_by"] <= now:
        _line(t, user_id, "expired", -acc["balance"], acc["balance"], 0, "Points not used by their date expired", None, acc["use_by"])
        t.run("UPDATE reward_accounts SET balance = 0, expired = expired + %s WHERE user_id = %s", (acc["balance"], user_id))
        acc.update(expired=acc["expired"] + acc["balance"], balance=0)
    return acc


def _line(t, user_id, kind, change, before, after, detail, ref, at):
    t.run("INSERT INTO reward_ledger (user_id, kind, points, before_points, after_points, detail, ref, at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
          (user_id, kind, change, before, after, detail[:255], ref, at))


def _credit(t, user_id, points, rule, detail, ref, now):
    acc = _account(t, user_id, now, lock=True)
    use_by = next_use_by(acc, now, rule)
    after = acc["balance"] + points
    t.run("UPDATE reward_accounts SET balance = %s, use_by = %s, first_at = COALESCE(first_at, %s), earned = earned + %s WHERE user_id = %s",
          (after, use_by, now, points, user_id))
    _line(t, user_id, "earned", points, acc["balance"], after, detail, ref, now)


def expire_due(now=None):
    """Let every balance past its date expire (the Admin Center's totals call this, so they are always current)."""
    now = int(now or time.time())
    with store.tx() as t:
        due = [r["user_id"] for r in t.all("SELECT user_id FROM reward_accounts WHERE balance > 0 AND use_by IS NOT NULL AND use_by <= %s", (now,))]
        for uid in due:
            _account(t, uid, now, lock=True)
    return len(due)


def account(user_id, now=None):
    now = int(now or time.time())
    _open_accounts(user_id)
    with store.tx() as t:
        acc = _account(t, user_id, now, lock=True)
        history = t.all("SELECT * FROM reward_ledger WHERE user_id = %s ORDER BY id DESC LIMIT 100", (user_id,))
    return acc, history


# ── a referred friend's first purchase ──

def first_purchase(friend_id, referrer_id, invoice_id, plan_name, amount_cents, friend_ok, referrer_ok, joined_at, friend_name="",
                   now=None):
    """The friend's first plan bill was paid: give both people their share as points, once. Returns the purchase row or None
    (already done, nothing paid, or no rule in force)."""
    now = int(now or time.time())
    amount_cents = int(amount_cents or 0)
    if amount_cents <= 0 or not invoice_id:
        return None
    _open_accounts(friend_id, referrer_id)

    def work():
        with store.tx() as t:
            rule = _rule_at(t, now)
            if not rule:
                return None
            fp, ip = share(amount_cents, rule["friend_pct"]), share(amount_cents, rule["inviter_pct"])
            done, _ = t.run("INSERT IGNORE INTO reward_purchases (friend_id, referrer_id, rule_id, invoice_id, plan_name, amount_cents, friend_points, "
                            "inviter_points, friend_given, inviter_given, joined_at, bought_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                            (friend_id, referrer_id, rule["id"], invoice_id, plan_name[:60], amount_cents, fp, ip, int(bool(friend_ok and fp)),
                             int(bool(referrer_ok and ip)), int(joined_at or now), now))
            if done != 1:
                return None
            money = f"${amount_cents / 100:,.2f}"
            # lock the two accounts in a fixed order (lowest id first), so two purchases at once can't wait on each other forever
            for uid in sorted({friend_id, referrer_id}):
                if uid == friend_id and friend_ok and fp:
                    _credit(t, friend_id, fp, rule, f"Your first plan ({plan_name}, {money})", invoice_id, now)
                if uid == referrer_id and referrer_ok and ip:
                    who = friend_name or "Your friend"
                    _credit(t, referrer_id, ip, rule, f"{who} bought their first plan ({plan_name}, {money})", invoice_id, now)
            return t.one("SELECT * FROM reward_purchases WHERE friend_id = %s", (friend_id,))
    return _retrying(work)


# ── using points ──

class RewardError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message, self.status = message, status


def quote(balance, price_cents, wanted):
    """How many points (hundredths) can go on a plan costing `price_cents`, and what is left to pay. `wanted`: points as typed
    ("5", "5.5") or "all"."""
    most = min(int(balance), int(price_cents) // POINT_VALUE)         # a hundredth of a point is worth POINT_VALUE cents
    if str(wanted).strip().lower() == "all":
        use = most
    else:
        try:
            use = int((Decimal(str(wanted)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        except Exception:                            # noqa: BLE001
            raise RewardError("Type how many points you'd like to use.")
        if use < 0:
            raise RewardError("Type how many points you'd like to use.")
        if use > balance:
            raise RewardError(f"You have {show(balance)} points.")
        use = min(use, most)
    off_cents = use * POINT_VALUE
    return {"points": use, "off_cents": off_cents, "pay_cents": int(price_cents) - off_cents}


def redeem(user_id, points, plan_name, price_cents, ref, now=None):
    """Take `points` (hundredths) off this person's balance for a purchase (`ref`: the Stripe checkout or invoice, used once).
    Raises RewardError if they don't have them. Returns the redemption row."""
    now = int(now or time.time())
    _open_accounts(user_id)

    def work():
        with store.tx() as t:
            if t.one("SELECT id FROM reward_redemptions WHERE ref = %s", (ref,)):
                return t.one("SELECT * FROM reward_redemptions WHERE ref = %s", (ref,))
            acc = _account(t, user_id, now, lock=True)
            q = quote(acc["balance"], price_cents, pts(points))
            if q["points"] <= 0:
                raise RewardError("You don't have points to use right now.", 409)
            after = acc["balance"] - q["points"]
            t.run("UPDATE reward_accounts SET balance = %s, used = used + %s WHERE user_id = %s", (after, q["points"], user_id))
            _line(t, user_id, "used", -q["points"], acc["balance"], after,
                  f"Used on {plan_name} (paid ${q['pay_cents'] / 100:,.2f} instead of ${int(price_cents) / 100:,.2f})", ref, now)
            t.run("INSERT INTO reward_redemptions (user_id, ref, points, plan_name, price_cents, paid_cents, status, at) VALUES (%s, %s, %s, %s, %s, %s, 'used', %s)",
                  (user_id, ref, q["points"], plan_name[:60], int(price_cents), q["pay_cents"], now))
            return t.one("SELECT * FROM reward_redemptions WHERE ref = %s", (ref,))
    return _retrying(work)


def give_back(ref, now=None):
    """A checkout that used points was not completed (it expired): put the points back. Returns True if anything was returned."""
    now = int(now or time.time())
    with store.tx() as t:
        red = t.one("SELECT * FROM reward_redemptions WHERE ref = %s FOR UPDATE", (ref,))
        if not red or red["status"] != "used":
            return False
        acc = _account(t, red["user_id"], now, lock=True)
        after = acc["balance"] + red["points"]
        t.run("UPDATE reward_accounts SET balance = %s, used = used - %s WHERE user_id = %s", (after, red["points"], red["user_id"]))
        t.run("UPDATE reward_redemptions SET status = 'returned' WHERE ref = %s", (ref,))
        _line(t, red["user_id"], "returned", red["points"], acc["balance"], after, "Points given back: the payment wasn't completed", ref, now)
    return True


# ── for the pages ──

def purchases(referrer_id=None):
    with store.tx() as t:
        if referrer_id is None:
            return t.all("SELECT * FROM reward_purchases ORDER BY bought_at DESC")
        return t.all("SELECT * FROM reward_purchases WHERE referrer_id = %s ORDER BY bought_at DESC", (referrer_id,))


def purchase_of(friend_id):
    with store.tx() as t:
        return t.one("SELECT * FROM reward_purchases WHERE friend_id = %s", (friend_id,))


def accounts():
    with store.tx() as t:
        return t.all("SELECT * FROM reward_accounts WHERE earned > 0 OR balance > 0 ORDER BY balance DESC, user_id")


def redemptions():
    with store.tx() as t:
        return t.all("SELECT * FROM reward_redemptions ORDER BY at DESC, id DESC")

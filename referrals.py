"""
Invite friends: every member has a personal link (/join/CODE). Someone who creates an account through it is that member's
referral, and both can earn a reward:

  * The new member gets REWARD ($10) at once, shown as locked. It unlocks when they have paid for PAID_MONTHS (3) months of any
    plan: each paid monthly bill counts once (Stripe's "invoice paid" message for a subscription's first or monthly bill).
  * The member who invited them gets REWARD at that same moment, for up to MAX_REWARDED (10) friends. Later friends still show
    in their list, without a reward.
  * Only new accounts count: an address that was already invited once (or invited itself) earns nothing again, and an account
    has to be approved and still open when its reward unlocks.

An unlocked reward is not yet money off anyone's bill. Until taking it off the next bill is done in Stripe (give_credit below,
for whoever looks after payments), an administrator gives it by hand in Stripe and then presses "Mark as given" in the Admin
Center, so it shows as given.

Nothing about a friend is stored before they sign up themselves; the link is shared by the member, never sent by us.
"""
import logging
import secrets
import threading
import time

log = logging.getLogger("referrals")

REWARD = 10                      # US dollars, for each of the two people
PAID_MONTHS = 3                  # monthly bills the new member pays before the rewards unlock
MAX_REWARDED = 10                # friends a member can be rewarded for
CODE_LETTERS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"      # no 0/O or 1/I/L, which get mixed up when typed
CODE_LENGTH = 6
COUNTED_BILLS = frozenset({"subscription_create", "subscription_cycle"})   # a plan's first bill and its monthly ones (not a mid-month change)

# friend_reward:   locked -> unlocked -> given          (cancelled: the account was closed before it unlocked)
# referrer_reward: waiting -> unlocked -> given          (over_limit: the member already had MAX_REWARDED; cancelled: account closed)
TABLES = (
    """CREATE TABLE IF NOT EXISTS referral_codes (
        user_id INT NOT NULL PRIMARY KEY,
        code VARCHAR(12) NOT NULL UNIQUE,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS referrals (
        id INT AUTO_INCREMENT PRIMARY KEY,
        referrer_id INT NOT NULL,
        friend_id INT NOT NULL UNIQUE,
        friend_email VARCHAR(255) NOT NULL UNIQUE,
        code VARCHAR(12) NOT NULL,
        joined_at INT NOT NULL,
        paid_months INT NOT NULL DEFAULT 0,
        unlocked_at INT NULL,
        friend_reward VARCHAR(12) NOT NULL DEFAULT 'locked',
        referrer_reward VARCHAR(12) NOT NULL DEFAULT 'waiting',
        friend_given_at INT NULL,
        referrer_given_at INT NULL,
        INDEX (referrer_id)
    )""",
    """CREATE TABLE IF NOT EXISTS referral_payments (
        invoice_id VARCHAR(80) NOT NULL PRIMARY KEY,
        friend_id INT NOT NULL,
        paid_at INT NOT NULL,
        INDEX (friend_id)
    )""",
)
FIELDS = ("id", "referrer_id", "friend_id", "friend_email", "code", "joined_at", "paid_months", "unlocked_at",
          "friend_reward", "referrer_reward", "friend_given_at", "referrer_given_at")


def new_code():
    return "".join(secrets.choice(CODE_LETTERS) for _ in range(CODE_LENGTH))


def clean_code(raw):
    """The code as typed or carried in a link, or "" if it can't be one."""
    code = str(raw or "").strip().upper()[:CODE_LENGTH + 2]
    return code if len(code) == CODE_LENGTH and all(c in CODE_LETTERS for c in code) else ""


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
                        cur = conn.cursor()
                        for sql in TABLES:
                            cur.execute(sql)
                        conn.commit()
                        self._ready = True
            try:
                return work(conn)
            except Exception:
                conn.rollback()
                raise

    @staticmethod
    def _row(row):
        return {k: row[k] for k in FIELDS} if row else None

    def code_of(self, user_id):
        def work(conn):
            cur = conn.cursor()
            cur.execute("SELECT code FROM referral_codes WHERE user_id = %s", (user_id,))
            row = cur.fetchone()
            return row[0] if row else None
        return self._run(work)

    def save_code(self, user_id, code):
        """True if saved; False if the code is taken (or the account already has one)."""
        def work(conn):
            cur = conn.cursor()
            cur.execute("INSERT IGNORE INTO referral_codes (user_id, code) VALUES (%s, %s)", (user_id, code))
            conn.commit()
            return cur.rowcount == 1
        return self._run(work)

    def owner_of(self, code):
        def work(conn):
            cur = conn.cursor()
            cur.execute("SELECT user_id FROM referral_codes WHERE code = %s", (code,))
            row = cur.fetchone()
            return row[0] if row else None
        return self._run(work)

    def add(self, referrer_id, friend_id, friend_email, code, now):
        """True if this friend became a referral; False if the account or the address was already one."""
        def work(conn):
            cur = conn.cursor()
            cur.execute("INSERT IGNORE INTO referrals (referrer_id, friend_id, friend_email, code, joined_at) VALUES (%s, %s, %s, %s, %s)",
                        (referrer_id, friend_id, friend_email, code, now))
            conn.commit()
            return cur.rowcount == 1
        return self._run(work)

    def of_friend(self, friend_id):
        def work(conn):
            cur = conn.cursor(dictionary=True)
            cur.execute("SELECT * FROM referrals WHERE friend_id = %s", (friend_id,))
            return self._row(cur.fetchone())
        return self._run(work)

    def get(self, referral_id):
        def work(conn):
            cur = conn.cursor(dictionary=True)
            cur.execute("SELECT * FROM referrals WHERE id = %s", (referral_id,))
            return self._row(cur.fetchone())
        return self._run(work)

    def by_referrer(self, referrer_id):
        def work(conn):
            cur = conn.cursor(dictionary=True)
            cur.execute("SELECT * FROM referrals WHERE referrer_id = %s ORDER BY joined_at DESC, id DESC", (referrer_id,))
            return [self._row(r) for r in cur.fetchall()]
        return self._run(work)

    def everything(self):
        def work(conn):
            cur = conn.cursor(dictionary=True)
            cur.execute("SELECT * FROM referrals ORDER BY joined_at DESC, id DESC")
            return [self._row(r) for r in cur.fetchall()]
        return self._run(work)

    def add_payment(self, invoice_id, friend_id, now):
        """Count one paid bill (once, however often Stripe tells us). Returns how many bills this friend has paid."""
        def work(conn):
            cur = conn.cursor()
            cur.execute("INSERT IGNORE INTO referral_payments (invoice_id, friend_id, paid_at) VALUES (%s, %s, %s)", (invoice_id, friend_id, now))
            cur.execute("SELECT COUNT(*) FROM referral_payments WHERE friend_id = %s", (friend_id,))
            months = int(cur.fetchone()[0])
            cur.execute("UPDATE referrals SET paid_months = %s WHERE friend_id = %s", (months, friend_id))
            conn.commit()
            return months
        return self._run(work)

    def unlock(self, friend_id, friend_ok, referrer_ok, limit, now):
        """Unlock both rewards of a friend whose reward is still locked. The member's code row is locked first, so unlocks for one
        member happen one after another and two friends finishing at the same moment can't take the member past `limit`.
        Returns the row, or None."""
        def work(conn):
            cur = conn.cursor(dictionary=True)
            cur.execute("SELECT referrer_id FROM referrals WHERE friend_id = %s", (friend_id,))
            found = cur.fetchone()
            if not found:
                conn.commit()
                return None
            cur.execute("SELECT user_id FROM referral_codes WHERE user_id = %s FOR UPDATE", (found["referrer_id"],))
            cur.fetchall()
            cur.execute("SELECT * FROM referrals WHERE friend_id = %s FOR UPDATE", (friend_id,))
            row = cur.fetchone()
            if not row or row["friend_reward"] != "locked":
                conn.commit()
                return None
            cur.execute("SELECT COUNT(*) AS n FROM referrals WHERE referrer_id = %s AND referrer_reward IN ('unlocked', 'given') FOR UPDATE",
                        (row["referrer_id"],))      # a locking read sees what the member's earlier unlocks just saved, not an older snapshot
            rewarded = int(cur.fetchone()["n"])
            friend = "unlocked" if friend_ok else "cancelled"
            referrer = ("cancelled" if not friend_ok or not referrer_ok else "over_limit" if rewarded >= limit else "unlocked")
            cur.execute("UPDATE referrals SET friend_reward = %s, referrer_reward = %s, unlocked_at = %s WHERE id = %s",
                        (friend, referrer, now, row["id"]))
            conn.commit()
            cur.execute("SELECT * FROM referrals WHERE id = %s", (row["id"],))
            return self._row(cur.fetchone())
        for attempt in range(4):                         # the database may still pick one of two waiting payments to retry
            try:
                return self._run(work)
            except Exception as e:                       # noqa: BLE001
                if getattr(e, "errno", None) != 1213 or attempt == 3:
                    raise
                time.sleep(0.05 * (attempt + 1))

    def mark_given(self, referral_id, who, now):
        """who: "friend" or "referrer". True if that reward was unlocked and is now given."""
        column, at = (("friend_reward", "friend_given_at") if who == "friend" else ("referrer_reward", "referrer_given_at"))

        def work(conn):
            cur = conn.cursor()
            cur.execute(f"UPDATE referrals SET {column} = 'given', {at} = %s WHERE id = %s AND {column} = 'unlocked'", (now, referral_id))
            conn.commit()
            return cur.rowcount == 1
        return self._run(work)


class MemoryStore:
    """For tests: the same behaviour as MySQLStore, in memory."""
    def __init__(self):
        self.codes, self.rows, self.payments, self._next = {}, {}, {}, 1

    def code_of(self, user_id):
        return self.codes.get(user_id)

    def save_code(self, user_id, code):
        if user_id in self.codes or code in self.codes.values():
            return False
        self.codes[user_id] = code
        return True

    def owner_of(self, code):
        return next((u for u, c in self.codes.items() if c == code), None)

    def add(self, referrer_id, friend_id, friend_email, code, now):
        if any(r["friend_id"] == friend_id or r["friend_email"] == friend_email for r in self.rows.values()):
            return False
        self.rows[self._next] = {"id": self._next, "referrer_id": referrer_id, "friend_id": friend_id, "friend_email": friend_email,
                                 "code": code, "joined_at": now, "paid_months": 0, "unlocked_at": None, "friend_reward": "locked",
                                 "referrer_reward": "waiting", "friend_given_at": None, "referrer_given_at": None}
        self._next += 1
        return True

    def of_friend(self, friend_id):
        return next((dict(r) for r in self.rows.values() if r["friend_id"] == friend_id), None)

    def get(self, referral_id):
        r = self.rows.get(referral_id)
        return dict(r) if r else None

    def by_referrer(self, referrer_id):
        return [dict(r) for r in sorted(self.rows.values(), key=lambda r: (-r["joined_at"], -r["id"])) if r["referrer_id"] == referrer_id]

    def everything(self):
        return [dict(r) for r in sorted(self.rows.values(), key=lambda r: (-r["joined_at"], -r["id"]))]

    def add_payment(self, invoice_id, friend_id, now):
        self.payments.setdefault(invoice_id, friend_id)
        months = sum(1 for f in self.payments.values() if f == friend_id)
        for r in self.rows.values():
            if r["friend_id"] == friend_id:
                r["paid_months"] = months
        return months

    def unlock(self, friend_id, friend_ok, referrer_ok, limit, now):
        row = next((r for r in self.rows.values() if r["friend_id"] == friend_id), None)
        if not row or row["friend_reward"] != "locked":
            return None
        rewarded = sum(1 for r in self.rows.values() if r["referrer_id"] == row["referrer_id"] and r["referrer_reward"] in ("unlocked", "given"))
        row["friend_reward"] = "unlocked" if friend_ok else "cancelled"
        row["referrer_reward"] = "cancelled" if not friend_ok or not referrer_ok else "over_limit" if rewarded >= limit else "unlocked"
        row["unlocked_at"] = now
        return dict(row)

    def mark_given(self, referral_id, who, now):
        row = self.rows.get(referral_id)
        column, at = (("friend_reward", "friend_given_at") if who == "friend" else ("referrer_reward", "referrer_given_at"))
        if not row or row[column] != "unlocked":
            return False
        row[column], row[at] = "given", now
        return True


store = MySQLStore()


# ── the accounts these rows point at (auth's store; looked up here so tests can swap it) ──

def _account(user_id):
    import auth
    try:
        return auth.get_profile(user_id)
    except Exception:                                    # noqa: BLE001 - a name is never worth failing a page for
        log.exception("Could not load account %s", user_id)
        return None


def _open(account):
    return bool(account) and account.get("status") == "approved"


def short_name(name):
    """"Sneha Kapoor" -> "Sneha K."; what a member sees of a friend (never their email)."""
    parts = str(name or "").split()
    if not parts:
        return ""
    return parts[0][:30] + (f" {parts[-1][0].upper()}." if len(parts) > 1 else "")


def first_name(name):
    parts = str(name or "").split()
    return parts[0][:30] if parts else ""


# ── a member's link ──

def code_for(user_id):
    """This member's code, made the first time it's asked for."""
    code = store.code_of(user_id)
    if code:
        return code
    for _ in range(20):
        if store.save_code(user_id, new_code()):
            break
    return store.code_of(user_id)


def link(code, base):
    return f"{base.rstrip('/')}/join/{code}"


def message(url):
    return (f"I'm using Aymetrix for US stocks: live prices, an AI stock finder and forecasts. Join with my link and you get a "
            f"${REWARD} reward: {url}")


def inviter(code):
    """Who a code belongs to, if they can still invite: {"id", "first_name"} or None."""
    code = clean_code(code)
    if not code:
        return None
    owner = store.owner_of(code)
    account = _account(owner) if owner else None
    if not _open(account):
        return None
    return {"id": owner, "first_name": first_name(account.get("name")), "code": code}


# ── signing up and paying ──

def joined(friend, code, now=None):
    """A new account was created with `code` (from the link). Returns True if it became a referral."""
    who = inviter(code)
    if not who or who["id"] == friend["id"]:
        return False
    return store.add(who["id"], friend["id"], str(friend["email"]).lower(), who["code"], int(now or time.time()))


def bill_paid(user_id, invoice, now=None):
    """Stripe says a bill was paid. If it was a referred member's first or monthly plan bill, count it, and unlock both rewards on
    the PAID_MONTHS-th. Returns the unlocked row, or None."""
    if not isinstance(invoice, dict) or not invoice.get("id"):
        return None
    if invoice.get("billing_reason") not in COUNTED_BILLS or int(invoice.get("amount_paid") or 0) <= 0:
        return None
    row = store.of_friend(user_id)
    if not row or row["friend_reward"] != "locked":
        return None
    now = int(now or time.time())
    months = store.add_payment(str(invoice["id"]), user_id, now)
    if months < PAID_MONTHS:
        return None
    done = store.unlock(user_id, _open(_account(user_id)), _open(_account(row["referrer_id"])), MAX_REWARDED, now)
    if done:
        import auth
        auth.log_event("referral_unlocked", user_id, row["referrer_id"], f"friend {done['friend_reward']}, inviter {done['referrer_reward']}")
    return done


def give_credit(user_id, dollars, note):
    """Take `dollars` off this account's next bill in Stripe. Not done yet: for now an administrator gives the credit in Stripe by
    hand and presses "Mark as given" in the Admin Center. To automate it later, add a negative customer balance transaction
    (stripe.Customer.create_balance_transaction) on the account's Stripe customer here and call mark_given afterwards."""
    raise NotImplementedError


def mark_given(referral_id, who, admin_id, now=None):
    if who not in ("friend", "referrer"):
        raise ValueError(who)
    done = store.mark_given(int(referral_id), who, int(now or time.time()))
    if done:
        import auth
        row = store.get(int(referral_id))
        auth.log_event("referral_given", row["friend_id"] if who == "friend" else row["referrer_id"], admin_id, f"${REWARD} reward ({who})")
    return done


# ── what the pages show ──

FRIEND_STATUS = {"locked": "Locked", "unlocked": "Unlocked", "given": "Given", "cancelled": "Not given (account closed)"}


def _months(row):
    return min(int(row["paid_months"] or 0), PAID_MONTHS)


def mine(user_id, base):
    """The Settings page: my link, my friends, my rewards."""
    code = code_for(user_id)
    url = link(code, base)
    friends, rewarded = [], 0
    for r in store.by_referrer(user_id):
        account = _account(r["friend_id"])
        status = (account or {}).get("status")
        if r["referrer_reward"] in ("unlocked", "given"):
            rewarded += 1
        if r["referrer_reward"] == "given":
            stage, reward = "Reward given", f"+${REWARD}"
        elif r["referrer_reward"] == "unlocked":
            stage, reward = "Reward unlocked", f"+${REWARD}"
        elif r["referrer_reward"] == "over_limit":
            stage, reward = "Joined (reward limit reached)", "–"
        elif r["referrer_reward"] == "cancelled" or status in (None, "deleted", "blocked"):
            stage, reward = "Account closed", "–"
        elif status == "pending":
            stage, reward = "Waiting for approval", "–"
        else:
            stage, reward = f"Paid {_months(r)} of {PAID_MONTHS} months", "–"
        friends.append({"name": short_name((account or {}).get("name")) or "A friend", "joined_at": r["joined_at"], "stage": stage,
                        "reward": reward, "done": r["referrer_reward"] in ("unlocked", "given")})
    own = store.of_friend(user_id)
    my_reward = None
    if own:
        who = _account(own["referrer_id"])
        my_reward = {"from": first_name((who or {}).get("name")) or "a friend", "status": own["friend_reward"],
                     "label": FRIEND_STATUS.get(own["friend_reward"], own["friend_reward"]), "paid_months": _months(own)}
    return {"code": code, "link": url, "message": message(url), "reward": REWARD, "paid_months_needed": PAID_MONTHS,
            "max_rewarded": MAX_REWARDED, "friends": friends, "signed_up": len(friends), "rewarded": rewarded,
            "earned": rewarded * REWARD + (REWARD if own and own["friend_reward"] in ("unlocked", "given") else 0), "my_reward": my_reward}


def admin_list():
    """The Admin Center: every referral with both people and both rewards."""
    out = []
    names = {}

    def person(uid):
        if uid not in names:
            a = _account(uid)
            names[uid] = {"id": uid, "email": (a or {}).get("email") or f"account {uid} (removed)", "name": (a or {}).get("name") or "",
                          "status": (a or {}).get("status") or "removed"}
        return names[uid]
    for r in store.everything():
        out.append({"id": r["id"], "friend": person(r["friend_id"]), "referrer": person(r["referrer_id"]), "joined_at": r["joined_at"],
                    "paid_months": _months(r), "unlocked_at": r["unlocked_at"], "friend_reward": r["friend_reward"],
                    "referrer_reward": r["referrer_reward"], "friend_given_at": r["friend_given_at"], "referrer_given_at": r["referrer_given_at"]})
    to_give = sum((r["friend_reward"] == "unlocked") + (r["referrer_reward"] == "unlocked") for r in out)
    return {"referrals": out, "to_give": to_give, "reward": REWARD, "paid_months_needed": PAID_MONTHS, "max_rewarded": MAX_REWARDED}


def invited_by(user_ids):
    """{friend id: inviter's email} for the accounts list (so a pending account shows who invited it)."""
    wanted, out = set(user_ids), {}
    for r in store.everything():
        if r["friend_id"] in wanted:
            a = _account(r["referrer_id"])
            out[r["friend_id"]] = (a or {}).get("email") or ""
    return out

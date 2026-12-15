"""
Invite friends: every member has a personal link (/join/CODE). Someone who creates an account through it is that member's
referral, and both can earn a reward:

  * The new member gets a REWARD ($10) reward as soon as they join. It can only be used on a purchase of at least
    MONTHS_TO_BUY (3) months of any plan, paid in one go: $10 off that price (Basic: 3 x $9.99 = $29.97, with the reward
    $19.97). One reward per 3-month purchase.
  * The member who invited them gets REWARD when the new member makes that purchase, for up to MAX_REWARDED (10) friends, and
    uses it the same way. Later friends still show in their list, without a reward.
  * Only new accounts count: an address that was already invited once (or invites itself) earns nothing again, and an account
    has to be open (approved) when a reward is earned.

The 3-month purchase with the reward is made in Stripe (billing.start_reward_checkout, for whoever looks after payments). When
Stripe says it was paid (a bill covering 3 months or more, see bill_paid), the reward is marked used here and the inviter's
reward becomes ready. Until that checkout exists, an administrator can mark a reward used by hand in the Admin Center.

Nothing about a friend is stored before they sign up themselves; the link is shared by the member, never sent by us.
"""
import logging
import secrets
import threading
import time

log = logging.getLogger("referrals")

REWARD = 10                      # US dollars, for each of the two people
MONTHS_TO_BUY = 3                # a reward is used on a purchase of at least this many months of a plan, paid at once
MAX_REWARDED = 10                # friends a member can be rewarded for
CODE_LETTERS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"       # no 0/O or 1/I/L, which get mixed up when typed
CODE_LENGTH = 6
THREE_MONTH_DAYS = 80            # a bill whose period is at least this long covers 3 months (Stripe's 3-month periods are 89-92 days)

# friend_reward:   ready -> used                        (cancelled: the account was closed before it was used)
# referrer_reward: waiting -> ready -> used              (over_limit: the member already had MAX_REWARDED; cancelled: account closed)
# The columns paid_months and unlocked_at come from the first version: unlocked_at is now when the friend used their reward,
# friend_given_at / referrer_given_at when each reward was used. referral_payments holds the bills that used a reward.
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
        friend_reward VARCHAR(12) NOT NULL DEFAULT 'ready',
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
    # rows saved by the first version (rewards that unlocked after 3 monthly bills) in this version's words; harmless when run again
    "UPDATE referrals SET friend_reward = 'ready' WHERE friend_reward = 'locked'",
    "UPDATE referrals SET friend_reward = 'used' WHERE friend_reward IN ('unlocked', 'given')",
    "UPDATE referrals SET referrer_reward = 'ready' WHERE referrer_reward = 'unlocked'",
    "UPDATE referrals SET referrer_reward = 'used' WHERE referrer_reward = 'given'",
)
FIELDS = ("id", "referrer_id", "friend_id", "friend_email", "code", "joined_at", "unlocked_at",
          "friend_reward", "referrer_reward", "friend_given_at", "referrer_given_at")


def new_code():
    return "".join(secrets.choice(CODE_LETTERS) for _ in range(CODE_LENGTH))


def clean_code(raw):
    """The code as typed or carried in a link, or "" if it can't be one."""
    code = str(raw or "").strip().upper()[:CODE_LENGTH + 2]
    return code if len(code) == CODE_LENGTH and all(c in CODE_LETTERS for c in code) else ""


def _next_referrer(current, rewarded, referrer_ok, limit):
    """What the inviter's reward becomes when their friend uses theirs."""
    if current != "waiting":
        return current
    return "cancelled" if not referrer_ok else "over_limit" if rewarded >= limit else "ready"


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

    def _retrying(self, work):
        """Run a transaction that locks rows; if the database picks it to give way to another one (a deadlock), run it again."""
        for attempt in range(4):
            try:
                return self._run(work)
            except Exception as e:                   # noqa: BLE001
                if getattr(e, "errno", None) != 1213 or attempt == 3:
                    raise
                time.sleep(0.05 * (attempt + 1))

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
            cur.execute("INSERT IGNORE INTO referrals (referrer_id, friend_id, friend_email, code, joined_at, friend_reward, referrer_reward) "
                        "VALUES (%s, %s, %s, %s, %s, 'ready', 'waiting')", (referrer_id, friend_id, friend_email, code, now))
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

    def use(self, user_id, invoice_id, friend_ok, referrer_ok, limit, now):
        """`user_id` paid a 3-month bill (`invoice_id`, counted once however often Stripe tells us). Uses one of their ready
        rewards: their own from joining first, otherwise the oldest one they earned by inviting. When their own is used, their
        inviter's reward becomes ready. The inviter's code row is locked first, so rewards for one inviter are decided one after
        another and can't pass `limit`. Returns ("friend" | "referrer", row) or None."""
        def work(conn):
            cur = conn.cursor(dictionary=True)
            cur.execute("SELECT referrer_id FROM referrals WHERE friend_id = %s", (user_id,))
            own = cur.fetchone()
            if own:
                cur.execute("SELECT user_id FROM referral_codes WHERE user_id = %s FOR UPDATE", (own["referrer_id"],))
                cur.fetchall()
            cur.execute("INSERT IGNORE INTO referral_payments (invoice_id, friend_id, paid_at) VALUES (%s, %s, %s)", (invoice_id, user_id, now))
            if cur.rowcount != 1:                    # this bill was already counted
                conn.commit()
                return None
            cur.execute("SELECT * FROM referrals WHERE friend_id = %s AND friend_reward = 'ready' FOR UPDATE", (user_id,))
            row = cur.fetchone()
            if row:
                cur.execute("SELECT COUNT(*) AS n FROM referrals WHERE referrer_id = %s AND referrer_reward IN ('ready', 'used') FOR UPDATE",
                            (row["referrer_id"],))     # a locking read sees what earlier decisions just saved, not an older snapshot
                rewarded = int(cur.fetchone()["n"])
                nxt = _next_referrer(row["referrer_reward"], rewarded, friend_ok and referrer_ok, limit)
                cur.execute("UPDATE referrals SET friend_reward = 'used', friend_given_at = %s, unlocked_at = %s, referrer_reward = %s WHERE id = %s",
                            (now, now, nxt, row["id"]))
                who, rid = "friend", row["id"]
            else:
                cur.execute("SELECT * FROM referrals WHERE referrer_id = %s AND referrer_reward = 'ready' ORDER BY unlocked_at, id LIMIT 1 FOR UPDATE",
                            (user_id,))
                row = cur.fetchone()
                if not row:
                    conn.commit()
                    return None
                cur.execute("UPDATE referrals SET referrer_reward = 'used', referrer_given_at = %s WHERE id = %s", (now, row["id"]))
                who, rid = "referrer", row["id"]
            conn.commit()
            cur.execute("SELECT * FROM referrals WHERE id = %s", (rid,))
            return who, self._row(cur.fetchone())
        return self._retrying(work)

    def mark_used(self, referral_id, who, referrer_ok, limit, now):
        """An administrator marks one reward used by hand. Using the friend's reward makes the inviter's ready, as a purchase would.
        True if that reward was ready and is now used."""
        def work(conn):
            cur = conn.cursor(dictionary=True)
            cur.execute("SELECT referrer_id FROM referrals WHERE id = %s", (referral_id,))
            found = cur.fetchone()
            if not found:
                conn.commit()
                return False
            cur.execute("SELECT user_id FROM referral_codes WHERE user_id = %s FOR UPDATE", (found["referrer_id"],))
            cur.fetchall()
            cur.execute("SELECT * FROM referrals WHERE id = %s FOR UPDATE", (referral_id,))
            row = cur.fetchone()
            if who == "friend":
                if row["friend_reward"] != "ready":
                    conn.commit()
                    return False
                cur.execute("SELECT COUNT(*) AS n FROM referrals WHERE referrer_id = %s AND referrer_reward IN ('ready', 'used') FOR UPDATE",
                            (row["referrer_id"],))
                nxt = _next_referrer(row["referrer_reward"], int(cur.fetchone()["n"]), referrer_ok, limit)
                cur.execute("UPDATE referrals SET friend_reward = 'used', friend_given_at = %s, unlocked_at = %s, referrer_reward = %s WHERE id = %s",
                            (now, now, nxt, referral_id))
            else:
                if row["referrer_reward"] != "ready":
                    conn.commit()
                    return False
                cur.execute("UPDATE referrals SET referrer_reward = 'used', referrer_given_at = %s WHERE id = %s", (now, referral_id))
            conn.commit()
            return True
        return self._retrying(work)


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
                                 "code": code, "joined_at": now, "unlocked_at": None, "friend_reward": "ready",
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

    def _rewarded(self, referrer_id):
        return sum(1 for r in self.rows.values() if r["referrer_id"] == referrer_id and r["referrer_reward"] in ("ready", "used"))

    def use(self, user_id, invoice_id, friend_ok, referrer_ok, limit, now):
        if invoice_id in self.payments:
            return None
        self.payments[invoice_id] = user_id
        row = next((r for r in self.rows.values() if r["friend_id"] == user_id and r["friend_reward"] == "ready"), None)
        if row:
            nxt = _next_referrer(row["referrer_reward"], self._rewarded(row["referrer_id"]), friend_ok and referrer_ok, limit)
            row.update(friend_reward="used", friend_given_at=now, unlocked_at=now, referrer_reward=nxt)
            return "friend", dict(row)
        ready = sorted((r for r in self.rows.values() if r["referrer_id"] == user_id and r["referrer_reward"] == "ready"),
                       key=lambda r: (r["unlocked_at"] or 0, r["id"]))
        if not ready:
            return None
        ready[0].update(referrer_reward="used", referrer_given_at=now)
        return "referrer", dict(ready[0])

    def mark_used(self, referral_id, who, referrer_ok, limit, now):
        row = self.rows.get(referral_id)
        if not row:
            return False
        if who == "friend":
            if row["friend_reward"] != "ready":
                return False
            nxt = _next_referrer(row["referrer_reward"], self._rewarded(row["referrer_id"]), referrer_ok, limit)
            row.update(friend_reward="used", friend_given_at=now, unlocked_at=now, referrer_reward=nxt)
            return True
        if row["referrer_reward"] != "ready":
            return False
        row.update(referrer_reward="used", referrer_given_at=now)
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
    """Who a code belongs to, if they can still invite: {"id", "first_name", "code"} or None."""
    code = clean_code(code)
    if not code:
        return None
    owner = store.owner_of(code)
    account = _account(owner) if owner else None
    if not _open(account):
        return None
    return {"id": owner, "first_name": first_name(account.get("name")), "code": code}


# ── signing up and buying ──

def joined(friend, code, now=None):
    """A new account was created with `code` (from the link). Returns True if it became a referral."""
    who = inviter(code)
    if not who or who["id"] == friend["id"]:
        return False
    return store.add(who["id"], friend["id"], str(friend["email"]).lower(), who["code"], int(now or time.time()))


def covers_three_months(invoice):
    """Whether a paid Stripe bill is a purchase of at least MONTHS_TO_BUY months: one of its lines covers 80+ days."""
    lines = ((invoice.get("lines") or {}).get("data") or []) if isinstance(invoice.get("lines"), dict) else []
    for line in lines:
        period = (line or {}).get("period") or {}
        try:
            if int(period.get("end") or 0) - int(period.get("start") or 0) >= THREE_MONTH_DAYS * 86400:
                return True
        except (TypeError, ValueError):
            continue
    return False


def bill_paid(user_id, invoice, now=None):
    """Stripe says a bill was paid. If it was a purchase of 3+ months by someone with a ready reward, that reward is used (and,
    for a new member's own reward, their inviter's becomes ready). Returns ("friend" | "referrer", row) or None."""
    if not isinstance(invoice, dict) or not invoice.get("id") or int(invoice.get("amount_paid") or 0) <= 0:
        return None
    if not covers_three_months(invoice):
        return None
    own = store.of_friend(user_id)
    referrer_ok = _open(_account(own["referrer_id"])) if own else False
    done = store.use(user_id, str(invoice["id"]), _open(_account(user_id)), referrer_ok, MAX_REWARDED, int(now or time.time()))
    if done:
        import auth
        who, row = done
        detail = f"used own ${REWARD} reward; inviter's reward {row['referrer_reward']}" if who == "friend" else f"used a ${REWARD} invite reward"
        auth.log_event("referral_used", user_id, user_id, detail)
    return done


def ready_rewards(user_id):
    """How many $REWARD rewards this account can use now (its own from joining, plus those it earned by inviting)."""
    own = store.of_friend(user_id)
    return (1 if own and own["friend_reward"] == "ready" else 0) + sum(1 for r in store.by_referrer(user_id) if r["referrer_reward"] == "ready")


def mark_used(referral_id, who, admin_id, now=None):
    """An administrator marks a reward used by hand (for a 3-month purchase made outside the reward checkout)."""
    if who not in ("friend", "referrer"):
        raise ValueError(who)
    row = store.get(int(referral_id))
    if not row or not _open(_account(row["friend_id"] if who == "friend" else row["referrer_id"])):
        return False                                     # only an open (approved) account can have bought 3 months
    done = store.mark_used(int(referral_id), who, _open(_account(row["referrer_id"])), MAX_REWARDED, int(now or time.time()))
    if done:
        import auth
        auth.log_event("referral_used", row["friend_id"] if who == "friend" else row["referrer_id"], admin_id,
                       f"${REWARD} reward marked used ({'new member' if who == 'friend' else 'inviter'})")
    return done


# ── what the pages show ──

def offers():
    """What a reward buys: every paid plan for MONTHS_TO_BUY months, with and without the reward."""
    import tiers
    out = []
    for level, t in sorted(tiers.TIERS.items()):                 # the same plans billing.paid_plans() sells
        if t.price and t.price > 0:
            full = round(t.price * MONTHS_TO_BUY, 2)
            out.append({"level": level, "name": t.name, "full": full, "with_reward": round(full - REWARD, 2)})
    return out


def mine(user_id, base):
    """The Settings page: my link, my friends, my rewards."""
    code = code_for(user_id)
    url = link(code, base)
    friends, rewarded = [], 0
    for r in store.by_referrer(user_id):
        account = _account(r["friend_id"])
        status = (account or {}).get("status")
        if r["referrer_reward"] in ("ready", "used"):
            rewarded += 1
        if r["referrer_reward"] == "used":
            stage, reward = "Bought 3 months · you used this reward", f"${REWARD}"
        elif r["referrer_reward"] == "ready":
            stage, reward = "Bought 3 months · your reward is ready", f"${REWARD}"
        elif r["referrer_reward"] == "over_limit":
            stage, reward = "Bought 3 months (reward limit reached)", "–"
        elif r["referrer_reward"] == "cancelled" or status in (None, "deleted", "blocked"):
            stage, reward = "Account closed", "–"
        elif status == "pending":
            stage, reward = "Waiting for approval", "–"
        else:
            stage, reward = "Joined · not bought 3 months yet", "–"
        friends.append({"name": short_name((account or {}).get("name")) or "A friend", "joined_at": r["joined_at"], "stage": stage,
                        "reward": reward, "done": r["referrer_reward"] in ("ready", "used")})
    own = store.of_friend(user_id)
    my_reward = None
    if own:
        who = _account(own["referrer_id"])
        my_reward = {"from": first_name((who or {}).get("name")) or "a friend", "status": own["friend_reward"]}
    ready = ready_rewards(user_id)
    try:
        import billing
        can_buy = bool(billing.reward_checkout_ready())
    except Exception:                                    # noqa: BLE001
        can_buy = False
    return {"code": code, "link": url, "message": message(url), "reward": REWARD, "months": MONTHS_TO_BUY,
            "max_rewarded": MAX_REWARDED, "friends": friends, "signed_up": len(friends), "rewarded": rewarded,
            "ready": ready, "ready_dollars": ready * REWARD, "my_reward": my_reward,
            "offers": offers() if ready else [], "can_buy": can_buy and ready > 0}


def admin_list():
    """The Admin Center: every referral with both people and both rewards."""
    out, names = [], {}

    def person(uid):
        if uid not in names:
            a = _account(uid)
            names[uid] = {"id": uid, "email": (a or {}).get("email") or f"account {uid} (removed)", "name": (a or {}).get("name") or "",
                          "status": (a or {}).get("status") or "removed"}
        return names[uid]
    for r in store.everything():
        out.append({"id": r["id"], "friend": person(r["friend_id"]), "referrer": person(r["referrer_id"]), "joined_at": r["joined_at"],
                    "bought_at": r["unlocked_at"], "friend_reward": r["friend_reward"], "referrer_reward": r["referrer_reward"],
                    "friend_used_at": r["friend_given_at"], "referrer_used_at": r["referrer_given_at"]})
    bought = sum(1 for r in out if r["bought_at"])
    ready = sum((r["friend_reward"] == "ready") + (r["referrer_reward"] == "ready") for r in out)
    return {"referrals": out, "bought": bought, "ready": ready, "reward": REWARD, "months": MONTHS_TO_BUY, "max_rewarded": MAX_REWARDED}


def invited_by(user_ids):
    """{friend id: inviter's email} for the accounts list (so a pending account shows who invited it)."""
    wanted, out = set(user_ids), {}
    for r in store.everything():
        if r["friend_id"] in wanted:
            a = _account(r["referrer_id"])
            out[r["friend_id"]] = (a or {}).get("email") or ""
    return out

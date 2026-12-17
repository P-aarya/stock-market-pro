"""
Invite friends: every member has a personal link (/join/CODE). Someone who creates an account through it is that member's
referral. What they earn is points, worked out and kept in rewards.py: when the friend makes their first purchase of a plan,
both get a share of what was paid (10% each under the first rule), to use as money off a plan.

Only new accounts count: an address that was already invited once (or invites itself) is not a referral again. People who
sign up without a link are never referrals and never get points.

Nothing about a friend is stored before they sign up themselves; the link is shared by the member, never sent by us.
"""
import logging
import secrets
import threading
import time

log = logging.getLogger("referrals")

CODE_LETTERS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"       # no 0/O or 1/I/L, which get mixed up when typed
CODE_LENGTH = 6
FIRST_PURCHASE = "subscription_create"                 # Stripe's reason for the first bill of a new subscription

# Who invited whom. (friend_reward, referrer_reward, paid_months and unlocked_at belong to the earlier $10 reward and are no
# longer used; the points live in rewards.py.)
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
)
FIELDS = ("id", "referrer_id", "friend_id", "friend_email", "code", "joined_at", "unlocked_at",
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
                                 "code": code, "joined_at": now}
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


def message(url, pct=10):
    return (f"I'm using Aymetrix for US stocks: live prices, an AI stock finder and forecasts. Join with my link and get {pct:g}% "
            f"back as points on your first plan: {url}")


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


def bill_paid(user_id, invoice, plan_name="", now=None):
    """Stripe says a bill was paid. If it is the first bill of a new plan by someone who joined with an invite link, both
    people get their points (rewards.first_purchase, once per friend). Returns the purchase row or None."""
    if not isinstance(invoice, dict) or not invoice.get("id") or invoice.get("billing_reason") != FIRST_PURCHASE:
        return None
    paid = int(invoice.get("amount_paid") or 0)
    row = store.of_friend(user_id) if paid > 0 else None
    if not row:
        return None
    import rewards
    friend, inviter_account = _account(user_id), _account(row["referrer_id"])
    return rewards.first_purchase(user_id, row["referrer_id"], str(invoice["id"]), plan_name or "a plan", paid, _open(friend),
                                  _open(inviter_account), row["joined_at"], short_name((friend or {}).get("name")) or "Your friend",
                                  now=now)


# ── what the pages show ──

def _day(ts):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%-d %b %Y") if ts else ""


def _rule_text(rule):
    return {"inviter_pct": rule["inviter_pct"], "friend_pct": rule["friend_pct"], "first_months": rule["first_months"],
            "later_months": rule["later_months"], "point_value": rewards_point_value()}


def rewards_point_value():
    import rewards
    return rewards.POINT_VALUE


def _plans():
    import tiers
    return [{"level": n, "name": t.name, "price_cents": int(round(t.price * 100))} for n, t in sorted(tiers.TIERS.items()) if t.price and t.price > 0]


def _history_line(line):
    import rewards
    return {"at": line["at"], "kind": line["kind"], "what": line["detail"], "points": rewards.show(line["points"]),
            "balance": rewards.show(line["after_points"]), "plus": line["points"] > 0}


def mine(user_id, base, now=None):
    """The Settings page: my link, my points, my friends and their first purchases, my points history, my own invite."""
    import rewards
    now = int(now or time.time())
    rule = rewards.rule_now(now)
    code = code_for(user_id)
    url = link(code, base)
    bought = {p["friend_id"]: p for p in rewards.purchases(user_id)}
    friends = []
    for r in store.by_referrer(user_id):
        account = _account(r["friend_id"])
        status = (account or {}).get("status")
        p = bought.get(r["friend_id"])
        if p:
            stage = f"{p['plan_name']} · ${p['amount_cents'] / 100:,.2f} on {_day(p['bought_at'])}"
            points = f"+{rewards.show(p['inviter_points'])}" if p["inviter_given"] else "–"
        else:
            stage = ("Account closed" if status in (None, "deleted", "blocked") else "Waiting for approval" if status == "pending"
                     else "No purchase yet")
            points = "–"
        friends.append({"name": short_name((account or {}).get("name")) or "A friend", "joined_at": r["joined_at"], "bought": bool(p),
                        "stage": stage, "points": points})
    acc, history = rewards.account(user_id, now)
    own = store.of_friend(user_id)
    invited = None
    if own:
        who = _account(own["referrer_id"])
        p = rewards.purchase_of(user_id)
        invited = {"by": first_name((who or {}).get("name")) or "a friend", "bought": bool(p),
                   "points": rewards.show(p["friend_points"]) if p and p["friend_given"] else None,
                   "plan": p["plan_name"] if p else None, "paid": f"${p['amount_cents'] / 100:,.2f}" if p else None}
    return {"code": code, "link": url, "message": message(url, rule["friend_pct"] if rule else 10), "rule": _rule_text(rule) if rule else None,
            "points": rewards.show(acc["balance"]), "points_hundredths": acc["balance"], "use_by": _day(acc["use_by"]) if acc["balance"] > 0 else "",
            "earned": rewards.show(acc["earned"]), "friends": friends, "joined": len(friends), "bought": sum(1 for f in friends if f["bought"]),
            "history": [_history_line(l) for l in history], "invited": invited, "plans": _plans()}


def admin_list(now=None):
    """The Admin Center's Rewards page: totals, the rules, every invite purchase, every points balance, every use of points."""
    import rewards
    now = int(now or time.time())
    rewards.expire_due(now)
    names = {}

    def person(uid):
        if uid not in names:
            a = _account(uid)
            names[uid] = {"id": uid, "email": (a or {}).get("email") or f"account {uid} (removed)", "name": (a or {}).get("name") or "",
                          "status": (a or {}).get("status") or "removed"}
        return names[uid]
    joined_rows = store.everything()
    buys = [{"inviter": person(p["referrer_id"]), "friend": person(p["friend_id"]), "plan": p["plan_name"], "paid": p["amount_cents"] / 100,
             "to_inviter": rewards.show(p["inviter_points"]) if p["inviter_given"] else "0.00", "to_friend": rewards.show(p["friend_points"]) if p["friend_given"] else "0.00",
             "joined_at": p["joined_at"], "bought_at": p["bought_at"]} for p in rewards.purchases()]
    accts = [{"person": person(a["user_id"]), "balance": rewards.show(a["balance"]), "earned": rewards.show(a["earned"]), "used": rewards.show(a["used"]),
              "expired": rewards.show(a["expired"]), "use_by": _day(a["use_by"]) if a["balance"] > 0 else ""} for a in rewards.accounts()]
    used = [{"person": person(r["user_id"]), "points": rewards.show(r["points"]), "plan": r["plan_name"], "price": r["price_cents"] / 100,
             "paid": r["paid_cents"] / 100, "at": r["at"], "status": r["status"]} for r in rewards.redemptions()]
    all_accounts = rewards.accounts()
    given = sum(p["inviter_points"] * p["inviter_given"] + p["friend_points"] * p["friend_given"] for p in rewards.purchases())
    totals = {"joined": len(joined_rows), "bought": len(buys), "paid": round(sum(b["paid"] for b in buys), 2),
              "given": rewards.show(given), "to_inviters": rewards.show(sum(p["inviter_points"] * p["inviter_given"] for p in rewards.purchases())),
              "to_friends": rewards.show(sum(p["friend_points"] * p["friend_given"] for p in rewards.purchases())),
              "used": rewards.show(sum(a["used"] for a in all_accounts)), "expired": rewards.show(sum(a["expired"] for a in all_accounts)),
              "open": rewards.show(sum(a["balance"] for a in all_accounts))}
    return {"totals": totals, "rules": rewards.rules(now), "purchases": buys, "accounts": accts, "used": used, "limits": rewards.LIMITS}


def invited_by(user_ids):
    """{friend id: inviter's email} for the accounts list (so a pending account shows who invited it)."""
    wanted, out = set(user_ids), {}
    for r in store.everything():
        if r["friend_id"] in wanted:
            a = _account(r["referrer_id"])
            out[r["friend_id"]] = (a or {}).get("email") or ""
    return out

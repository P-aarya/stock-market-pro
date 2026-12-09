"""
The database side of removing an account and everything it owns. Used by manage_users.py (an administrator deleting someone) and
by auth.py (an account a person deleted themselves, once its 30 days are up).

Every function takes an open connection and either finishes all of its changes or none of them.
"""

PERSONAL_TABLES = ("portfolio", "transactions")      # tables whose rows belong to one account
OPTIONAL_PERSONAL_TABLES = ("price_alerts",)         # the same, but the app creates them on first use, so they may not exist yet


def _has_table(cur, table):
    cur.execute("SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE() AND table_name = %s", (table,))
    row = cur.fetchone()
    return bool(row and row[0])


def owned_tables(cur):
    """Every personal table that exists right now, required ones first."""
    return [*PERSONAL_TABLES, *(t for t in OPTIONAL_PERSONAL_TABLES if _has_table(cur, t))]


# Other tables that hold one account's data: Help Desk, notifications, password-reset and email-change links, the investing profile,
# and the savings / deposits / property people add on the Portfolio page (user_assets, created by my_money.py on first use),
# and the Your personal finance answers (user_finance, user_goals and user_wishlist, created by my_finance.py on first use), and
# the stocks a person asked to have added (stock_request_users, stock_requests.py).
# They may not exist yet on a database that hasn't been migrated, so each is checked first. (restore_links is left over from an
# earlier account-deletion feature; the current one signs a token instead of storing one.)
OTHER_PERSONAL_TABLES = ("user_notifications", "password_resets", "email_changes", "restore_links", "user_profiles", "user_assets",
                         "user_finance", "user_goals", "user_wishlist", "subscriptions", "stock_request_users")


def _delete_everything_of(cur, user_id):
    for table in (*owned_tables(cur), "watchlist"):
        cur.execute(f"DELETE FROM {table} WHERE user_id = %s", (user_id,))
    if _has_table(cur, "support_tickets"):
        cur.execute("DELETE FROM support_messages WHERE ticket_id IN (SELECT id FROM support_tickets WHERE user_id = %s)", (user_id,))
        cur.execute("DELETE FROM support_tickets WHERE user_id = %s", (user_id,))
    for table in OTHER_PERSONAL_TABLES:
        if _has_table(cur, table):
            cur.execute(f"DELETE FROM {table} WHERE user_id = %s", (user_id,))
    cur.execute("DELETE FROM users WHERE id = %s", (user_id,))


def delete_account(conn, user_id):
    """Remove an account and everything it owns, all or nothing."""
    cur = conn.cursor()
    try:
        _delete_everything_of(cur, user_id)
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def purge_one(conn, user_id, cutoff):
    """Permanently remove `user_id` with everything it owns, but only if it is still a deleted account whose deletion happened at
    or before `cutoff` (seconds since 1970). The row is locked while that is checked, so an account restored a moment ago is never
    removed. Returns True when it was removed."""
    cur = conn.cursor()
    try:
        cur.execute("SELECT id FROM users WHERE id = %s AND status = 'deleted' AND deleted_at IS NOT NULL AND UNIX_TIMESTAMP(deleted_at) <= %s FOR UPDATE",
                    (user_id, cutoff))
        if not cur.fetchone():
            conn.rollback()
            return False
        _delete_everything_of(cur, user_id)
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise


def expired_ids(conn, cutoff):
    """The ids of deleted accounts whose deletion happened at or before `cutoff`."""
    cur = conn.cursor()
    cur.execute("SELECT id FROM users WHERE status = 'deleted' AND deleted_at IS NOT NULL AND UNIX_TIMESTAMP(deleted_at) <= %s", (cutoff,))
    return [row[0] for row in cur.fetchall()]


def purge_expired(conn, cutoff):
    """Permanently remove every deleted account that is past its grace period. Returns the ids of the ones removed."""
    return [user_id for user_id in expired_ids(conn, cutoff) if purge_one(conn, user_id, cutoff)]

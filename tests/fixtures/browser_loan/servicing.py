import funding


def init_schema(db):
    db.execute("CREATE TABLE IF NOT EXISTS payment (id TEXT PRIMARY KEY, cents INTEGER)")


def balance(db):
    principal = funding.opening_principal(db, 1)
    if principal is None:
        return "", 0
    count, total = db.execute("SELECT COUNT(*), COALESCE(SUM(cents),0) FROM payment").fetchone()
    return principal - total, count


def pay(db, payment_id, cents):
    remaining, _ = balance(db)
    if remaining and 0 < cents <= remaining:
        db.execute("INSERT OR IGNORE INTO payment VALUES (?,?)", (payment_id, cents))

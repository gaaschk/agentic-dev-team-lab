def init_schema(db):
    db.execute("CREATE TABLE IF NOT EXISTS release (loan INTEGER PRIMARY KEY, principal INTEGER)")


def approve(db):
    db.execute("UPDATE loan SET status='Approved' WHERE id=1 AND status='Submitted'")


def release(db):
    if db.execute("UPDATE loan SET status='Funded' WHERE id=1 AND status='Approved'").rowcount:
        db.execute("INSERT INTO release VALUES (1, 10000)")


def opening_principal(db, application_id):
    row = db.execute("SELECT principal FROM release WHERE loan=?", (application_id,)).fetchone()
    return row[0] if row else None

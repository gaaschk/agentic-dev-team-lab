def init_schema(db):
    db.execute("CREATE TABLE IF NOT EXISTS loan (id INTEGER PRIMARY KEY, status TEXT)")


def seed(db):
    db.execute("INSERT OR IGNORE INTO loan VALUES (1, 'Draft')")


def submit(db):
    db.execute("UPDATE loan SET status='Submitted' WHERE id=1 AND status='Draft'")

"""Durable reservation and reuse of method B requests."""
from contextlib import closing
import json
import sqlite3


class DirectRequests:
    def __init__(self, path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS requests (key TEXT PRIMARY KEY, result TEXT)")

    def reserve(self, key, *, retry_errors):
        """Return ownership and the previous result, if any, in one transaction."""
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT result FROM requests WHERE key=?", (key,)).fetchone()
            if row is None:
                db.execute("INSERT INTO requests VALUES (?, NULL)", (key,))
                return True, None
            if row[0] is None:
                return False, None
            previous = json.loads(row[0])
            if retry_errors and previous["status"] == "api_error":
                db.execute("UPDATE requests SET result=NULL WHERE key=?", (key,))
                return True, previous
            return False, previous

    def finish(self, key, result):
        with closing(sqlite3.connect(self.path)) as db, db:
            if result is None:
                db.execute("DELETE FROM requests WHERE key=?", (key,))
            else:
                db.execute("UPDATE requests SET result=? WHERE key=?",
                           (json.dumps(result, ensure_ascii=False, allow_nan=False), key))

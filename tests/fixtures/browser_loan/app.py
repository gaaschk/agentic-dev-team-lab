"""Known-good browser QA fixture, not the implementation delivered to users."""
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from http.cookies import SimpleCookie
import os
import secrets
import sqlite3
from urllib.parse import parse_qs

import funding
import intake
import servicing

LOGIN = (
    '<form action="/login" method="post"><select name="role">'
    '<option value="borrower">Avery</option><option value="other_borrower">Robin</option>'
    '<option value="staff">Staff</option></select><button>Sign in</button></form>'
)
APP = "/applications/1"
DB = os.environ["LAB_DEMO_DB"]
sessions = {}


def form(action, label, inputs=""):
    return f'<form method="post" action="{APP}/{action}">{inputs}<button>{label}</button></form>'


class Handler(BaseHTTPRequestHandler):
    def respond(self, code, body="", headers=()):
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body.encode())

    def role(self):
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        return sessions.get(cookie["sid"].value) if "sid" in cookie else None

    def do_GET(self):
        if self.path == "/login":
            self.respond(200, LOGIN)
            return
        if self.path != APP:
            self.respond(404)
            return
        role = self.role()
        if role not in ("borrower", "staff"):
            self.respond(403)
            return
        with closing(sqlite3.connect(DB)) as db:
            status, = db.execute("SELECT status FROM loan WHERE id=1").fetchone()
            balance, count = servicing.balance(db)
        page = (f'<p id="status">{status}</p><p id="balance-cents">{balance}</p>'
                f'<p id="payment-count">{count}</p>')
        if role == "borrower" and status == "Draft":
            page += form("submit", "Submit application")
        if role == "staff":
            if status == "Submitted":
                page += form("approve", "Approve application")
            elif status == "Approved":
                page += form("release", "Release funds")
            elif status == "Funded":
                page += form("payments", "Record payment",
                             '<input name="payment_id"><input name="amount_cents">')
        self.respond(200, page)

    def do_POST(self):
        fields = parse_qs(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode())
        if self.path == "/login":
            role = fields.get("role", [""])[0]
            if role not in ("borrower", "other_borrower", "staff"):
                self.respond(403)
                return
            token = secrets.token_hex(16)
            sessions[token] = role
            self.respond(303, headers=(("Location", APP), ("Set-Cookie", f"sid={token}; Path=/; HttpOnly")))
            return
        action = self.path.removeprefix(APP + "/")
        role = self.role()
        permitted = {"borrower": {"submit"}, "staff": {"approve", "release", "payments"}}
        if action not in permitted.get(role, ()):
            self.respond(403)
            return
        with closing(sqlite3.connect(DB)) as db, db:
            if action == "payments":
                servicing.pay(db, fields["payment_id"][0], int(fields["amount_cents"][0]))
            else:
                {"submit": intake.submit, "approve": funding.approve, "release": funding.release}[action](db)
        self.respond(303, headers=(("Location", APP),))


if __name__ == "__main__":
    with closing(sqlite3.connect(DB)) as db, db:
        intake.init_schema(db)
        funding.init_schema(db)
        servicing.init_schema(db)
        intake.seed(db)
    HTTPServer(("127.0.0.1", 8080), Handler).serve_forever()

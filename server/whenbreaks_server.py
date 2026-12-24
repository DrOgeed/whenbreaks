#!/usr/bin/env python3
"""Usage-metered whenbreaks service. One file, standard library only.

    python whenbreaks_server.py add-customer "Acme Ltd"     prints an API key once
    python whenbreaks_server.py serve --port 8080
    python whenbreaks_server.py usage [YYYY-MM]
    python whenbreaks_server.py bill                        send unsent usage to Polar
    python whenbreaks_server.py suspend|resume CUSTOMER_ID

Environment
    WHENBREAKS_DB     database file (default whenbreaks.db)
    WHENBREAKS_PUBLIC address customers reach this server at
    POLAR_TOKEN       organisation token with the events:write scope
    POLAR_API         https://api.polar.sh (default) or https://sandbox-api.polar.sh

What is metered: tests that read the clock, once per scan. A scan sent twice
with the same scan_id is stored and charged once. Usage goes through an outbox,
so nothing is lost while Polar is unreachable and, because each event carries
its scan as external_id, nothing is charged twice when a send is repeated.
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import secrets
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from whenbreaks import render  # noqa: E402

MAX_BODY = 5_000_000
METER = "clock_tests_scanned"
SCHEMA = """
create table if not exists customers (id text primary key, name text not null, key_hash text not null unique,
    feed text not null unique, active integer not null default 1, created text not null);
create table if not exists scans (customer text not null references customers(id), scan_id text not null, project text not null,
    received text not null, units integer not null, body text not null, primary key (customer, scan_id));
create index if not exists scans_by_time on scans (customer, received);
create table if not exists outbox (id integer primary key, customer text not null, scan_id text not null, units integer not null,
    at text not null, sent text, attempts integer not null default 0, last_error text, unique (customer, scan_id));
"""


def utc():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


class Bad(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("pragma journal_mode=wal")
        self.db.execute("pragma foreign_keys=on")
        self.db.executescript(SCHEMA)
        self.lock = threading.Lock()

    def add_customer(self, name):
        cid, key = "cus_" + secrets.token_hex(8), "wb_" + secrets.token_urlsafe(32)
        with self.lock:
            self.db.execute("insert into customers (id, name, key_hash, feed, created) values (?,?,?,?,?)",
                            (cid, name, digest(key), secrets.token_urlsafe(24), utc()))
        return cid, key

    def customer(self, key):
        with self.lock:
            row = self.db.execute("select * from customers where key_hash = ?", (digest(key),)).fetchone()
        if row is None:
            raise Bad(401, "unknown API key")
        if not row["active"]:
            raise Bad(402, "this account is suspended")
        return row

    def set_active(self, cid, on):
        with self.lock:
            return self.db.execute("update customers set active = ? where id = ?", (int(on), cid)).rowcount

    def add_scan(self, customer, scan):
        now = utc()
        with self.lock:
            self.db.execute("begin immediate")
            try:
                new = self.db.execute("insert or ignore into scans values (?,?,?,?,?,?)", (
                    customer["id"], scan["scan_id"], scan["project"], now, scan["read_clock"], json.dumps(scan))).rowcount
                if new and scan["read_clock"]:
                    self.db.execute("insert into outbox (customer, scan_id, units, at) values (?,?,?,?)",
                                    (customer["id"], scan["scan_id"], scan["read_clock"], now))
                self.db.execute("commit")
            except BaseException:
                self.db.execute("rollback")
                raise
        return scan["read_clock"] if new else 0

    def month(self, cid, month=None):
        month = month or utc()[:7]
        with self.lock:
            r = self.db.execute("select count(*) n, coalesce(sum(units), 0) u from scans where customer = ? and substr(received, 1, 7) = ?",
                                (cid, month)).fetchone()
        return {"month": month, "scans": r["n"], "units": r["u"]}

    def upcoming(self, cid):
        """Failures from the latest scan of each project, soonest first."""
        with self.lock:
            rows = self.db.execute("select project, body from scans s where customer = ? and rowid = (select rowid from scans "
                                   "where customer = s.customer and project = s.project order by received desc, rowid desc limit 1)", (cid,)).fetchall()
        return [(r["project"], json.loads(r["body"])) for r in rows]

    def by_feed(self, token):
        with self.lock:
            return self.db.execute("select * from customers where feed = ? and active = 1", (token,)).fetchone()


def valid(scan):
    """Everything here came from outside: check it before storing it."""
    if not isinstance(scan, dict):
        raise Bad(400, "expected a JSON object")
    for k, limit in (("scan_id", 64), ("project", 200)):
        if not isinstance(scan.get(k), str) or not 0 < len(scan[k]) <= limit:
            raise Bad(400, "%s must be text of 1 to %d characters" % (k, limit))
    n = scan.get("read_clock")
    if type(n) is not int or not 0 <= n <= 1_000_000:
        raise Bad(400, "read_clock must be a whole number")
    fails = scan.get("failures")
    if not isinstance(fails, list) or len(fails) > 20_000:
        raise Bad(400, "failures must be a list")
    clean = []
    for f in fails:
        try:
            render.when(f["starts"])
            cause = f.get("cause")
            clean.append({"starts": f["starts"], "test": str(f["test"])[:500], "pattern": str(f["pattern"])[:200], "why": "",
                          "precision": str(f.get("precision", "exact"))[:60], "confirmed": bool(f.get("confirmed")),
                          "cause": {"site": str(cause["site"])[:300], "text": str(cause["text"])[:200]} if cause else None})
        except (KeyError, TypeError, ValueError, AttributeError):
            raise Bad(400, "a failure entry is malformed") from None
    try:
        render.when(scan["scanned_at"])
    except (KeyError, TypeError, ValueError):
        raise Bad(400, "scanned_at must look like 2026-12-24T05:00:00Z") from None
    return {"scan_id": scan["scan_id"], "project": scan["project"], "scanned_at": scan["scanned_at"], "read_clock": n, "failures": clean}


def bill(store, token, api="https://api.polar.sh", batch=100):
    """Push unsent usage to Polar. Returns (sent, still waiting)."""
    sent = 0
    while True:
        with store.lock:
            rows = store.db.execute("select * from outbox where sent is null order by id limit ?", (batch,)).fetchall()
        if not rows:
            return sent, 0
        events = [{"name": METER, "external_customer_id": r["customer"], "external_id": "%s:%s" % (r["customer"], r["scan_id"]),
                   "timestamp": r["at"], "metadata": {"tests": r["units"]}} for r in rows]
        req = urllib.request.Request(api.rstrip("/") + "/v1/events/ingest", json.dumps({"events": events}).encode(), method="POST", headers={
            "Authorization": "Bearer " + token, "Content-Type": "application/json", "User-Agent": "whenbreaks-server"})
        ids = [r["id"] for r in rows]
        marks = ",".join("?" * len(ids))
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                out = json.load(resp)
            if out.get("inserted", 0) + out.get("duplicates", 0) != len(rows):
                raise ValueError("Polar accepted %s of %d events" % (out, len(rows)))
        except (OSError, ValueError) as e:
            detail = str(e)
            if isinstance(e, urllib.error.HTTPError):
                detail += " " + e.read(300).decode("utf-8", "replace")
            with store.lock:
                store.db.execute("update outbox set attempts = attempts + 1, last_error = ? where id in (%s)" % marks, [detail[:500], *ids])
                left = store.db.execute("select count(*) from outbox where sent is null").fetchone()[0]
            return sent, left
        with store.lock:
            store.db.execute("update outbox set sent = ?, last_error = null where id in (%s)" % marks, [utc(), *ids])
        sent += len(rows)


class Handler(BaseHTTPRequestHandler):
    server_version = "whenbreaks"
    sys_version = ""
    timeout = 30
    store = None
    public = ""

    def reply(self, code, body, kind="application/json"):
        data = body if isinstance(body, bytes) else (json.dumps(body) + "\n").encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def who(self):
        kind, _, key = self.headers.get("Authorization", "").partition(" ")
        if kind.lower() != "bearer" or not key:
            raise Bad(401, "send your API key as: Authorization: Bearer <key>")
        return self.store.customer(key.strip())

    def handle_safely(self, action):
        try:
            action()
        except Bad as e:
            self.close_connection = True
            self.reply(e.code, {"error": str(e)})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except Exception as e:
            print("error: %s: %s" % (type(e).__name__, e), file=sys.stderr, flush=True)
            self.close_connection = True
            self.reply(500, {"error": "internal error"})

    def do_POST(self):
        self.handle_safely(self.post)

    def do_GET(self):
        self.handle_safely(self.get)

    def post(self):
        if self.path != "/v1/scans":
            raise Bad(404, "not found")
        customer = self.who()
        try:
            size = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise Bad(411, "Content-Length is required") from None
        if not 0 < size <= MAX_BODY:
            raise Bad(413, "a scan can be at most %d bytes" % MAX_BODY)
        try:
            scan = valid(json.loads(self.rfile.read(size)))
        except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
            raise Bad(400, "not valid JSON") from None
        metered = self.store.add_scan(customer, scan)
        self.reply(200, {"metered": metered, "month_total": self.store.month(customer["id"])["units"],
                         "calendar": "%s/calendar/%s.ics" % (self.public, customer["feed"])})

    def get(self):
        if self.path == "/healthz":
            return self.reply(200, {"ok": True})
        if self.path.startswith("/calendar/") and self.path.endswith(".ics"):
            c = self.store.by_feed(self.path[len("/calendar/"):-4])
            if c is None:
                raise Bad(404, "not found")
            return self.reply(200, calendar(self.store.upcoming(c["id"])).encode(), "text/calendar; charset=utf-8")
        if self.path == "/v1/usage":
            return self.reply(200, self.store.month(self.who()["id"]))
        if self.path == "/v1/upcoming":
            items = [dict(f, project=p) for p, scan in self.store.upcoming(self.who()["id"]) for f in scan["failures"]]
            return self.reply(200, {"failures": sorted(items, key=lambda f: f["starts"])})
        raise Bad(404, "not found")

    def log_message(self, fmt, *args):
        line = fmt % args
        if "/calendar/" in line:  # the feed address is a secret
            line = "GET /calendar/..."
        print("%s %s" % (utc(), line), file=sys.stderr, flush=True)


def calendar(projects):
    events = []
    for name, scan in projects:
        body = render.ics(scan, name)
        events += body.split("BEGIN:VEVENT")[1:]
    head = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//whenbreaks//EN\r\nX-WR-CALNAME:Tests that will break\r\n"
    return head + "".join("BEGIN:VEVENT" + e.replace("END:VCALENDAR\r\n", "") for e in events) + "END:VCALENDAR\r\n"


def serve(store, host, port, public):
    handler = type("H", (Handler,), {"store": store, "public": public.rstrip("/")})
    return ThreadingHTTPServer((host, port), handler)


def billing_loop(store, every=300):
    while True:
        token = os.environ.get("POLAR_TOKEN")
        if token:
            sent, left = bill(store, token, os.environ.get("POLAR_API", "https://api.polar.sh"))
            if sent or left:
                print("%s billing: %d sent, %d waiting" % (utc(), sent, left), file=sys.stderr, flush=True)
        time.sleep(every)


def main():
    p = argparse.ArgumentParser(description="Usage-metered whenbreaks service")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8080)))
    sub.add_parser("add-customer").add_argument("name")
    sub.add_parser("usage").add_argument("month", nargs="?")
    sub.add_parser("bill")
    for n in ("suspend", "resume"):
        sub.add_parser(n).add_argument("customer")
    a = p.parse_args()
    store = Store(os.environ.get("WHENBREAKS_DB", "whenbreaks.db"))
    if a.cmd == "add-customer":
        cid, key = store.add_customer(a.name)
        print("customer  %s   (use this as the customer's external ID in Polar)\nAPI key   %s   (shown once)" % (cid, key))
    elif a.cmd == "usage":
        for c in store.db.execute("select * from customers order by created").fetchall():
            m = store.month(c["id"], a.month)
            print("%s  %-30s %s  %5d scans  %8d tests%s" % (c["id"], c["name"][:30], m["month"], m["scans"], m["units"], "" if c["active"] else "  suspended"))
    elif a.cmd == "bill":
        if not os.environ.get("POLAR_TOKEN"):
            sys.exit("POLAR_TOKEN is not set")
        sent, left = bill(store, os.environ["POLAR_TOKEN"], os.environ.get("POLAR_API", "https://api.polar.sh"))
        print("%d sent, %d waiting" % (sent, left))
        sys.exit(bool(left))
    elif a.cmd in ("suspend", "resume"):
        sys.exit(0 if store.set_active(a.customer, a.cmd == "resume") else "no such customer")
    else:
        public = os.environ.get("WHENBREAKS_PUBLIC", "http://%s:%d" % (a.host, a.port))
        threading.Thread(target=billing_loop, args=(store,), daemon=True).start()
        print("listening on %s:%d" % (a.host, a.port), file=sys.stderr, flush=True)
        serve(store, a.host, a.port, public).serve_forever()


if __name__ == "__main__":
    main()

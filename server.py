#!/usr/bin/env python3
"""
Work & Personal Finance Manager - backend.

Pure Python standard library: no pip install needed.
Serves the web app (index.html) AND the JSON API from one address, and stores
everything in a SQLite database (data/finance.db).

    python3 server.py create-user --email you@example.com --name "Your Name"
    python3 server.py                      # then open http://localhost:8000

See README.md for phone/iPad access and deployment.
"""
import argparse
import base64
import getpass
import hashlib
import hmac
import http.cookies
import json
import math
import os
import re
import secrets
import socket
import sqlite3
import sys
import threading
import time
import traceback
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = os.environ.get("FINANCE_DB", str(BASE_DIR / "data" / "finance.db"))
COOKIE_NAME = "fin_session"
SESSION_DAYS = 30
MAX_BODY = 5 * 1024 * 1024          # 5 MB (Excel imports can be large-ish)
MAX_IMPORT_ROWS = 50_000
CONFIG = {"secure_cookies": os.environ.get("COOKIE_SECURE") == "1",
          "trust_proxy": os.environ.get("TRUST_PROXY") == "1"}


# ----------------------------------------------------------------- database
def connect():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = connect()
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript((BASE_DIR / "schema.sql").read_text(encoding="utf-8"))
    conn.commit()
    conn.close()


# ----------------------------------------------------------------- passwords
def _b64(b):
    return base64.b64encode(b).decode()


def hash_password(password):
    salt = os.urandom(16)
    h = hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return "scrypt$%d$%d$%d$%s$%s" % (2 ** 14, 8, 1, _b64(salt), _b64(h))


def verify_password(password, stored):
    try:
        scheme, n, r, p, salt, expected = stored.split("$")
        if scheme != "scrypt":
            return False
        h = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt),
                           n=int(n), r=int(r), p=int(p), dklen=32)
        return hmac.compare_digest(h, base64.b64decode(expected))
    except Exception:
        return False


DUMMY_HASH = hash_password("dummy-password-for-timing")   # equalises timing for unknown emails


# ----------------------------------------------------------------- validation
class ApiError(Exception):
    def __init__(self, status, message, headers=()):
        super().__init__(message)
        self.status, self.message, self.headers = status, message, headers


def v_date(x):
    if isinstance(x, bool):
        raise ValueError("Date is invalid")
    if isinstance(x, (int, float)):                       # Excel serial date
        if not (1 <= x < 2958466):
            raise ValueError("Date is invalid")
        return (date(1899, 12, 30) + timedelta(days=int(x))).isoformat()
    if isinstance(x, str):
        m = re.match(r"^\s*(\d{4}-\d{2}-\d{2})(?:[T ].*)?$", x)
        if m:
            return date.fromisoformat(m.group(1)).isoformat()   # raises ValueError if impossible
    raise ValueError("Date must be YYYY-MM-DD")


def v_time(x):
    if x is None or x == "":
        return None
    if isinstance(x, bool):
        raise ValueError("Time must be HH:MM")
    if isinstance(x, (int, float)):                       # Excel time fraction of a day
        if not (0 <= x < 1):
            raise ValueError("Time must be HH:MM")
        h, mi = divmod(round(x * 1440) % 1440, 60)
        return "%02d:%02d" % (h, mi)
    if isinstance(x, str):
        m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})(?::\d{2})?\s*", x)
        if m and int(m.group(1)) < 24 and int(m.group(2)) < 60:
            return "%02d:%s" % (int(m.group(1)), m.group(2))
    raise ValueError("Time must be HH:MM")


def v_text(x, label, max_len, required=True):
    if x is None:
        x = ""
    if isinstance(x, (bool, dict, list)):
        raise ValueError("%s is invalid" % label)
    s = str(x).strip()
    if required and not s:
        raise ValueError("%s is required" % label)
    if len(s) > max_len:
        raise ValueError("%s is too long (max %d characters)" % (label, max_len))
    return s


def v_choice(x, options, label):
    if isinstance(x, str):
        for o in options:
            if x.strip().lower() == o.lower():
                return o
    raise ValueError("%s must be one of: %s" % (label, ", ".join(options)))


def v_amount(x):
    if x is None or x == "" or isinstance(x, bool):
        raise ValueError("Amount is required")
    try:
        n = float(x)
    except (TypeError, ValueError):
        raise ValueError("Amount must be a number")
    if not math.isfinite(n) or n < 0 or n > 1e12:
        raise ValueError("Amount must be between 0 and 1,000,000,000,000")
    # exact decimal rounding (round(15.555, 2) would give 15.55 because of binary floats)
    return float(Decimal(str(n)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def norm_work(d):
    return {"date": v_date(d.get("date")),
            "site": v_text(d.get("site"), "Site name", 200),
            "details": v_text(d.get("details"), "Work details", 2000),
            "start": v_time(d.get("start")),
            "end": v_time(d.get("end")),
            "status": v_choice(d.get("status") or "Pending", ("Completed", "Pending"), "Status")}


def norm_expense(d):
    return {"date": v_date(d.get("date")),
            "category": v_text(d.get("category"), "Category", 100),
            "description": v_text(d.get("description"), "Description", 500, required=False),
            "amount": v_amount(d.get("amount"))}


def norm_ledger(d):
    return {"date": v_date(d.get("date")),
            "type": v_choice(d.get("type"), ("Credit", "Debit"), "Type"),
            "description": v_text(d.get("description"), "Description", 500, required=False),
            "amount": v_amount(d.get("amount"))}


# json key  <->  db column. Table/column names come from here, never from user input.
WORK = dict(table="work_logs", normalize=norm_work,
            json_keys=["date", "site", "details", "start", "end", "status"],
            db_cols=["work_date", "site", "details", "start_time", "end_time", "status"])
EXPENSE = dict(table="expenses", normalize=norm_expense,
               json_keys=["date", "category", "description", "amount"],
               db_cols=["expense_date", "category", "description", "amount"])
LEDGER = dict(table="ledger_entries", normalize=norm_ledger,
              json_keys=["date", "type", "description", "amount"],
              db_cols=["entry_date", "type", "description", "amount"])
ENTITIES = {"work-logs": WORK, "expenses": EXPENSE, "ledger": LEDGER}
IMPORT_KEYS = (("workLogs", WORK), ("expenses", EXPENSE), ("ledger", LEDGER))


# ----------------------------------------------------------------- data access
def row_json(ent, row):
    out = {"id": row["id"]}
    for jk, dc in zip(ent["json_keys"], ent["db_cols"]):
        out[jk] = "" if row[dc] is None else row[dc]
    return out


def list_rows(conn, ent, uid):
    cols = ", ".join(ent["db_cols"])
    sql = "SELECT id, %s FROM %s WHERE user_id = ? ORDER BY %s DESC, id DESC" % (
        cols, ent["table"], ent["db_cols"][0])
    return [row_json(ent, r) for r in conn.execute(sql, (uid,))]


def get_row(conn, ent, uid, rid):
    sql = "SELECT id, %s FROM %s WHERE id = ? AND user_id = ?" % (", ".join(ent["db_cols"]), ent["table"])
    r = conn.execute(sql, (rid, uid)).fetchone()
    return row_json(ent, r) if r else None


def insert_sql(ent):
    cols = ", ".join(["user_id"] + ent["db_cols"])
    marks = ", ".join("?" * (len(ent["db_cols"]) + 1))
    return "INSERT INTO %s (%s) VALUES (%s)" % (ent["table"], cols, marks)


def values_of(ent, norm, uid):
    return [uid] + [norm[k] for k in ent["json_keys"]]


def do_import(conn, uid, payload):
    result = {}
    with conn:                                            # one transaction: all or nothing
        for key, ent in IMPORT_KEYS:
            items = payload.get(key)
            if not isinstance(items, list):
                continue
            if len(items) > MAX_IMPORT_ROWS:
                raise ApiError(413, "Too many rows in '%s' (max %d)" % (key, MAX_IMPORT_ROWS))
            rows, skipped = [], 0
            for item in items:
                try:
                    rows.append(values_of(ent, ent["normalize"](item), uid))
                except (ValueError, TypeError, AttributeError):
                    skipped += 1
            conn.execute("DELETE FROM %s WHERE user_id = ?" % ent["table"], (uid,))
            conn.executemany(insert_sql(ent), rows)
            result[key] = {"imported": len(rows), "skipped": skipped}
    return result


# ----------------------------------------------------------------- sessions / rate limit
_fails, _fails_lock = {}, threading.Lock()


def check_rate_limit(ip):
    now = time.time()
    with _fails_lock:
        recent = [t for t in _fails.get(ip, []) if now - t < 600]
        _fails[ip] = recent
        if len(recent) >= 10:
            raise ApiError(429, "Too many failed attempts. Try again in a few minutes.")


def record_failure(ip):
    with _fails_lock:
        _fails.setdefault(ip, []).append(time.time())


def clear_failures(ip):
    with _fails_lock:
        _fails.pop(ip, None)


def sha(token):
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(conn, user_id):
    token = secrets.token_urlsafe(32)
    expires = (datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    with conn:
        conn.execute("DELETE FROM sessions WHERE expires_at <= datetime('now')")
        conn.execute("INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                     (sha(token), user_id, expires))
    return token


# ----------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "FinanceApp/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.log_date_time_string(), fmt % args))

    # -- plumbing
    def _headers_common(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")

    def send_json(self, status, obj, headers=()):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._headers_common()
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def send_empty(self, status):
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self._headers_common()
        self.end_headers()

    def client_ip(self):
        if CONFIG["trust_proxy"]:
            xff = self.headers.get("X-Forwarded-For", "")
            if xff:
                return xff.split(",")[0].strip()
        return self.client_address[0]

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError(400, "Bad Content-Length")
        if length > MAX_BODY:
            raise ApiError(413, "Request too large")
        raw = self.rfile.read(length) if length else b""
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            raise ApiError(400, "Invalid JSON")
        if not isinstance(data, dict):
            raise ApiError(400, "JSON object expected")
        return data

    def check_origin(self):
        """CSRF defence (on top of SameSite cookies): a browser-supplied Origin must match our host."""
        origin = self.headers.get("Origin")
        if not origin:
            return
        host = self.headers.get("Host", "")
        if CONFIG["trust_proxy"] and self.headers.get("X-Forwarded-Host"):
            host = self.headers["X-Forwarded-Host"].split(",")[0].strip()
        if urlsplit(origin).netloc != host:
            raise ApiError(403, "Cross-site request blocked")

    def session_token(self):
        try:
            c = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))
        except http.cookies.CookieError:
            return None
        return c[COOKIE_NAME].value if COOKIE_NAME in c else None

    def current_user(self, conn):
        token = self.session_token()
        if not token:
            return None
        return conn.execute(
            "SELECT u.id, u.name, u.email FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.token_hash = ? AND s.expires_at > datetime('now')", (sha(token),)).fetchone()

    def cookie_header(self, token, max_age):
        parts = ["%s=%s" % (COOKIE_NAME, token), "Path=/", "HttpOnly", "SameSite=Lax", "Max-Age=%d" % max_age]
        if CONFIG["secure_cookies"]:
            parts.append("Secure")
        return ("Set-Cookie", "; ".join(parts))

    # -- verbs
    def do_GET(self): self.dispatch("GET")
    def do_POST(self): self.dispatch("POST")
    def do_PUT(self): self.dispatch("PUT")
    def do_DELETE(self): self.dispatch("DELETE")

    def dispatch(self, method):
        try:
            path = urlsplit(self.path).path
            if method == "GET" and path in ("/", "/index.html"):
                return self.serve_index()
            if method == "GET" and path == "/favicon.ico":
                return self.send_empty(204)
            if method == "GET" and path == "/healthz":
                return self.send_json(200, {"ok": True})
            if not path.startswith("/api/"):
                return self.send_json(404, {"error": "Not found"})
            if method != "GET":
                self.check_origin()
            conn = connect()
            try:
                self.route_api(conn, method, path)
            finally:
                conn.close()
        except ApiError as e:
            self.send_json(e.status, {"error": e.message}, e.headers)
        except Exception:
            traceback.print_exc()
            self.send_json(500, {"error": "Server error"})

    def serve_index(self):
        try:
            body = (BASE_DIR / "index.html").read_bytes()
        except OSError:
            return self.send_json(500, {"error": "index.html is missing next to server.py"})
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self._headers_common()
        self.end_headers()
        self.wfile.write(body)

    # -- API
    def route_api(self, conn, method, path):
        parts = path.strip("/").split("/")          # ['api', 'work-logs', '12']
        name = parts[1] if len(parts) > 1 else ""

        if name == "login" and method == "POST" and len(parts) == 2:
            return self.api_login(conn)
        if name == "logout" and method == "POST" and len(parts) == 2:
            token = self.session_token()
            if token:
                with conn:
                    conn.execute("DELETE FROM sessions WHERE token_hash = ?", (sha(token),))
            return self.send_json(200, {"ok": True}, [self.cookie_header("", 0)])

        user = self.current_user(conn)
        if not user:
            raise ApiError(401, "Not logged in")
        uid = user["id"]

        if name == "me" and method == "GET" and len(parts) == 2:
            return self.send_json(200, {"user": {"name": user["name"], "email": user["email"]}})

        if name == "data" and len(parts) == 2:
            if method == "GET":
                return self.send_json(200, {"workLogs": list_rows(conn, WORK, uid),
                                            "expenses": list_rows(conn, EXPENSE, uid),
                                            "ledger": list_rows(conn, LEDGER, uid)})
            if method == "DELETE":
                with conn:
                    for _, ent in IMPORT_KEYS:
                        conn.execute("DELETE FROM %s WHERE user_id = ?" % ent["table"], (uid,))
                return self.send_json(200, {"ok": True})

        if name == "import" and method == "POST" and len(parts) == 2:
            return self.send_json(200, {"result": do_import(conn, uid, self.read_json())})

        ent = ENTITIES.get(name)
        if ent:
            if len(parts) == 2 and method == "POST":
                norm = self.normalized(ent)
                with conn:
                    cur = conn.execute(insert_sql(ent), values_of(ent, norm, uid))
                return self.send_json(201, {"item": get_row(conn, ent, uid, cur.lastrowid)})
            if len(parts) == 3 and parts[2].isdigit() and len(parts[2]) < 18:
                rid = int(parts[2])
                if method == "PUT":
                    norm = self.normalized(ent)
                    sets = ", ".join("%s = ?" % c for c in ent["db_cols"])
                    with conn:
                        cur = conn.execute("UPDATE %s SET %s WHERE id = ? AND user_id = ?" % (ent["table"], sets),
                                           [norm[k] for k in ent["json_keys"]] + [rid, uid])
                    if cur.rowcount == 0:
                        raise ApiError(404, "Record not found")
                    return self.send_json(200, {"item": get_row(conn, ent, uid, rid)})
                if method == "DELETE":
                    with conn:
                        cur = conn.execute("DELETE FROM %s WHERE id = ? AND user_id = ?" % ent["table"], (rid, uid))
                    if cur.rowcount == 0:
                        raise ApiError(404, "Record not found")
                    return self.send_json(200, {"ok": True})
        raise ApiError(404, "Not found")

    def normalized(self, ent):
        try:
            return ent["normalize"](self.read_json())
        except ValueError as e:
            raise ApiError(400, str(e))

    def api_login(self, conn):
        ip = self.client_ip()
        check_rate_limit(ip)
        body = self.read_json()
        email = str(body.get("email", "")).strip().lower()
        password = str(body.get("password", ""))
        row = conn.execute("SELECT id, name, email, password_hash FROM users WHERE email = ?", (email,)).fetchone()
        ok = verify_password(password, row["password_hash"] if row else DUMMY_HASH)
        if not (row and ok):
            record_failure(ip)
            raise ApiError(401, "Incorrect email or password.")
        clear_failures(ip)
        token = create_session(conn, row["id"])
        self.send_json(200, {"user": {"name": row["name"], "email": row["email"]}},
                       [self.cookie_header(token, SESSION_DAYS * 86400)])


# ----------------------------------------------------------------- command line
def ask_password():
    pw = os.environ.get("FINANCE_PASSWORD")
    if pw:
        return pw
    pw = getpass.getpass("Password (min 8 characters): ")
    if pw != getpass.getpass("Repeat password: "):
        sys.exit("Passwords do not match.")
    return pw


def check_new_password(pw):
    if len(pw) < 8:
        sys.exit("Password must be at least 8 characters.")


def cmd_create_user(args):
    init_db()
    email = args.email.strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        sys.exit("That does not look like an email address.")
    name = (args.name or email.split("@")[0]).strip()
    pw = ask_password()
    check_new_password(pw)
    conn = connect()
    try:
        with conn:
            conn.execute("INSERT INTO users (name, email, password_hash) VALUES (?, ?, ?)",
                         (name, email, hash_password(pw)))
    except sqlite3.IntegrityError:
        sys.exit("A user with that email already exists (use set-password to change it).")
    print("User created: %s <%s>" % (name, email))


def cmd_set_password(args):
    init_db()
    email = args.email.strip().lower()
    conn = connect()
    row = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
    if not row:
        sys.exit("No user with that email.")
    pw = ask_password()
    check_new_password(pw)
    with conn:
        conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(pw), row["id"]))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (row["id"],))     # log out everywhere
    print("Password updated; all existing logins were signed out.")


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return None


def cmd_run(args):
    init_db()
    if args.secure_cookies:
        CONFIG["secure_cookies"] = True
    if args.trust_proxy:
        CONFIG["trust_proxy"] = True
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.daemon_threads = True
    conn = connect()
    users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    conn.close()
    print("Database : %s" % DB_PATH)
    print("Open     : http://localhost:%d" % args.port)
    if args.host in ("0.0.0.0", "::"):
        ip = lan_ip()
        if ip:
            print("On Wi-Fi : http://%s:%d   (phones / iPad on the same network)" % (ip, args.port))
    if users == 0:
        print("\nNo user exists yet. In another terminal run:\n"
              "  python3 server.py create-user --email you@example.com --name \"Your Name\"\n")
    print("Press Ctrl+C to stop.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


def main():
    ap = argparse.ArgumentParser(description="Work & Personal Finance Manager backend")
    sub = ap.add_subparsers(dest="cmd")
    run = sub.add_parser("run", help="start the server (default)")
    run.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"),
                     help="127.0.0.1 = this computer only (default); 0.0.0.0 = reachable from other devices")
    run.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    run.add_argument("--secure-cookies", action="store_true", help="mark the login cookie Secure (use behind HTTPS)")
    run.add_argument("--trust-proxy", action="store_true", help="honour X-Forwarded-* headers from a reverse proxy")
    cu = sub.add_parser("create-user", help="create a login")
    cu.add_argument("--email", required=True)
    cu.add_argument("--name")
    sp = sub.add_parser("set-password", help="change a user's password")
    sp.add_argument("--email", required=True)
    args = ap.parse_args()
    if args.cmd is None:
        args = run.parse_args([])
        args.cmd = "run"
    {"run": cmd_run, "create-user": cmd_create_user, "set-password": cmd_set_password}[args.cmd](args)


if __name__ == "__main__":
    main()

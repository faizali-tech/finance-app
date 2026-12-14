# Work & Personal Finance Manager — with database

Everything you enter is saved in a database (`data/finance.db`) on the server, so you can
log in from any device and see the same records. No installs needed: only **Python 3.8+**.

## 1. First-time setup (2 minutes)

```bash
cd finance-app
python3 server.py create-user --email you@example.com --name "Your Name"   # asks for a password (8+ characters)
python3 server.py                                                          # starts the app
```

Open **http://localhost:8000**, log in, and start entering data. (On Windows use `python` instead of `python3`.)

## 2. Use it from your phone / iPad

Same Wi-Fi as the computer running the server:

```bash
python3 server.py run --host 0.0.0.0
```

The terminal prints an address like `http://192.168.1.20:8000`. Open it on the phone/iPad.
Safari: Share → **Add to Home Screen** for an app-like icon.

## 3. Use it from anywhere (any network)

The server has to be running somewhere that is always on and reachable. Two realistic options:

* **A small cloud server (VPS)** that keeps its disk. Put it behind HTTPS (e.g. Caddy:
  `yourdomain.com { reverse_proxy localhost:8000 }`) and start with
  `python3 server.py run --host 127.0.0.1 --secure-cookies --trust-proxy`.
* **Your own computer + a private tunnel** (Tailscale, or Cloudflare Tunnel) so only you can reach it.

Important:
* **Always use HTTPS** when it is reachable from the internet — otherwise your password travels in plain text.
* The data is a single file. Choose hosting with a **persistent disk**; free hosts that wipe their
  disk on restart will lose your records. Set `FINANCE_DB=/path/on/the/persistent/disk/finance.db` if needed.

## Everyday tasks

| Task | Command |
|---|---|
| Change a password (also logs out all devices) | `python3 server.py set-password --email you@example.com` |
| Another port | `python3 server.py run --port 9000` |
| **Backup** | copy `data/finance.db` (stop the server first, or use `sqlite3 data/finance.db ".backup backup.db"`) |
| Restore | stop the server, replace `data/finance.db` with the backup |
| Move old data from the offline version | log in on the **same browser** that has it — the page offers to upload it |
| Bulk load / export | Settings & Sync → Import / Export Excel |

## Security notes
* Passwords are stored as salted scrypt hashes; login sessions last 30 days and only a hash of the session token is stored.
* 10 failed logins from one address locks login for 10 minutes.
* Everything is private to the logged-in user. Cross-site requests are rejected.

## Files
* `server.py` — web server + API + user commands (standard library only)
* `schema.sql` — database tables (created automatically on start)
* `index.html` — the app (served by `server.py`; open it through the server, not by double-clicking)
* `data/finance.db` — your database (created on first start)

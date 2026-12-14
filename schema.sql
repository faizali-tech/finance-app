-- =====================================================================
-- Work & Personal Finance Manager  -  database schema (SQLite 3)
-- Tables: users, work_logs, expenses, ledger_entries
-- Views : monthly aggregates that feed the 12-month charts + balances
-- =====================================================================
PRAGMA foreign_keys = ON;

-- ---------- USERS (one row per account; every record belongs to a user) ----------
CREATE TABLE IF NOT EXISTS users (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT    NOT NULL CHECK (length(trim(name)) > 0),
    email          TEXT    NOT NULL UNIQUE COLLATE NOCASE,
    password_hash  TEXT    NOT NULL,              -- store a bcrypt/argon2 hash, never a plain password
    created_at     TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- ---------- DAILY WORK REPORT ----------
CREATE TABLE IF NOT EXISTS work_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    work_date   TEXT    NOT NULL CHECK (date(work_date) IS work_date),            -- YYYY-MM-DD
    site        TEXT    NOT NULL CHECK (length(trim(site)) > 0),
    details     TEXT    NOT NULL CHECK (length(trim(details)) > 0),
    start_time  TEXT    CHECK (start_time IS NULL OR start_time = '' OR time(start_time) IS NOT NULL),  -- HH:MM
    end_time    TEXT    CHECK (end_time   IS NULL OR end_time   = '' OR time(end_time)   IS NOT NULL),
    status      TEXT    NOT NULL DEFAULT 'Pending' CHECK (status IN ('Completed', 'Pending')),
    created_at  TEXT    NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_work_user_date   ON work_logs (user_id, work_date);
CREATE INDEX IF NOT EXISTS idx_work_user_status ON work_logs (user_id, status);

-- ---------- PERSONAL EXPENSES ----------
CREATE TABLE IF NOT EXISTS expenses (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expense_date  TEXT    NOT NULL CHECK (date(expense_date) IS expense_date),
    category      TEXT    NOT NULL CHECK (length(trim(category)) > 0),
    description   TEXT    NOT NULL DEFAULT '',
    amount        NUMERIC NOT NULL CHECK (amount >= 0),
    created_at    TEXT    NOT NULL DEFAULT (datetime('now')),
    updated_at    TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_exp_user_date     ON expenses (user_id, expense_date);
CREATE INDEX IF NOT EXISTS idx_exp_user_category ON expenses (user_id, category);

-- ---------- SALARY LEDGER (Credit = income, Debit = advance / deduction) ----------
CREATE TABLE IF NOT EXISTS ledger_entries (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    entry_date  TEXT    NOT NULL CHECK (date(entry_date) IS entry_date),
    type        TEXT    NOT NULL CHECK (type IN ('Credit', 'Debit')),
    description TEXT    NOT NULL DEFAULT '',
    amount      NUMERIC NOT NULL CHECK (amount >= 0),
    created_at  TEXT    NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ledger_user_date ON ledger_entries (user_id, entry_date);
CREATE INDEX IF NOT EXISTS idx_ledger_user_type ON ledger_entries (user_id, type);

-- ---------- keep updated_at fresh ----------
CREATE TRIGGER IF NOT EXISTS trg_work_updated AFTER UPDATE ON work_logs
BEGIN UPDATE work_logs SET updated_at = datetime('now') WHERE id = NEW.id; END;

CREATE TRIGGER IF NOT EXISTS trg_exp_updated AFTER UPDATE ON expenses
BEGIN UPDATE expenses SET updated_at = datetime('now') WHERE id = NEW.id; END;

CREATE TRIGGER IF NOT EXISTS trg_ledger_updated AFTER UPDATE ON ledger_entries
BEGIN UPDATE ledger_entries SET updated_at = datetime('now') WHERE id = NEW.id; END;

-- =====================================================================
-- VIEWS  (one row per user / year / month; the app fills missing months with 0)
-- Usage: SELECT * FROM v_monthly_expenses WHERE user_id = ? AND year = '2026';
-- =====================================================================
CREATE VIEW IF NOT EXISTS v_monthly_work AS
SELECT user_id,
       strftime('%Y', work_date)                      AS year,
       CAST(strftime('%m', work_date) AS INTEGER)     AS month,
       SUM(status = 'Completed')                      AS completed,
       SUM(status = 'Pending')                        AS pending,
       COUNT(*)                                       AS total
FROM work_logs
GROUP BY user_id, year, month;

CREATE VIEW IF NOT EXISTS v_monthly_expenses AS
SELECT user_id,
       strftime('%Y', expense_date)                   AS year,
       CAST(strftime('%m', expense_date) AS INTEGER)  AS month,
       ROUND(SUM(amount), 2)                          AS total
FROM expenses
GROUP BY user_id, year, month;

CREATE VIEW IF NOT EXISTS v_monthly_ledger AS
SELECT user_id,
       strftime('%Y', entry_date)                     AS year,
       CAST(strftime('%m', entry_date) AS INTEGER)    AS month,
       ROUND(SUM(CASE WHEN type = 'Credit' THEN amount ELSE 0 END), 2) AS credit,
       ROUND(SUM(CASE WHEN type = 'Debit'  THEN amount ELSE 0 END), 2) AS debit,
       ROUND(SUM(CASE WHEN type = 'Credit' THEN amount ELSE -amount END), 2) AS net
FROM ledger_entries
GROUP BY user_id, year, month;

CREATE VIEW IF NOT EXISTS v_ledger_balance AS
SELECT user_id,
       ROUND(SUM(CASE WHEN type = 'Credit' THEN amount ELSE 0 END), 2)       AS total_credit,
       ROUND(SUM(CASE WHEN type = 'Debit'  THEN amount ELSE 0 END), 2)       AS total_debit,
       ROUND(SUM(CASE WHEN type = 'Credit' THEN amount ELSE -amount END), 2) AS net_balance
FROM ledger_entries
GROUP BY user_id;

CREATE VIEW IF NOT EXISTS v_expense_by_category AS
SELECT user_id, category, COUNT(*) AS entries, ROUND(SUM(amount), 2) AS total
FROM expenses
GROUP BY user_id, category;

-- =====================================================================
-- LOGIN SESSIONS (only a SHA-256 hash of the session token is stored)
-- =====================================================================
CREATE TABLE IF NOT EXISTS sessions (
    token_hash  TEXT    PRIMARY KEY,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at  TEXT    NOT NULL DEFAULT (datetime('now')),
    expires_at  TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions (user_id);

"""Shared SQLite layer used by both the collector and the web app.

The database is the only link between the two containers:
  * collector writes nodes / adverts / readings / polls, reads commands
  * web reads everything, writes notes / guest codes / sessions / node settings
    and queues commands for the collector.
"""
import json
import os
import sqlite3
import time
from contextlib import contextmanager

DB_PATH = os.environ.get("DB_PATH", "/data/telemetry.db")

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS nodes (
    pubkey          TEXT PRIMARY KEY,          -- 64 hex chars
    name            TEXT,
    alias           TEXT,                      -- admin-set display name (optional)
    type            INTEGER,                   -- 1 companion, 2 repeater, 3 room, 4 sensor
    lat             REAL,                      -- if advertised; shown only on the admin map
    lon             REAL,
    first_heard     INTEGER,
    last_heard      INTEGER,
    last_snr        REAL,
    last_rssi       INTEGER,
    last_path_len   INTEGER,
    -- monitoring
    monitored       INTEGER NOT NULL DEFAULT 0,
    monitored_since INTEGER,
    poll_interval   INTEGER NOT NULL DEFAULT 30,   -- minutes
    password_enc    TEXT,                      -- Fernet-encrypted login password ('' allowed)
    state           TEXT NOT NULL DEFAULT 'active', -- active | paused
    paused_at       INTEGER,
    paused_reason   TEXT,
    heard_again     INTEGER NOT NULL DEFAULT 0,
    next_poll_at    INTEGER,
    attempt         INTEGER NOT NULL DEFAULT 0,  -- current retry attempt in this cycle (0 = idle)
    last_poll_at    INTEGER,
    last_success_at INTEGER,
    last_login_at   INTEGER,
    last_error      TEXT
);

CREATE TABLE IF NOT EXISTS adverts (
    id        INTEGER PRIMARY KEY,
    pubkey    TEXT NOT NULL,
    ts        INTEGER NOT NULL,
    adv_ts    INTEGER,          -- sender's own timestamp
    name      TEXT,
    type      INTEGER,
    lat       REAL,
    lon       REAL,
    snr       REAL,
    rssi      INTEGER,
    path_len  INTEGER,
    route     TEXT
);
CREATE INDEX IF NOT EXISTS adverts_pk_ts ON adverts(pubkey, ts);

CREATE TABLE IF NOT EXISTS readings (
    id          INTEGER PRIMARY KEY,
    pubkey      TEXT NOT NULL,
    ts          INTEGER NOT NULL,
    source      TEXT NOT NULL DEFAULT 'poll',   -- poll | csv
    bat_v       REAL,
    uptime_s    INTEGER,
    snr_pc      REAL,     -- reply as heard at our radio
    rssi_pc     INTEGER,
    snr_rpt     REAL,     -- our request as heard at the repeater
    rssi_rpt    INTEGER,
    noise_floor INTEGER,
    tx_queue    INTEGER,
    nb_recv     INTEGER,
    nb_sent     INTEGER,
    airtime_s   INTEGER,
    rx_airtime_s INTEGER,
    sent_flood  INTEGER,
    sent_direct INTEGER,
    recv_flood  INTEGER,
    recv_direct INTEGER,
    flood_dups  INTEGER,
    direct_dups INTEGER,
    recv_errors INTEGER,
    raw_json    TEXT
);
CREATE INDEX IF NOT EXISTS readings_pk_ts ON readings(pubkey, ts);
CREATE UNIQUE INDEX IF NOT EXISTS readings_csv_dedupe ON readings(pubkey, ts) WHERE source='csv';

CREATE TABLE IF NOT EXISTS sensors (
    id      INTEGER PRIMARY KEY,
    pubkey  TEXT NOT NULL,
    ts      INTEGER NOT NULL,
    channel INTEGER,
    kind    TEXT,         -- temperature, humidity, voltage, ...
    value   REAL,
    raw_json TEXT
);
CREATE INDEX IF NOT EXISTS sensors_pk_ts ON sensors(pubkey, ts);

CREATE TABLE IF NOT EXISTS polls (
    id      INTEGER PRIMARY KEY,
    pubkey  TEXT NOT NULL,
    ts      INTEGER NOT NULL,
    attempt INTEGER NOT NULL,
    ok      INTEGER NOT NULL,
    final   INTEGER NOT NULL DEFAULT 0,  -- 1 = last failed attempt of a cycle (= a "missed" reading)
    source  TEXT NOT NULL DEFAULT 'poll',
    error   TEXT
);
CREATE INDEX IF NOT EXISTS polls_pk_ts ON polls(pubkey, ts);
CREATE UNIQUE INDEX IF NOT EXISTS polls_csv_dedupe ON polls(pubkey, ts) WHERE source='csv';

CREATE TABLE IF NOT EXISTS notes (
    id      INTEGER PRIMARY KEY,
    pubkey  TEXT NOT NULL,
    ts      INTEGER NOT NULL,
    text    TEXT NOT NULL,
    public  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS guest_codes (
    id         INTEGER PRIMARY KEY,
    label      TEXT NOT NULL,
    code_hash  TEXT NOT NULL UNIQUE,     -- HMAC-SHA256(SECRET_KEY, code), used for login lookup
    created    INTEGER NOT NULL,
    last_used  INTEGER,
    revoked    INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS guest_code_nodes (
    code_id INTEGER NOT NULL,
    pubkey  TEXT NOT NULL,
    PRIMARY KEY (code_id, pubkey)
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    kind       TEXT NOT NULL,           -- admin | guest
    code_id    INTEGER,
    csrf       TEXT NOT NULL,
    created    INTEGER NOT NULL,
    expires    INTEGER NOT NULL,
    lifetime   INTEGER NOT NULL,        -- seconds; sliding window
    remember   INTEGER NOT NULL DEFAULT 0,
    last_seen  INTEGER,
    ip         TEXT,
    ua         TEXT
);

CREATE TABLE IF NOT EXISTS admin (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    pw_hash    TEXT NOT NULL,
    totp_enc   TEXT NOT NULL
);

-- Password accepted, authenticator code still to come (5 minutes).
CREATE TABLE IF NOT EXISTS pending_logins (
    token_hash TEXT PRIMARY KEY,
    expires    INTEGER NOT NULL,
    remember   INTEGER NOT NULL DEFAULT 0,
    fails      INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS login_failures (
    ip  TEXT NOT NULL,
    ts  INTEGER NOT NULL,
    kind TEXT
);
CREATE INDEX IF NOT EXISTS login_failures_ip ON login_failures(ip, ts);

CREATE TABLE IF NOT EXISTS radios (
    path      TEXT PRIMARY KEY,
    name      TEXT,
    pubkey    TEXT,
    info_json TEXT,
    last_seen INTEGER,
    ok        INTEGER
);

-- Passive listening: paths of flooded packets heard, and the links they reveal.
CREATE TABLE IF NOT EXISTS heard_packets (
    id        INTEGER PRIMARY KEY,
    ts        INTEGER NOT NULL,
    ptype     TEXT,            -- ADVERT, GRP_TXT, ...
    route     TEXT,            -- FLOOD | TRANSPORT_FLOOD
    origin    TEXT,            -- sender pubkey when known (adverts)
    path_hex  TEXT,            -- repeaters the packet passed through, first to last
    hash_size INTEGER,         -- bytes per repeater code in path_hex
    snr       REAL,            -- last hop into our radio
    rssi      INTEGER
);
CREATE INDEX IF NOT EXISTS heard_packets_ts ON heard_packets(ts);

-- One row per day per directed link a -> b ("b heard a"). a/b are repeater-code prefixes (hex),
-- an origin key prefix, or 'me' (our radio). snr only for links into 'me'.
CREATE TABLE IF NOT EXISTS links_daily (
    day     TEXT NOT NULL,     -- YYYY-MM-DD local
    a       TEXT NOT NULL,
    b       TEXT NOT NULL,
    n       INTEGER NOT NULL DEFAULT 0,
    first_ts INTEGER,
    last_ts INTEGER,
    snr_sum REAL NOT NULL DEFAULT 0,
    snr_n   INTEGER NOT NULL DEFAULT 0,
    rssi_sum REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (day, a, b)
);

-- Who changed what on a node (admin or a managing guest).
CREATE TABLE IF NOT EXISTS node_changes (
    id     INTEGER PRIMARY KEY,
    pubkey TEXT NOT NULL,
    ts     INTEGER NOT NULL,
    who    TEXT NOT NULL,
    what   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS node_changes_pk ON node_changes(pubkey, ts);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS commands (
    id      INTEGER PRIMARY KEY,
    ts      INTEGER NOT NULL,
    cmd     TEXT NOT NULL,
    args    TEXT,
    status  TEXT NOT NULL DEFAULT 'queued',   -- queued | done | error
    result  TEXT,
    done_ts INTEGER
);
"""

NODE_TYPES = {0: "unknown", 1: "companion", 2: "repeater", 3: "room", 4: "sensor"}


def now() -> int:
    return int(time.time())


def connect(path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(path or DB_PATH, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


# Columns added after the first release: (table, column, type). Applied once, safe to re-run.
MIGRATIONS = [
    ("guest_codes", "code_enc", "TEXT"),   # encrypted copy so the admin can view a code again
    ("nodes", "route_mode", "TEXT NOT NULL DEFAULT 'auto'"),   # auto | flood | static
    ("nodes", "static_path", "TEXT"),      # comma-separated hop key prefixes (hex), nearest first
    ("nodes", "route_dirty", "INTEGER NOT NULL DEFAULT 0"),    # set by web when routing changes
    ("polls", "route", "TEXT"),            # flood | direct | static
    ("polls", "path_hex", "TEXT"),         # hops the request/reply used ('' = direct neighbour)
    ("polls", "hash_size", "INTEGER"),     # bytes per hop in path_hex
    ("readings", "route", "TEXT"),
    ("readings", "path_hex", "TEXT"),
    ("readings", "hash_size", "INTEGER"),
    ("nodes", "clock_offset_s", "INTEGER"),   # node clock minus our clock (seconds)
    ("nodes", "clock_checked_at", "INTEGER"),
    ("nodes", "clock_source", "TEXT"),        # login (accurate) | advert (passive)
    ("nodes", "fw_version", "TEXT"),          # from owner-info request, e.g. "v1.11.0-abc123"
    ("nodes", "fw_level", "INTEGER"),         # firmware level number from login reply
    ("nodes", "owner_info", "TEXT"),
    ("nodes", "fw_checked_at", "INTEGER"),
    ("nodes", "fw_error", "TEXT"),
    ("nodes", "static_path2", "TEXT"),        # backup static path, used on attempt 2 of a cycle
    ("nodes", "last_manual_poll", "INTEGER"), # guest 'poll now' rate limit
    ("guest_code_nodes", "manage", "INTEGER NOT NULL DEFAULT 0"),  # guest may manage this node
    ("admin", "username", "TEXT NOT NULL DEFAULT 'admin'"),
    ("notes", "code_id", "INTEGER"),          # guest code that wrote it (NULL = admin)
]


def init(path: str | None = None) -> None:
    os.makedirs(os.path.dirname(path or DB_PATH), exist_ok=True)
    conn = connect(path)
    conn.executescript(SCHEMA)
    for table, col, typ in MIGRATIONS:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if col not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    conn.close()


@contextmanager
def tx(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def get_setting(conn, key, default=None):
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(conn, key, value):
    conn.execute(
        "INSERT INTO settings(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value if isinstance(value, str) or value is None else json.dumps(value)),
    )


def queue_command(conn, cmd: str, **args) -> int:
    cur = conn.execute(
        "INSERT INTO commands(ts,cmd,args) VALUES(?,?,?)", (now(), cmd, json.dumps(args))
    )
    return cur.lastrowid

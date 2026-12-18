"""The real-money ledger: a SEPARATE database file, opened only by
the real-money path, on Windows only.

Paper money lives in ``agent-farm.db`` and always has. Real money
lives here, in ``agent-farm-real.db``, in its own tables, written
only by ``agent_farm.realexec``. There is no shared table, no shared
connection helper, and no code path that reads one ledger expecting
the other: a bug in one mode cannot move numbers in the other, and
the paper record a person has been watching for weeks can never be
mistaken for real results (or the other way round).

What is recorded here:

* ``real_orders`` -- every real order, with the venue's own order
  id, the client order id that makes a retry safe (a repeat send
  with the same client id is the same order at the venue, never a
  second one), the pick and plan it came from, and its status.
* ``real_events`` -- the audit trail: lane enablements, halts,
  confirmations, cancels, unknown-state stops. Mode changes are
  facts with timestamps, never silent.
* ``real_meta`` -- the real-mode state itself (which lanes are on,
  first-order confirmations, the halt flag). If this file does not
  exist, real mode is off -- absence means paper.
"""
import json
import sqlite3
import threading
import time
from pathlib import Path

_FILE = "agent-farm-real.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS real_meta(
 key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS real_orders(
 id INTEGER PRIMARY KEY,
 ts REAL, lane TEXT, venue TEXT, symbol TEXT, side TEXT,
 qty REAL, price REAL, dollars REAL,
 client_order_id TEXT UNIQUE, venue_order_id TEXT,
 status TEXT, pick_ref TEXT, plan_json TEXT,
 updated_ts REAL);
CREATE INDEX IF NOT EXISTS real_orders_status
 ON real_orders(status);
CREATE TABLE IF NOT EXISTS real_events(
 id INTEGER PRIMARY KEY, ts REAL, kind TEXT, lane TEXT,
 text TEXT, numbers_json TEXT);
"""


def real_db_path(data_dir):
    return Path(data_dir) / _FILE


def exists(data_dir):
    return real_db_path(data_dir).exists()


class RealLedger:
    """One connection, one lock, short transactions. Opened lazily
    and only from the real-money path."""

    def __init__(self, data_dir):
        self.path = real_db_path(data_dir)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path), timeout=30)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.db.executescript(SCHEMA)
            self.db.commit()

    def close(self):
        with self.lock:
            self.db.close()

    # -- mode state ------------------------------------------------------

    def get_meta(self, key, default=None):
        with self.lock:
            row = self.db.execute(
                "SELECT value FROM real_meta WHERE key=?",
                (key,)).fetchone()
            return row[0] if row else default

    def set_meta(self, key, value):
        with self.lock:
            self.db.execute(
                "INSERT INTO real_meta(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)))
            self.db.commit()

    # -- audit ------------------------------------------------------------

    def event(self, kind, text, lane=None, numbers=None, ts=None):
        with self.lock:
            self.db.execute(
                "INSERT INTO real_events(ts,kind,lane,text,"
                "numbers_json) VALUES(?,?,?,?,?)",
                (time.time() if ts is None else ts, kind, lane, text,
                 json.dumps(numbers or {})))
            self.db.commit()

    def events(self, limit=100):
        with self.lock:
            return [dict(r) for r in self.db.execute(
                "SELECT * FROM real_events ORDER BY id DESC LIMIT ?",
                (limit,))]

    # -- orders -------------------------------------------------------------

    def record_order(self, order):
        """Insert as 'sending' BEFORE the venue is called, so a crash
        mid-call leaves a findable record with the client order id --
        the venue can be asked about that exact order instead of the
        send being guessed at or repeated."""
        with self.lock:
            cur = self.db.execute(
                "INSERT INTO real_orders(ts,lane,venue,symbol,side,"
                "qty,price,dollars,client_order_id,venue_order_id,"
                "status,pick_ref,plan_json,updated_ts) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (order["ts"], order["lane"], order["venue"],
                 order["symbol"], order["side"], order["qty"],
                 order["price"], order["dollars"],
                 order["client_order_id"], order.get("venue_order_id"),
                 order.get("status", "sending"), order.get("pick_ref"),
                 json.dumps(order.get("plan") or {}), order["ts"]))
            self.db.commit()
            return cur.lastrowid

    def update_order(self, client_order_id, **fields):
        fields["updated_ts"] = time.time()
        cols = ", ".join("%s=?" % k for k in fields)
        with self.lock:
            self.db.execute(
                "UPDATE real_orders SET %s WHERE client_order_id=?"
                % cols, tuple(fields.values()) + (client_order_id,))
            self.db.commit()

    def order_by_client_id(self, client_order_id):
        with self.lock:
            row = self.db.execute(
                "SELECT * FROM real_orders WHERE client_order_id=?",
                (client_order_id,)).fetchone()
            return dict(row) if row else None

    def orders(self, status=None, limit=200):
        sql = "SELECT * FROM real_orders"
        args = ()
        if status:
            sql += " WHERE status=?"
            args = (status,)
        sql += " ORDER BY id DESC LIMIT ?"
        with self.lock:
            return [dict(r) for r in self.db.execute(
                sql, args + (limit,))]

    def open_orders(self):
        with self.lock:
            return [dict(r) for r in self.db.execute(
                "SELECT * FROM real_orders WHERE status IN "
                "('sending','open','partially_filled','unknown') "
                "ORDER BY id")]

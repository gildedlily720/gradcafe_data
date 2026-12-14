"""SQLite store: every scanned record, every kill reason, every signal, score and alert.

One writer (the engine's event loop) and any number of readers (the web UI's worker threads): the
database runs in WAL mode and each thread gets its own connection, closed once its thread has ended.
A read-only store (``Store(path, readonly=True)``, for ``insiderdesk serve``) opens an existing
database without changing it, so it refuses one written by an earlier version (:class:`OutdatedDatabase`)
that a writable open would bring up to date. All timestamps are UTC ISO strings
(``YYYY-MM-DDTHH:MM:SSZ``); JSON columns are decoded on read.

Bots should use the typed methods. ``query`` / ``execute`` exist for one-off reads in a bot or the
web layer; schema changes belong here, behind ``SCHEMA_VERSION``.
"""

from __future__ import annotations

import functools
import gc
import json
import math
import os
import re
import sqlite3
import stat
import threading
import time
import uuid
import weakref
from collections.abc import Iterable, Sequence
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from .models import (
    BOT_BRIEF,
    BOT_CONVERGENCE,
    ERROR,
    KEPT,
    KILLED,
    SOURCES,
    SRC_POLYMARKET,
    UNPARSED,
    Filing,
    RunStats,
    Score,
    Signal,
)
from .timeutil import iso, parse_date, parse_iso, to_eastern, utcnow

SCHEMA_VERSION = 2  # 2: alerts carry a status and its reason

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS kv (
  key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS http_cache (
  url TEXT PRIMARY KEY, etag TEXT, last_modified TEXT, checked_at TEXT NOT NULL, changed_at TEXT
);

CREATE TABLE IF NOT EXISTS filings (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source TEXT NOT NULL,
  ext_id TEXT NOT NULL,
  url TEXT NOT NULL,
  actor TEXT NOT NULL,
  actor_id TEXT,
  subject TEXT,
  subject_name TEXT,
  form_type TEXT,
  published_at TEXT,
  observed_at TEXT NOT NULL,
  disposition TEXT NOT NULL,
  kill_reason TEXT,
  is_backfill INTEGER NOT NULL DEFAULT 0,
  n_rows INTEGER NOT NULL DEFAULT 0,
  n_kept INTEGER NOT NULL DEFAULT 0,
  payload TEXT NOT NULL DEFAULT '{}',
  UNIQUE (source, ext_id)
);
CREATE INDEX IF NOT EXISTS filings_observed ON filings(observed_at);
CREATE INDEX IF NOT EXISTS filings_source_pub ON filings(source, published_at);
CREATE INDEX IF NOT EXISTS filings_subject ON filings(subject);
-- The overview reads these instead of whole tables: the funnel and history counts, and the tape's
-- newest filings (its ORDER BY), so their cost follows the window, not all the history kept.
CREATE INDEX IF NOT EXISTS filings_funnel ON filings(is_backfill, observed_at, source, disposition, kill_reason);
CREATE INDEX IF NOT EXISTS filings_tape ON filings(COALESCE(published_at, observed_at));
CREATE INDEX IF NOT EXISTS filings_source_tape ON filings(source, COALESCE(published_at, observed_at));

CREATE TABLE IF NOT EXISTS transactions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  filing_id INTEGER NOT NULL REFERENCES filings(id) ON DELETE CASCADE,
  source TEXT NOT NULL,
  seq INTEGER NOT NULL,
  tx_code TEXT NOT NULL,
  direction TEXT NOT NULL,
  disposition TEXT NOT NULL,
  kill_reason TEXT,
  actor TEXT,
  actor_id TEXT,
  actor_role TEXT,
  ticker TEXT,
  issuer_cik TEXT,
  asset_name TEXT,
  asset_type TEXT,
  tx_date TEXT,
  shares REAL,
  price REAL,
  value REAL,
  amount_min REAL,
  amount_max REAL,
  owner TEXT,
  details TEXT NOT NULL DEFAULT '{}',
  UNIQUE (filing_id, seq)
);
CREATE INDEX IF NOT EXISTS tx_ticker_date ON transactions(ticker, tx_date);
CREATE INDEX IF NOT EXISTS tx_issuer_date ON transactions(issuer_cik, tx_date);
CREATE INDEX IF NOT EXISTS tx_actor ON transactions(actor_id);

CREATE TABLE IF NOT EXISTS whales (
  address TEXT PRIMARY KEY,
  rank INTEGER NOT NULL,
  name TEXT,
  pnl REAL,
  volume REAL,
  tracked INTEGER NOT NULL DEFAULT 1,
  first_seen TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  details TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS whale_trades (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ext_id TEXT NOT NULL UNIQUE,
  address TEXT NOT NULL,
  condition_id TEXT NOT NULL,
  token_id TEXT,
  outcome TEXT,
  outcome_index INTEGER,
  side TEXT NOT NULL,
  size REAL,
  price REAL,
  usd REAL,
  traded_at TEXT NOT NULL,
  observed_at TEXT NOT NULL,
  tx_hash TEXT,
  market_slug TEXT,
  event_slug TEXT,
  title TEXT,
  disposition TEXT NOT NULL,
  kill_reason TEXT,
  is_backfill INTEGER NOT NULL DEFAULT 0,
  details TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS wt_market_time ON whale_trades(condition_id, outcome_index, traded_at);
CREATE INDEX IF NOT EXISTS wt_observed ON whale_trades(observed_at);
CREATE INDEX IF NOT EXISTS wt_address ON whale_trades(address, traded_at);
CREATE INDEX IF NOT EXISTS wt_funnel ON whale_trades(is_backfill, observed_at, disposition, kill_reason);

CREATE TABLE IF NOT EXISTS unreadable_rows (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source TEXT NOT NULL,
  key TEXT NOT NULL,
  kill_reason TEXT NOT NULL,
  why TEXT NOT NULL,
  observed_at TEXT NOT NULL,
  is_backfill INTEGER NOT NULL DEFAULT 0,
  UNIQUE(source, key)
);
CREATE INDEX IF NOT EXISTS ur_observed ON unreadable_rows(observed_at);
CREATE INDEX IF NOT EXISTS ur_funnel ON unreadable_rows(is_backfill, observed_at, source, kill_reason);

CREATE TABLE IF NOT EXISTS signals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  key TEXT NOT NULL,
  bot TEXT NOT NULL,
  subject TEXT NOT NULL,
  subject_name TEXT NOT NULL,
  actor TEXT NOT NULL,
  actor_role TEXT,
  direction TEXT NOT NULL,
  amount_usd REAL,
  amount_min REAL,
  amount_max REAL,
  quantity REAL,
  entry_price REAL,
  event_time TEXT,
  published_at TEXT,
  official_url TEXT NOT NULL,
  is_backfill INTEGER NOT NULL DEFAULT 0,
  filing_ids TEXT NOT NULL DEFAULT '[]',
  details TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'new',
  rescore INTEGER NOT NULL DEFAULT 0,
  score REAL,
  score_detail TEXT,
  scored_at TEXT,
  kill_reason TEXT,
  UNIQUE (kind, key)
);
CREATE INDEX IF NOT EXISTS signals_status ON signals(status);
CREATE INDEX IF NOT EXISTS signals_subject ON signals(kind, subject, event_time);
CREATE INDEX IF NOT EXISTS signals_created ON signals(created_at);
CREATE INDEX IF NOT EXISTS signals_funnel ON signals(is_backfill, created_at, kind, status);
CREATE INDEX IF NOT EXISTS signals_changed ON signals(COALESCE(scored_at, updated_at));  -- the state token

CREATE TABLE IF NOT EXISTS alerts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  signal_id INTEGER NOT NULL UNIQUE REFERENCES signals(id) ON DELETE CASCADE,
  kind TEXT NOT NULL,
  subject TEXT NOT NULL,
  score REAL NOT NULL,
  brief TEXT NOT NULL,
  created_at TEXT NOT NULL,
  channel TEXT,
  delivered_at TEXT,
  delivery_error TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  last_attempt_at TEXT,
  status TEXT NOT NULL DEFAULT 'pending',
  status_reason TEXT
);
CREATE INDEX IF NOT EXISTS alerts_created ON alerts(created_at);
CREATE INDEX IF NOT EXISTS alerts_subject ON alerts(kind, subject, created_at);

CREATE TABLE IF NOT EXISTS bot_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  bot TEXT NOT NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  ok INTEGER,
  scanned INTEGER NOT NULL DEFAULT 0,
  kept INTEGER NOT NULL DEFAULT 0,
  killed INTEGER NOT NULL DEFAULT 0,
  unparsed INTEGER NOT NULL DEFAULT 0,
  errors INTEGER NOT NULL DEFAULT 0,
  signals INTEGER NOT NULL DEFAULT 0,
  requests INTEGER NOT NULL DEFAULT 0,
  note TEXT,
  error TEXT
);
CREATE INDEX IF NOT EXISTS bot_runs_bot ON bot_runs(bot, id);
CREATE INDEX IF NOT EXISTS bot_runs_started ON bot_runs(started_at);
CREATE INDEX IF NOT EXISTS bot_runs_last_ok ON bot_runs(bot, id) WHERE ok = 1;
CREATE INDEX IF NOT EXISTS bot_runs_open ON bot_runs(id) WHERE finished_at IS NULL;  -- the state token

CREATE TABLE IF NOT EXISTS entities (
  ticker TEXT PRIMARY KEY,
  cik TEXT,
  name TEXT,
  sic TEXT,
  sic_description TEXT,
  sector TEXT,
  exchange TEXT,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS entities_cik ON entities(cik);

CREATE TABLE IF NOT EXISTS members (
  bioguide TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  chamber TEXT NOT NULL,
  state TEXT,
  district TEXT,
  party TEXT,
  committees TEXT NOT NULL DEFAULT '[]',
  details TEXT NOT NULL DEFAULT '{}',
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_positions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  alert_id INTEGER NOT NULL UNIQUE REFERENCES alerts(id) ON DELETE CASCADE,
  venue TEXT NOT NULL,
  instrument TEXT NOT NULL,
  label TEXT NOT NULL,
  stake_usd REAL NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  entry_price REAL,
  entry_at TEXT,
  quantity REAL,
  last_price REAL,
  last_at TEXT,
  exit_price REAL,
  exit_at TEXT,
  benchmark_entry REAL,
  benchmark_last REAL,
  note TEXT,
  created_at TEXT NOT NULL
);
"""

_JSON_COLUMNS = {"payload", "details", "filing_ids", "score_detail", "committees"}

# Signal lifecycle.
SIG_NEW = "new"  # waiting for CONVERGENCE
# Ended by CONVERGENCE or BRIEF: below the threshold or vetoed, stale_at_first_sight, or score_error; a
# re-score can revive it only while it is younger than ALERT_MAX_AGE_HOURS.
SIG_KILLED = "killed"
SIG_PASSED = "passed"  # cleared the threshold; waiting for BRIEF
SIG_BRIEFED = "briefed"  # an alert exists for it
SIG_SUPPRESSED = "suppressed"  # cleared the threshold but duplicates a recent alert on the same subject
SIGNAL_STATUSES = (SIG_NEW, SIG_KILLED, SIG_PASSED, SIG_BRIEFED, SIG_SUPPRESSED)

# Alert lifecycle. An alert is never deleted: one that is not sent keeps the reason it was not.
ALERT_PENDING = "pending"  # waiting for its first delivery attempt or a retry
ALERT_DELIVERED = "delivered"  # sent; a sent brief cannot be recalled
ALERT_WITHDRAWN = "withdrawn"  # its signal stopped being briefable before the brief went out
ALERT_GIVEN_UP = "given_up"  # delivery failed until the brief was no longer worth sending

# Set by ``insiderdesk demo`` in the database it fills: a desk refuses to run on it, so fictional
# sample records kept with ``--keep`` are never scored, briefed or posted for real.
KV_SAMPLE_DESK = "sample_desk"
ALERT_STATUSES = (ALERT_PENDING, ALERT_DELIVERED, ALERT_WITHDRAWN, ALERT_GIVEN_UP)


def _now() -> str:
    return iso(utcnow())


def _dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, default=str)


def _median(values: Sequence[float]) -> float | int:
    """The median of a sorted, non-empty sequence: the middle value, or the mean of the two
    middle values. A whole number is returned as an ``int`` so it prints as ``24``, not ``24.0``."""
    n = len(values)
    mid = n // 2
    value = values[mid] if n % 2 else (values[mid - 1] + values[mid]) / 2
    return int(value) if float(value).is_integer() else value


def _nearest_rank(values: Sequence[Any], p: float) -> Any:
    """The nearest-rank percentile of a sorted, non-empty sequence: the smallest value with at
    least ``p`` of the values at or below it. Always one of the observed values."""
    n = len(values)
    return values[min(n - 1, max(0, math.ceil(p * n) - 1))]


# A row killed as the repeat of a trade stored from the other report of an amendment pair: the
# disclosure lag counts that trade once, from the row that was not killed for it.
AMENDMENT_REPEATS = frozenset({"ptr_amendment_duplicate", "f4_amendment_duplicate"})


def _from_amendment(form_type: str | None, payload: dict[str, Any], details: Any) -> bool:
    """Whether a row restates an earlier report: the listing numbered its report as an amendment
    (Senate), the report printed "Amended" under the row (House), or the filing is a Form 4/A."""
    amendment = payload.get("amendment")
    if isinstance(amendment, int) and not isinstance(amendment, bool) and amendment > 0:
        return True
    status = details.get("filing_status") if isinstance(details, dict) else None
    return form_type == "4/A" or (isinstance(status, str) and status.strip().lower() == "amended")


def _amended_report_day(payload: dict[str, Any], filed: date) -> date | None:
    """The date of the report an amendment amends, when the source gave it: a Senate amendment's
    heading names it (``report_date``), else the listing's link does (``link_date``). A date after
    the amendment's own filing day cannot be the original's."""
    extra = payload.get("source_extra")
    for key in ("report_date", "link_date"):
        value = extra.get(key) if isinstance(extra, dict) else None
        day = parse_date(value) if isinstance(value, str) else None
        if day is not None and day <= filed:
            return day
    return None


def _filing_day(stamp: str | None) -> date | None:
    """The US Eastern calendar day of a publication stamp. A stamp at exactly midnight UTC is the
    convention for "only the date is known" and already names the day."""
    moment = parse_iso(stamp)
    if moment is None:
        return parse_date(stamp)
    if (moment.hour, moment.minute, moment.second) == (0, 0, 0):
        return moment.date()
    return to_eastern(moment).date()


# A stamp as the store writes it, from 1970 on and not at midnight exactly: its US Eastern day
# depends on its UTC date and hour only, as New York has changed its offset on the hour since then.
_HOURLY_STAMP = re.compile(
    r"(?:19[7-9][0-9]|[2-9][0-9]{3})-[0-9]{2}-[0-9]{2}T(?!00:00:00Z)(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]Z"
)


def _json_object(text: str | None) -> dict[str, Any]:
    try:
        value = json.loads(text) if text else None
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    for key in _JSON_COLUMNS & out.keys():
        raw = out[key]
        if isinstance(raw, str):
            try:
                out[key] = json.loads(raw)
            except ValueError:
                pass
    return out


def _rows(rows: Iterable[sqlite3.Row]) -> list[dict[str, Any]]:
    return [r for r in (_row(x) for x in rows) if r is not None]


def _make_private(path: Path) -> None:
    """Create the database file readable and writable by its owner only, and take the group and
    other bits off an existing one and its -wal and -shm files. SQLite gives the -wal and -shm files
    it creates the mode of the database file. A file this process may not change (owned by someone
    else, on a read-only disk) is left as it is, and a path it cannot create is left to SQLite to
    report."""
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except OSError:  # it exists already, or SQLite will say why it cannot be opened
        pass
    for name in (path.name, f"{path.name}-wal", f"{path.name}-shm"):
        candidate = path.with_name(name)
        try:
            mode = stat.S_IMODE(candidate.stat().st_mode)
            if mode & 0o077:
                candidate.chmod(mode & 0o700)
        except OSError:
            continue


def _alive(thread: threading.Thread | None) -> bool:
    return thread is not None and thread.is_alive()


# How long :meth:`Store.close` waits for other threads to let go of their connections.
CLOSE_WAIT_SECONDS = 2.0


class _Connection(sqlite3.Connection):
    """A connection that can be referenced weakly, and that closes once nothing references it. The
    store never closes a connection another live thread may be using: closing one while its thread
    runs a statement can crash the whole process."""

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:  # noqa: BLE001 - nothing to report to, mid-collection
            pass


def _wait_released(refs: list[weakref.ref[_Connection]], seconds: float) -> None:
    """Interrupt the statements on these connections until their threads let go of them, for
    ``seconds`` at most. An interrupt stops the running statement only, so it is repeated. A
    connection references itself through its statement cache (Python 3.11 and later), so one that
    no thread holds any more is closed by the garbage collector, run here every 0.2 s."""
    deadline = time.monotonic() + seconds
    collect_at = 0.0
    while True:
        refs = [ref for ref in refs if ref() is not None]
        now = time.monotonic()
        if not refs or now >= deadline:
            return
        if now >= collect_at:
            gc.collect()
            collect_at = now + 0.2
            continue
        for ref in refs:
            _interrupt(ref())
        time.sleep(0.01)


def _interrupt(conn: sqlite3.Connection | None) -> None:
    try:
        if conn is not None:
            conn.interrupt()  # safe from any thread, unlike close()
    except sqlite3.Error:  # closed meanwhile
        pass


def _check_desk(conn: sqlite3.Connection) -> None:
    """Refuse a database that is not a desk's (a mistyped path to some other SQLite file)."""
    found = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name IN ('filings', 'signals', 'bot_runs')"
    ).fetchone()[0]
    if found != 3:
        raise sqlite3.DatabaseError(
            "not an insiderdesk database (it has no filings, signals or bot_runs table)"
        )


class OutdatedDatabase(sqlite3.DatabaseError):
    """A desk's database written by an earlier version: a read-only store cannot bring it up to date."""

    def __init__(self, missing: list[str]):
        self.missing = missing
        super().__init__(
            f"written by an earlier version of insiderdesk (it has no {', '.join(missing)}); a read-only "
            "open does not upgrade it, opening it once for writing does (insiderdesk run, once or stats)"
        )


@functools.lru_cache(maxsize=1)
def _schema_columns() -> dict[str, tuple[str, ...]]:
    """Every table :data:`SCHEMA` creates, with its columns."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(SCHEMA)
        tables = [
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY rowid")
            if not row[0].startswith("sqlite_")
        ]
        return {t: tuple(row[1] for row in conn.execute(f"PRAGMA table_info({t})")) for t in tables}
    finally:
        conn.close()


def _check_up_to_date(conn: sqlite3.Connection) -> None:
    """Refuse a database that lacks a table or column of :data:`SCHEMA`, which a writable open (or
    :meth:`Store._migrate`) would add: reads that use it would fail one by one. A missing index or
    meta row slows nothing down that matters, and is not refused."""
    missing: list[str] = []
    for table, columns in _schema_columns().items():
        found = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if not found:
            missing.append(f"table {table}")
        else:
            missing.extend(f"{table}.{column}" for column in columns if column not in found)
    if missing:
        raise OutdatedDatabase(missing)


class Store:
    def __init__(self, path: str | Path, *, readonly: bool = False):
        self.readonly = readonly
        if readonly:
            self._open_readonly(Path(path))
            return
        self._memory = str(path) == ":memory:"
        if self._memory:
            # A private shared-cache database so every thread's connection sees the same data.
            self._uri = f"file:insiderdesk-{uuid.uuid4().hex}?mode=memory&cache=shared"
        else:
            self.path = Path(path)
            # The database holds the Senate session cookie and the desk's records: only its owner may
            # read it. A folder made here is private too; an existing one (a home folder, /tmp) is not
            # changed.
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            _make_private(self.path)
            self._uri = ""
        self._local = threading.local()
        self._all: list[sqlite3.Connection] = []
        self._all_lock = threading.Lock()
        self._closed = False
        self._owners: dict[sqlite3.Connection, weakref.ref[threading.Thread]] = {}
        self._anchor = self._connect(anchor=True)  # keeps an in-memory database alive
        with self._anchor:
            self._anchor.executescript(SCHEMA)
            self._migrate(self._anchor)
            self._anchor.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(SCHEMA_VERSION),),
            )

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Bring a database written by an earlier version up to :data:`SCHEMA` (safe to repeat)."""
        alert_columns = {row["name"] for row in conn.execute("PRAGMA table_info(alerts)")}
        if "status" not in alert_columns:  # schema 1: an alert was only delivered or not
            conn.execute("ALTER TABLE alerts ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'")
            conn.execute("ALTER TABLE alerts ADD COLUMN status_reason TEXT")
            conn.execute("UPDATE alerts SET status = ? WHERE delivered_at IS NOT NULL", (ALERT_DELIVERED,))

    def _open_readonly(self, path: Path) -> None:
        """Open an existing desk's database for reading only (``insiderdesk serve``): no folder, no
        file, no schema, no meta row and no journal change, and every write is refused.

        A missing file raises :class:`FileNotFoundError` instead of becoming a new empty desk. SQLite
        reads a WAL database through a shared-memory file (``-shm``) beside it; in a folder this
        process cannot write, with no such file there, the open fails with a plain reason. It is not
        read as immutable instead: a desk may start writing meanwhile, and those reads would be wrong.
        """
        if str(path) == ":memory:":
            raise ValueError("a read-only store needs a database file")
        if not path.is_file():
            raise FileNotFoundError(f"no database at {path}")
        self._memory = False
        self.path = path
        self._local = threading.local()
        self._all = []
        self._all_lock = threading.Lock()
        self._closed = False
        self._owners = {}
        try:
            self._anchor = self._open_checked(f"{path.resolve().as_uri()}?mode=ro")
        except sqlite3.OperationalError as exc:
            if Path(f"{path}-shm").exists() or os.access(path.parent, os.W_OK):
                raise
            raise sqlite3.OperationalError(
                f"{exc}: its folder is read-only here, and SQLite must create {path.name}-shm beside it to "
                "read a desk's database safely. Serve a copy of the file, or let this user write to the folder."
            ) from exc

    def _open_checked(self, uri: str) -> sqlite3.Connection:
        self._uri = uri
        try:
            conn = self._connect(anchor=True)
            _check_desk(conn)  # the first read: SQLite opens the file lazily
            _check_up_to_date(conn)
        except BaseException:
            self.close()
            raise
        return conn

    # -- connections -----------------------------------------------------------------------------
    def _connect(self, *, anchor: bool = False) -> sqlite3.Connection:
        """A new connection for the calling thread, or the store's own (``anchor``), refused once
        the store is closed."""
        if self._uri:  # an in-memory database, or a file opened read-only
            conn = sqlite3.connect(
                self._uri, uri=True, check_same_thread=False, timeout=10, factory=_Connection
            )
        else:
            conn = sqlite3.connect(self.path, check_same_thread=False, timeout=10, factory=_Connection)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=10000")
        with self._all_lock:
            if not self._closed:
                self._all.append(conn)
                if not anchor:
                    self._owners[conn] = weakref.ref(threading.current_thread())
                return conn
        conn.close()
        raise sqlite3.ProgrammingError("Cannot operate on a closed database.")

    @property
    def conn(self) -> sqlite3.Connection:
        local = self._local
        conn = getattr(local, "conn", None)
        if conn is None:
            self._close_orphans()
            conn = local.conn = self._connect()
        return conn

    def set_busy_timeout(self, seconds: float) -> None:
        """How long this thread's statements wait for a lock another connection holds before they
        fail with "database is locked" (10 s unless set). Other threads' connections keep theirs."""
        self.conn.execute(f"PRAGMA busy_timeout={max(0, round(seconds * 1000))}")

    def _close_orphans(self) -> None:
        """Close the connections of threads that have ended. Server worker threads come and go all
        day; each would otherwise leave its connection, and its file descriptors, open until
        :meth:`close`. So the store holds at most one connection per live thread, plus the ones of
        threads that ended since a thread last opened one."""
        with self._all_lock:
            gone = [c for c, owner in self._owners.items() if not _alive(owner())]
            for conn in gone:
                del self._owners[conn]
                self._all.remove(conn)
        for conn in gone:  # no live thread uses these any more
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def close(self) -> None:
        """Close every connection, and refuse new ones. Another live thread's connection is not
        closed under it: its statement is interrupted (that thread gets an OperationalError), and
        the connection closes once its thread lets go of it, which this waits for briefly."""
        me = threading.current_thread()
        with self._all_lock:
            self._closed = True
            conns, self._all = self._all, []
            owners, self._owners = self._owners, {}
        self._local = threading.local()
        busy: list[weakref.ref[_Connection]] = []
        while conns:
            conn = conns.pop()
            owner = owners.pop(conn, None)
            thread = owner() if owner is not None else None
            if thread is not me and _alive(thread):
                _interrupt(conn)
                busy.append(weakref.ref(conn))
            else:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            del conn
        _wait_released(busy, CLOSE_WAIT_SECONDS)

    @contextmanager
    def tx(self):
        """A write transaction on this thread's connection (commit on success, rollback on error).
        Inside :meth:`atomic` it is a savepoint instead: undone on its own error, committed only
        with the whole block."""
        conn = self.conn
        if not getattr(self._local, "atomic", False):
            with conn:
                yield conn
            return
        conn.execute("SAVEPOINT tx")
        try:
            yield conn
        except BaseException:
            if conn.in_transaction:  # an error SQLite answered with a full rollback left no savepoint
                conn.execute("ROLLBACK TO tx")
                conn.execute("RELEASE tx")
            raise
        conn.execute("RELEASE tx")

    @contextmanager
    def atomic(self):
        """One transaction around several writes on this thread's connection, such as a filing and
        its signals: all of them are committed at the end, or none on an error. Nothing inside may
        ``await``: the bots on the event loop share this connection."""
        conn = self.conn
        if getattr(self._local, "atomic", False):
            yield conn  # already inside one: part of it
            return
        self._local.atomic = True
        try:
            with conn:
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                yield conn
        finally:
            self._local.atomic = False

    # -- generic access --------------------------------------------------------------------------
    def query(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> list[dict[str, Any]]:
        return _rows(self.conn.execute(sql, params).fetchall())

    def query_one(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> dict[str, Any] | None:
        return _row(self.conn.execute(sql, params).fetchone())

    def scalar(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> Any:
        row = self.conn.execute(sql, params).fetchone()
        return row[0] if row is not None else None

    def execute(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> int:
        with self.tx() as conn:
            return conn.execute(sql, params).rowcount

    # -- key/value state (cursors, session cookies, feature state) -------------------------------
    def kv_get(self, key: str, default: Any = None) -> Any:
        raw = self.scalar("SELECT value FROM kv WHERE key = ?", (key,))
        if raw is None:
            return default
        try:
            return json.loads(raw)
        except ValueError:
            return default

    def kv_set(self, key: str, value: Any) -> None:
        self.execute(
            "INSERT INTO kv(key, value, updated_at) VALUES(?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, _dumps(value), _now()),
        )

    def kv_delete(self, key: str) -> None:
        self.execute("DELETE FROM kv WHERE key = ?", (key,))

    # -- conditional-request validators ----------------------------------------------------------
    def cache_validators(self, url: str) -> dict[str, Any] | None:
        return self.query_one("SELECT * FROM http_cache WHERE url = ?", (url,))

    def cache_store(self, url: str, etag: str | None, last_modified: str | None, *, changed: bool) -> None:
        now = _now()
        self.execute(
            "INSERT INTO http_cache(url, etag, last_modified, checked_at, changed_at) VALUES(?, ?, ?, ?, ?) "
            "ON CONFLICT(url) DO UPDATE SET checked_at = excluded.checked_at, "
            "etag = CASE WHEN ? THEN excluded.etag ELSE http_cache.etag END, "
            "last_modified = CASE WHEN ? THEN excluded.last_modified ELSE http_cache.last_modified END, "
            "changed_at = CASE WHEN ? THEN excluded.changed_at ELSE http_cache.changed_at END",
            (url, etag, last_modified, now, now if changed else None, changed, changed, changed),
        )

    def cache_forget(self, url: str) -> None:
        self.execute("DELETE FROM http_cache WHERE url = ?", (url,))

    # -- filings and their rows ------------------------------------------------------------------
    def has_filing(self, source: str, ext_id: str) -> bool:
        return (
            self.scalar("SELECT 1 FROM filings WHERE source = ? AND ext_id = ?", (source, ext_id)) is not None
        )

    def known_filing_ids(
        self, source: str, ext_ids: Iterable[str], *, include_errors: bool = False
    ) -> set[str]:
        """Which of ``ext_ids`` are already stored. Filings stored as ERROR count as unknown (so they
        are retried) unless ``include_errors`` is set."""
        ids = list(dict.fromkeys(ext_ids))
        found: set[str] = set()
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            marks = ",".join("?" * len(chunk))
            sql = f"SELECT ext_id FROM filings WHERE source = ? AND ext_id IN ({marks})"
            if not include_errors:
                sql += f" AND disposition != '{ERROR}'"
            found.update(r[0] for r in self.conn.execute(sql, (source, *chunk)))
        return found

    def save_filing(self, filing: Filing) -> tuple[int, bool]:
        """Insert a filing and its rows atomically. Returns ``(id, created)``.

        Idempotent: an existing ``(source, ext_id)`` is left untouched and ``created`` is False,
        except when the stored copy is an ERROR placeholder, which is replaced (a successful retry).
        """
        if filing.source not in SOURCES or filing.source == SRC_POLYMARKET:
            raise ValueError(f"save_filing: unsupported source {filing.source!r}")
        with self.tx() as conn:
            existing = conn.execute(
                "SELECT id, disposition FROM filings WHERE source = ? AND ext_id = ?",
                (filing.source, filing.ext_id),
            ).fetchone()
            if existing is not None:
                if existing["disposition"] != ERROR or filing.disposition == ERROR:
                    return int(existing["id"]), False
                conn.execute("DELETE FROM filings WHERE id = ?", (existing["id"],))
            rows = filing.transactions
            cur = conn.execute(
                "INSERT INTO filings(source, ext_id, url, actor, actor_id, subject, subject_name, form_type, "
                "published_at, observed_at, disposition, kill_reason, is_backfill, n_rows, n_kept, payload) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    filing.source,
                    filing.ext_id,
                    filing.url,
                    filing.actor,
                    filing.actor_id,
                    filing.subject,
                    filing.subject_name,
                    filing.form_type,
                    filing.published_at,
                    _now(),
                    filing.disposition,
                    filing.kill_reason,
                    int(filing.is_backfill),
                    len(rows),
                    sum(1 for t in rows if t.disposition == KEPT),
                    _dumps(filing.payload),
                ),
            )
            filing_id = int(cur.lastrowid)
            conn.executemany(
                "INSERT INTO transactions(filing_id, source, seq, tx_code, direction, disposition, kill_reason, "
                "actor, actor_id, actor_role, ticker, issuer_cik, asset_name, asset_type, tx_date, shares, price, "
                "value, amount_min, amount_max, owner, details) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        filing_id,
                        filing.source,
                        t.seq,
                        t.tx_code,
                        t.direction,
                        t.disposition,
                        t.kill_reason,
                        t.actor,
                        t.actor_id,
                        t.actor_role,
                        t.ticker.upper() if t.ticker else None,
                        t.details.get("issuer_cik"),
                        t.asset_name,
                        t.asset_type,
                        t.tx_date,
                        t.shares,
                        t.price,
                        t.value,
                        t.amount_min,
                        t.amount_max,
                        t.owner,
                        _dumps(t.details),
                    )
                    for t in rows
                ],
            )
            return filing_id, True

    def get_filing(self, filing_id: int) -> dict[str, Any] | None:
        return self.query_one("SELECT * FROM filings WHERE id = ?", (filing_id,))

    def find_filing(self, source: str, ext_id: str) -> dict[str, Any] | None:
        return self.query_one("SELECT * FROM filings WHERE source = ? AND ext_id = ?", (source, ext_id))

    def filing_rows(self, filing_id: int) -> list[dict[str, Any]]:
        return self.query("SELECT * FROM transactions WHERE filing_id = ? ORDER BY seq", (filing_id,))

    def recent_filings(
        self,
        *,
        source: str | None = None,
        disposition: str | None = None,
        since: str | None = None,
        limit: int = 100,
        include_backfill: bool = True,
    ) -> list[dict[str, Any]]:
        where, params = ["1=1"], []
        if source:
            where.append("source = ?")
            params.append(source)
        if disposition:
            where.append("disposition = ?")
            params.append(disposition)
        if since:
            where.append("observed_at >= ?")
            params.append(since)
        if not include_backfill:
            where.append("is_backfill = 0")
        params.append(int(limit))
        return self.query(
            f"SELECT * FROM filings WHERE {' AND '.join(where)} "
            "ORDER BY COALESCE(published_at, observed_at) DESC, id DESC LIMIT ?",
            params,
        )

    def kept_rows(
        self,
        *,
        source: str | Sequence[str] | None = None,
        ticker: str | None = None,
        issuer_cik: str | None = None,
        direction: str | None = None,
        since_date: str | None = None,
        until_date: str | None = None,
        limit: int = 2000,
    ) -> list[dict[str, Any]]:
        """Rows that survived a hard filter, joined with their filing. The basis of every cluster and
        cross-source check. ``since_date`` / ``until_date`` bound the *transaction* date (inclusive)."""
        where, params = ["t.disposition = ?"], [KEPT]
        if source:
            sources = [source] if isinstance(source, str) else list(source)
            where.append(f"t.source IN ({','.join('?' * len(sources))})")
            params.extend(sources)
        if ticker and issuer_cik:
            where.append("(t.ticker = ? OR t.issuer_cik = ?)")
            params.extend([ticker.upper(), issuer_cik])
        elif ticker:
            where.append("t.ticker = ?")
            params.append(ticker.upper())
        elif issuer_cik:
            where.append("t.issuer_cik = ?")
            params.append(issuer_cik)
        if direction:
            where.append("t.direction = ?")
            params.append(direction)
        if since_date:
            where.append("t.tx_date >= ?")
            params.append(since_date)
        if until_date:
            where.append("t.tx_date <= ?")
            params.append(until_date)
        params.append(int(limit))
        return self.query(
            "SELECT t.*, f.ext_id AS filing_ext_id, f.url AS filing_url, f.published_at AS published_at, "
            "f.form_type AS form_type, f.subject_name AS subject_name, f.is_backfill AS is_backfill "
            f"FROM transactions t JOIN filings f ON f.id = t.filing_id WHERE {' AND '.join(where)} "
            "ORDER BY t.tx_date DESC, t.id DESC LIMIT ?",
            params,
        )

    # -- whales ----------------------------------------------------------------------------------
    def replace_tracked_whales(self, whales: Sequence[dict[str, Any]]) -> None:
        """Set the tracked wallet list (``address``, ``rank``, optional ``name``/``pnl``/``volume``/``details``).
        Wallets that dropped off the list are kept for history but marked untracked."""
        now = _now()
        with self.tx() as conn:
            conn.execute("UPDATE whales SET tracked = 0")
            for w in whales:
                conn.execute(
                    "INSERT INTO whales(address, rank, name, pnl, volume, tracked, first_seen, updated_at, details) "
                    "VALUES(?,?,?,?,?,1,?,?,?) ON CONFLICT(address) DO UPDATE SET rank = excluded.rank, "
                    "name = excluded.name, pnl = excluded.pnl, volume = excluded.volume, tracked = 1, "
                    "updated_at = excluded.updated_at, details = excluded.details",
                    (
                        str(w["address"]).lower(),
                        int(w["rank"]),
                        w.get("name"),
                        w.get("pnl"),
                        w.get("volume"),
                        now,
                        now,
                        _dumps(w.get("details") or {}),
                    ),
                )

    def tracked_whales(self) -> list[dict[str, Any]]:
        return self.query("SELECT * FROM whales WHERE tracked = 1 ORDER BY rank")

    def whale(self, address: str) -> dict[str, Any] | None:
        return self.query_one("SELECT * FROM whales WHERE address = ?", (address.lower(),))

    def save_whale_trades(self, trades: Sequence[dict[str, Any]]) -> list[int]:
        """Insert fills, ignoring ones already stored (by ``ext_id``). Returns the ids of new rows.

        Required keys: ext_id, address, condition_id, side, traded_at, disposition. Optional: token_id,
        outcome, outcome_index, size, price, usd, tx_hash, market_slug, event_slug, title, kill_reason,
        is_backfill, details.
        """
        now = _now()
        new_ids: list[int] = []
        with self.tx() as conn:
            for t in trades:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO whale_trades(ext_id, address, condition_id, token_id, outcome, "
                    "outcome_index, side, size, price, usd, traded_at, observed_at, tx_hash, market_slug, "
                    "event_slug, title, disposition, kill_reason, is_backfill, details) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        t["ext_id"],
                        str(t["address"]).lower(),
                        t["condition_id"],
                        t.get("token_id"),
                        t.get("outcome"),
                        t.get("outcome_index"),
                        str(t["side"]).upper(),
                        t.get("size"),
                        t.get("price"),
                        t.get("usd"),
                        t["traded_at"],
                        now,
                        t.get("tx_hash"),
                        t.get("market_slug"),
                        t.get("event_slug"),
                        t.get("title"),
                        t["disposition"],
                        t.get("kill_reason"),
                        int(bool(t.get("is_backfill"))),
                        _dumps(t.get("details") or {}),
                    ),
                )
                if cur.rowcount:
                    new_ids.append(int(cur.lastrowid))
        return new_ids

    def save_unreadable_rows(
        self, source: str, kill_reason: str, rows: Iterable[tuple[str, str, bool]]
    ) -> dict[str, int]:
        """Record rows of a feed that could not be read at all, each once (by ``key``).

        ``rows`` are ``(key, why, is_backfill)``: ``key`` is stable for the same served row, ``why``
        the parser's reason. Nothing else of such a row is stored, because nothing else of it can be
        trusted. The funnel counts each one as scanned and unreadable, as it counts an unparsed
        filing. Returns how many rows were new, by ``why``.
        """
        now = _now()
        fresh: dict[str, int] = {}
        with self.tx() as conn:
            for key, why, backfill in rows:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO unreadable_rows(source, key, kill_reason, why, observed_at, "
                    "is_backfill) VALUES(?,?,?,?,?,?)",
                    (source, key, kill_reason, why, now, int(bool(backfill))),
                )
                if cur.rowcount:
                    fresh[why] = fresh.get(why, 0) + 1
        return fresh

    def unreadable_reasons(self, source: str) -> dict[str, int]:
        """How many unreadable rows of ``source`` were recorded, by the parser's reason."""
        return {
            row["why"]: int(row["n"])
            for row in self.conn.execute(
                "SELECT why, COUNT(*) AS n FROM unreadable_rows WHERE source = ? GROUP BY why ORDER BY why",
                (source,),
            )
        }

    def whale_trades(
        self,
        *,
        since: str | None = None,
        until: str | None = None,
        condition_id: str | None = None,
        outcome_index: int | None = None,
        side: str | None = None,
        address: str | None = None,
        limit: int = 5000,
    ) -> list[dict[str, Any]]:
        where, params = ["1=1"], []
        if since:
            where.append("traded_at >= ?")
            params.append(since)
        if until:
            where.append("traded_at <= ?")
            params.append(until)
        if condition_id:
            where.append("condition_id = ?")
            params.append(condition_id)
        if outcome_index is not None:
            where.append("outcome_index = ?")
            params.append(outcome_index)
        if side:
            where.append("side = ?")
            params.append(side.upper())
        if address:
            where.append("address = ?")
            params.append(address.lower())
        params.append(int(limit))
        return self.query(
            f"SELECT * FROM whale_trades WHERE {' AND '.join(where)} ORDER BY traded_at DESC, id DESC LIMIT ?",
            params,
        )

    def set_whale_trade_details(self, trade_id: int, details: dict[str, Any]) -> None:
        """Replace the ``details`` of one stored whale fill (WHALE TRACKER's notes on it)."""
        with self.tx() as conn:
            conn.execute("UPDATE whale_trades SET details = ? WHERE id = ?", (_dumps(details), int(trade_id)))

    def set_whale_trade_disposition(
        self, ids: Sequence[int], disposition: str, kill_reason: str | None
    ) -> None:
        if not ids:
            return
        with self.tx() as conn:
            conn.executemany(
                "UPDATE whale_trades SET disposition = ?, kill_reason = ? WHERE id = ?",
                [(disposition, kill_reason, int(i)) for i in ids],
            )

    # -- signals ---------------------------------------------------------------------------------
    def upsert_signal(self, signal: Signal) -> tuple[int, bool]:
        """Insert a signal, or refresh the facts of an existing one with the same ``(kind, key)``.

        A refreshed signal keeps its score and status but is flagged for re-scoring. Returns
        ``(id, created)``.
        """
        now = _now()
        with self.tx() as conn:
            existing = conn.execute(
                "SELECT id FROM signals WHERE kind = ? AND key = ?", (signal.kind, signal.key)
            ).fetchone()
            values = (
                signal.bot,
                signal.subject,
                signal.subject_name,
                signal.actor,
                signal.actor_role,
                signal.direction,
                signal.amount_usd,
                signal.amount_min,
                signal.amount_max,
                signal.quantity,
                signal.entry_price,
                signal.event_time,
                signal.published_at,
                signal.official_url,
                int(signal.is_backfill),
                _dumps(signal.filing_ids),
                _dumps(signal.details),
            )
            if existing is None:
                cur = conn.execute(
                    "INSERT INTO signals(kind, key, bot, subject, subject_name, actor, actor_role, direction, "
                    "amount_usd, amount_min, amount_max, quantity, entry_price, event_time, published_at, "
                    "official_url, is_backfill, filing_ids, details, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (signal.kind, signal.key, *values, now, now),
                )
                return int(cur.lastrowid), True
            conn.execute(
                "UPDATE signals SET bot=?, subject=?, subject_name=?, actor=?, actor_role=?, direction=?, "
                "amount_usd=?, amount_min=?, amount_max=?, quantity=?, entry_price=?, event_time=?, "
                "published_at=?, official_url=?, is_backfill=?, filing_ids=?, details=?, updated_at=?, rescore=1 "
                "WHERE id=?",
                (*values, now, existing["id"]),
            )
            return int(existing["id"]), False

    def get_signal(self, signal_id: int) -> dict[str, Any] | None:
        return self.query_one("SELECT * FROM signals WHERE id = ?", (signal_id,))

    def find_signal(self, kind: str, key: str) -> dict[str, Any] | None:
        return self.query_one("SELECT * FROM signals WHERE kind = ? AND key = ?", (kind, key))

    def signals(
        self,
        *,
        status: str | Sequence[str] | None = None,
        kind: str | None = None,
        subject: str | None = None,
        since: str | None = None,
        include_backfill: bool = True,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        where, params = ["1=1"], []
        if status:
            statuses = [status] if isinstance(status, str) else list(status)
            where.append(f"status IN ({','.join('?' * len(statuses))})")
            params.extend(statuses)
        if kind:
            where.append("kind = ?")
            params.append(kind)
        if subject:
            where.append("subject = ?")
            params.append(subject)
        if since:
            where.append("created_at >= ?")
            params.append(since)
        if not include_backfill:
            where.append("is_backfill = 0")
        params.append(int(limit))
        return self.query(
            f"SELECT * FROM signals WHERE {' AND '.join(where)} "
            "ORDER BY COALESCE(published_at, created_at) DESC, id DESC LIMIT ?",
            params,
        )

    def signals_to_score(self, limit: int = 500) -> list[dict[str, Any]]:
        """New signals, plus ones whose evidence changed since they were scored (oldest first)."""
        return self.query(
            "SELECT * FROM signals WHERE status = ? OR rescore = 1 ORDER BY id LIMIT ?", (SIG_NEW, int(limit))
        )

    def mark_rescore(
        self,
        kind: str,
        subject: str,
        *,
        since: str | None = None,
        exclude_id: int | None = None,
        direction: str | None = None,
        event_since: str | None = None,
        event_until: str | None = None,
    ) -> int:
        """Flag earlier signals on the same subject for re-scoring (their evidence changed).
        ``since`` bounds when they were published; ``event_since`` / ``event_until`` bound their
        event date, inclusive (a signal without one is left alone); ``direction`` their side."""
        sql = "UPDATE signals SET rescore = 1 WHERE kind = ? AND subject = ?"
        params: list[Any] = [kind, subject]
        if since:
            sql += " AND COALESCE(published_at, created_at) >= ?"
            params.append(since)
        if direction:
            sql += " AND direction = ?"
            params.append(direction)
        if event_since:
            sql += " AND event_time >= ?"
            params.append(event_since)
        if event_until:
            sql += " AND event_time <= ?"
            params.append(event_until)
        if exclude_id is not None:
            sql += " AND id != ?"
            params.append(exclude_id)
        return self.execute(sql, params)

    def save_score(
        self, signal_id: int, score: Score, *, status: str, kill_reason: str | None = None
    ) -> None:
        if status not in SIGNAL_STATUSES:
            raise ValueError(f"unknown signal status {status!r}")
        self.execute(
            "UPDATE signals SET score = ?, score_detail = ?, scored_at = ?, status = ?, kill_reason = ?, rescore = 0 "
            "WHERE id = ?",
            (score.total, _dumps(score.to_dict()), _now(), status, kill_reason, signal_id),
        )

    def set_signal_status(self, signal_id: int, status: str, kill_reason: str | None = None) -> None:
        if status not in SIGNAL_STATUSES:
            raise ValueError(f"unknown signal status {status!r}")
        self.execute(
            "UPDATE signals SET status = ?, kill_reason = ? WHERE id = ?", (status, kill_reason, signal_id)
        )

    def suppress_signal(self, signal_id: int, kill_reason: str) -> None:
        """Hold back a signal that is not scored again (it waits for BRIEF, or its brief was superseded)
        and record when that was decided: ``scored_at`` moves with the status, in one UPDATE, so a brief
        that holds it back and then never goes out re-opens it (:meth:`_reopen_held_back`)."""
        self.execute(
            "UPDATE signals SET status = ?, kill_reason = ?, scored_at = ? WHERE id = ?",
            (SIG_SUPPRESSED, kill_reason, _now(), signal_id),
        )

    def reopen_suppressed(
        self, kind: str, subject: str, *, exclude_id: int | None = None, since: str | None = None
    ) -> int:
        """Flag the signals held back as duplicates on one subject for re-scoring: the brief that held
        them back will not go out, so the strongest of them may. ``since`` keeps those decided since
        then (scored, or recorded when never scored)."""
        with self.tx() as conn:
            return self._reopen(conn, kind, subject, exclude_id=exclude_id, since=since)

    def reopen_held_back(self, signal_id: int, cooldown_hours: float | None) -> int:
        """Re-open the duplicates a passed signal may have held back, now that it will not be briefed
        or will go out at a lower score. With a brief not sent yet, those the brief held back
        (:meth:`_reopen_held_back`); while it waits for BRIEF, those decided in the pass that passed
        it or later: the suppressed signals on its subject decided at most ``cooldown_hours`` before
        it was first recorded, or since (all of them when ``cooldown_hours`` is None)."""
        with self.tx() as conn:
            pending = conn.execute(
                "SELECT id FROM alerts WHERE signal_id = ? AND status = ?", (signal_id, ALERT_PENDING)
            ).fetchone()
            if pending is not None:
                return self._reopen_held_back(conn, int(pending["id"]), cooldown_hours)
            row = conn.execute(
                "SELECT kind, subject, created_at FROM signals WHERE id = ?", (signal_id,)
            ).fetchone()
            if row is None:
                return 0
            first = parse_iso(row["created_at"])
            since = (
                iso(first - timedelta(hours=cooldown_hours)) if first and cooldown_hours is not None else None
            )
            return self._reopen(conn, row["kind"], row["subject"], exclude_id=signal_id, since=since)

    @staticmethod
    def _reopen(
        conn: sqlite3.Connection, kind: str, subject: str, *, exclude_id: int | None, since: str | None
    ) -> int:
        sql = "UPDATE signals SET rescore = 1 WHERE kind = ? AND subject = ? AND status = ?"
        params: list[Any] = [kind, subject, SIG_SUPPRESSED]
        if exclude_id is not None:
            sql += " AND id != ?"
            params.append(exclude_id)
        if since:
            sql += " AND COALESCE(scored_at, created_at) >= ?"
            params.append(since)
        return conn.execute(sql, params).rowcount

    def _reopen_held_back(self, conn: sqlite3.Connection, alert_id: int, cooldown_hours: float | None) -> int:
        """Re-open the duplicates an alert that will not go out may have held back: the suppressed
        signals on its subject decided at most ``cooldown_hours`` before its signal was first recorded,
        or since (a signal it held back was decided in the pass that chose it, or later). All of them
        when ``cooldown_hours`` is None."""
        row = conn.execute(
            "SELECT a.kind, a.subject, a.signal_id, a.created_at, s.created_at AS first_seen "
            "FROM alerts a LEFT JOIN signals s ON s.id = a.signal_id WHERE a.id = ?",
            (alert_id,),
        ).fetchone()
        since = None
        stamps = [t for t in (parse_iso(row["created_at"]), parse_iso(row["first_seen"])) if t is not None]
        if cooldown_hours is not None and stamps:
            since = iso(min(stamps) - timedelta(hours=cooldown_hours))
        return self._reopen(conn, row["kind"], row["subject"], exclude_id=row["signal_id"], since=since)

    # -- alerts ----------------------------------------------------------------------------------
    def create_alert(
        self, signal_id: int, *, kind: str, subject: str, score: float, brief: str
    ) -> tuple[int, bool]:
        """One alert per signal. Returns ``(id, created)``; marks the signal briefed.

        A signal whose alert was withdrawn and that passes again (its veto lifted) gets that alert
        written afresh, the earlier withdrawal kept in ``status_reason``. A signal that still has its
        alert is marked briefed again and its alert left as it is.
        """
        now = _now()
        with self.tx() as conn:
            existing = conn.execute(
                "SELECT id, status, status_reason FROM alerts WHERE signal_id = ?", (signal_id,)
            ).fetchone()
            if existing is not None and existing["status"] != ALERT_WITHDRAWN:
                conn.execute("UPDATE signals SET status = ? WHERE id = ?", (SIG_BRIEFED, signal_id))
                return int(existing["id"]), False
            if existing is None:
                alert_id = int(
                    conn.execute(
                        "INSERT INTO alerts(signal_id, kind, subject, score, brief, created_at) VALUES(?,?,?,?,?,?)",
                        (signal_id, kind, subject, score, brief, now),
                    ).lastrowid
                )
            else:
                alert_id = int(existing["id"])
                conn.execute(
                    "UPDATE alerts SET kind = ?, subject = ?, score = ?, brief = ?, created_at = ?, channel = NULL, "
                    "delivered_at = NULL, delivery_error = NULL, attempts = 0, last_attempt_at = NULL, "
                    "status = ?, status_reason = ? WHERE id = ?",
                    (kind, subject, score, brief, now, ALERT_PENDING,
                     f"written again after a withdrawal: {existing['status_reason'] or ''}"[:500], alert_id),
                )  # fmt: skip
            conn.execute("UPDATE signals SET status = ? WHERE id = ?", (SIG_BRIEFED, signal_id))
            return alert_id, True

    def alert_for_signal(self, signal_id: int) -> dict[str, Any] | None:
        return self.query_one("SELECT * FROM alerts WHERE signal_id = ?", (signal_id,))

    def pending_alerts(self, max_attempts: int | None = None) -> list[dict[str, Any]]:
        """Alerts still to be delivered, oldest first; ``max_attempts`` keeps those tried fewer times."""
        sql = "SELECT * FROM alerts WHERE status = ?"
        params: list[Any] = [ALERT_PENDING]
        if max_attempts is not None:
            sql += " AND attempts < ?"
            params.append(int(max_attempts))
        return self.query(sql + " ORDER BY id", params)

    def refresh_alert(self, alert_id: int, *, score: float, brief: str) -> None:
        """Bring an alert that has not gone out up to its signal's current score and brief."""
        self.execute(
            "UPDATE alerts SET score = ?, brief = ? WHERE id = ? AND status = ?",
            (score, brief, alert_id, ALERT_PENDING),
        )

    def mark_alert_delivered(self, alert_id: int, channel: str) -> None:
        now = _now()
        self.execute(
            "UPDATE alerts SET delivered_at = ?, channel = ?, delivery_error = NULL, attempts = attempts + 1, "
            "last_attempt_at = ?, status = ? WHERE id = ?",
            (now, channel, now, ALERT_DELIVERED, alert_id),
        )

    def mark_alert_failed(self, alert_id: int, error: str) -> None:
        self.execute(
            "UPDATE alerts SET delivery_error = ?, attempts = attempts + 1, last_attempt_at = ? WHERE id = ?",
            (error[:500], _now(), alert_id),
        )

    def withdraw_alert(self, alert_id: int, reason: str, *, cooldown_hours: float | None = None) -> bool:
        """Withdraw an alert that was not sent: it stays on record as ``withdrawn`` with the reason,
        is never sent, and loses its paper position, so the ledger never scores a withdrawn call. The
        duplicates it held back are re-opened in the same transaction (:meth:`_reopen_held_back`).
        Returns False when the alert was sent or is already withdrawn."""
        with self.tx() as conn:
            changed = conn.execute(
                "UPDATE alerts SET status = ?, status_reason = ? WHERE id = ? AND status IN (?, ?)",
                (ALERT_WITHDRAWN, reason[:500], alert_id, ALERT_PENDING, ALERT_GIVEN_UP),
            ).rowcount
            if changed:
                conn.execute("DELETE FROM paper_positions WHERE alert_id = ?", (alert_id,))
                self._reopen_held_back(conn, alert_id, cooldown_hours)
            return bool(changed)

    def give_up_alert(self, alert_id: int, reason: str, *, cooldown_hours: float | None = None) -> bool:
        """Stop delivering an alert: it stays on record as ``given_up`` with the reason. It never went
        out, so it holds nothing back: the duplicates it held back are re-opened in the same
        transaction (:meth:`_reopen_held_back`). Returns False when the alert is not pending."""
        with self.tx() as conn:
            changed = conn.execute(
                "UPDATE alerts SET status = ?, status_reason = ? WHERE id = ? AND status = ?",
                (ALERT_GIVEN_UP, reason[:500], alert_id, ALERT_PENDING),
            ).rowcount
            if changed:
                self._reopen_held_back(conn, alert_id, cooldown_hours)
            return bool(changed)

    def note_alert(self, alert_id: int, note: str | None) -> None:
        """Record what became of a sent alert's signal afterwards (a sent brief cannot be recalled);
        ``None`` clears the note."""
        self.execute(
            "UPDATE alerts SET status_reason = ? WHERE id = ? AND status = ?",
            (note[:500] if note else None, alert_id, ALERT_DELIVERED),
        )

    def alert_counts(self, *, since: str | None = None) -> dict[str, int]:
        """Alerts by status (every status present, zeros included)."""
        sql, params = "SELECT status, COUNT(*) AS n FROM alerts", []
        if since:
            sql += " WHERE created_at >= ?"
            params.append(since)
        counts = {status: 0 for status in ALERT_STATUSES}
        for row in self.conn.execute(sql + " GROUP BY status", params):
            counts[row["status"]] = int(row["n"])
        return counts

    def recent_alerts(self, *, since: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        where, params = ["1=1"], []
        if since:
            where.append("a.created_at >= ?")
            params.append(since)
        params.append(int(limit))
        rows = self.query(
            "SELECT a.*, s.subject_name, s.actor, s.actor_role, s.direction, s.amount_usd, s.amount_min, "
            "s.amount_max, s.quantity, s.entry_price, s.event_time, s.published_at, s.official_url, "
            "s.score_detail, s.details, s.bot "
            f"FROM alerts a JOIN signals s ON s.id = a.signal_id WHERE {' AND '.join(where)} "
            "ORDER BY a.id DESC LIMIT ?",
            params,
        )
        return rows

    def last_alert_for_subject(
        self, kind: str, subject: str, *, since: str | None = None
    ) -> dict[str, Any] | None:
        """The latest alert on a subject that was not withdrawn or given up: neither brief went out,
        so neither may hold back the next one on the subject as its duplicate."""
        sql = "SELECT * FROM alerts WHERE kind = ? AND subject = ? AND status NOT IN (?, ?)"
        params: list[Any] = [kind, subject, ALERT_WITHDRAWN, ALERT_GIVEN_UP]
        if since:
            sql += " AND created_at >= ?"
            params.append(since)
        return self.query_one(sql + " ORDER BY id DESC LIMIT 1", params)

    def live_alerts_for_subject(
        self, kind: str, subject: str, *, since: str | None = None
    ) -> list[dict[str, Any]]:
        """Every alert on a subject that was not withdrawn or given up, written since ``since``,
        latest first: each of them, not only the latest, can hold back a signal on the subject as
        its duplicate."""
        sql = "SELECT * FROM alerts WHERE kind = ? AND subject = ? AND status NOT IN (?, ?)"
        params: list[Any] = [kind, subject, ALERT_WITHDRAWN, ALERT_GIVEN_UP]
        if since:
            sql += " AND created_at >= ?"
            params.append(since)
        return self.query(sql + " ORDER BY id DESC", params)

    # -- bot runs --------------------------------------------------------------------------------
    def start_run(self, bot: str) -> int:
        with self.tx() as conn:
            return int(
                conn.execute("INSERT INTO bot_runs(bot, started_at) VALUES(?, ?)", (bot, _now())).lastrowid
            )

    def finish_run(self, run_id: int, stats: RunStats, *, ok: bool, error: str | None = None) -> None:
        note = stats.note
        if stats.kill_reasons:
            top = sorted(stats.kill_reasons.items(), key=lambda kv: -kv[1])[:4]
            extra = ", ".join(f"{k}={v}" for k, v in top)
            note = f"{note} [{extra}]".strip()
        self.execute(
            "UPDATE bot_runs SET finished_at = ?, ok = ?, scanned = ?, kept = ?, killed = ?, unparsed = ?, "
            "errors = ?, signals = ?, requests = ?, note = ?, error = ? WHERE id = ?",
            (
                _now(),
                int(ok),
                stats.scanned,
                stats.kept,
                stats.killed,
                stats.unparsed,
                stats.errors,
                stats.signals,
                stats.requests,
                note[:500],
                (error or "")[:1000] or None,
                run_id,
            ),
        )

    def bot_status(self, since: str | None = None) -> dict[str, dict[str, Any]]:
        """Per bot: the latest run, the latest successful run, totals since ``since``, and ``history``:
        how much of those totals was history (``is_backfill``), which the funnel leaves out.

        Both are read off the signals, and never exceed the totals they qualify. For a source bot,
        ``history`` is how many of its new signals (``totals["signals"]``) are history: those each
        successful run stored between its start and its end, at most the run's own count (a failed
        run records no counts, so what it stored before failing is left out here too). For
        CONVERGENCE, how many history signals its scorings (``totals["scanned"]``) scored, each
        counted once: those last scored from the start of its first successful run that scored any
        to the end of its last. BRIEF never handles history.

        The bots and their latest runs are index lookups, and a window's totals read only that
        window's runs, so the cost does not grow with the months of runs kept (all-time totals still
        read every run). The signals are read through the indexes on when they were recorded and
        scored, for the runs that stored or scored some."""
        out: dict[str, dict[str, Any]] = {}
        bots = self.query(  # each distinct bot by one index step, not a scan of every run
            "WITH RECURSIVE b(bot) AS (SELECT MIN(bot) FROM bot_runs UNION ALL "
            "SELECT (SELECT MIN(bot) FROM bot_runs WHERE bot > b.bot) FROM b WHERE b.bot IS NOT NULL) "
            "SELECT bot FROM b WHERE bot IS NOT NULL"
        )
        for bot in (r["bot"] for r in bots):
            out[bot] = {
                "last_run": self.query_one(
                    "SELECT * FROM bot_runs WHERE bot = ? ORDER BY id DESC LIMIT 1", (bot,)
                ),
                "last_ok": self.query_one(
                    "SELECT * FROM bot_runs WHERE bot = ? AND ok = 1 ORDER BY id DESC LIMIT 1", (bot,)
                ),
                "totals": {},
                "history": 0,
            }
        where, params = "r.finished_at IS NOT NULL", [BOT_CONVERGENCE, BOT_BRIEF]
        if since:
            where += " AND r.started_at >= ?"
            params.append(since)
        for row in self.query(
            "SELECT r.bot AS bot, COUNT(*) AS runs, SUM(r.ok = 0) AS failed, SUM(r.scanned) AS scanned, "
            "SUM(r.kept) AS kept, SUM(r.killed) AS killed, SUM(r.unparsed) AS unparsed, SUM(r.errors) AS errors, "
            "SUM(r.signals) AS signals, SUM(r.requests) AS requests, "
            # A source bot's history: what each successful run stored of its own (the signals index
            # is read once for each run that stored a signal, never for the others).
            "SUM(CASE WHEN r.signals > 0 AND r.ok = 1 AND r.bot NOT IN (?, ?) THEN MIN(r.signals, "
            "(SELECT COUNT(*) FROM signals s WHERE s.is_backfill = 1 "
            "AND s.created_at BETWEEN r.started_at AND r.finished_at AND s.bot = r.bot)) ELSE 0 END) AS history "
            # "+r.bot": grouping by the bare column would walk bot_runs_bot through every run kept
            # instead of reading the window's runs through bot_runs_started.
            f"FROM bot_runs r WHERE {where} GROUP BY +r.bot",
            params,
        ):
            bot = row.pop("bot")
            history = int(row.pop("history") or 0)
            entry = out.setdefault(bot, {"last_run": None, "last_ok": None, "totals": {}, "history": 0})
            entry["totals"] = row
            if bot == BOT_CONVERGENCE:
                scored = int(row["scanned"] or 0)
                history = min(scored, self._history_scored(since)) if scored else 0
            entry["history"] = history
        return out

    def _history_scored(self, since: str | None) -> int:
        """History signals last scored by CONVERGENCE's successful runs since ``since``: from the start
        of the first run that scored any to the end of the last.

        The two runs are found by walking the runs from each end of the window, which stops at the
        first one that fits. The signals are read through signals_changed: an index on an expression
        is used for bounds given as values (a correlated subquery's bounds leave it walked end to
        end), and the "+" keeps the planner off the index that leads with is_backfill, which would
        read every history signal ever stored."""
        scoring = (
            "SELECT {col} FROM bot_runs WHERE started_at >= ? AND +bot = ? AND ok = 1 AND scanned > 0 "
            "AND finished_at IS NOT NULL ORDER BY started_at {order} LIMIT 1"
        )
        first = self.scalar(scoring.format(col="started_at", order="ASC"), (since or "", BOT_CONVERGENCE))
        last = self.scalar(scoring.format(col="finished_at", order="DESC"), (since or "", BOT_CONVERGENCE))
        if first is None or last is None:
            return 0
        return int(
            self.scalar(
                "SELECT COUNT(*) FROM signals WHERE COALESCE(scored_at, updated_at) BETWEEN ? AND ? "
                "AND scored_at BETWEEN ? AND ? AND +is_backfill = 1",
                (first, last, first, last),
            )
            or 0
        )

    # -- reference data --------------------------------------------------------------------------
    def get_entity(self, ticker: str) -> dict[str, Any] | None:
        return self.query_one("SELECT * FROM entities WHERE ticker = ?", (ticker.upper(),))

    def entity_by_cik(self, cik: str) -> dict[str, Any] | None:
        return self.query_one("SELECT * FROM entities WHERE cik = ? ORDER BY ticker LIMIT 1", (cik,))

    def put_entities(self, entities: Sequence[dict[str, Any]]) -> None:
        """Upsert issuer facts keyed by ticker. Missing keys leave existing values in place."""
        now = _now()
        with self.tx() as conn:
            for e in entities:
                conn.execute(
                    "INSERT INTO entities(ticker, cik, name, sic, sic_description, sector, exchange, updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(ticker) DO UPDATE SET "
                    "cik = COALESCE(excluded.cik, entities.cik), name = COALESCE(excluded.name, entities.name), "
                    "sic = COALESCE(excluded.sic, entities.sic), "
                    "sic_description = COALESCE(excluded.sic_description, entities.sic_description), "
                    "sector = COALESCE(excluded.sector, entities.sector), "
                    "exchange = COALESCE(excluded.exchange, entities.exchange), updated_at = excluded.updated_at",
                    (
                        str(e["ticker"]).upper(),
                        e.get("cik"),
                        e.get("name"),
                        e.get("sic"),
                        e.get("sic_description"),
                        e.get("sector"),
                        e.get("exchange"),
                        now,
                    ),
                )

    def entity_count(self) -> int:
        return int(self.scalar("SELECT COUNT(*) FROM entities") or 0)

    def replace_members(self, members: Sequence[dict[str, Any]]) -> None:
        """Replace the roster (``bioguide``, ``name``, ``chamber``, ``state``, ``district``, ``party``,
        ``committees`` list, ``details`` dict)."""
        now = _now()
        with self.tx() as conn:
            conn.execute("DELETE FROM members")
            conn.executemany(
                "INSERT INTO members(bioguide, name, chamber, state, district, party, committees, details, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                [
                    (
                        m["bioguide"],
                        m["name"],
                        m["chamber"],
                        m.get("state"),
                        None if m.get("district") is None else str(m.get("district")),
                        m.get("party"),
                        _dumps(m.get("committees") or []),
                        _dumps(m.get("details") or {}),
                        now,
                    )
                    for m in members
                ],
            )

    def get_member(self, bioguide: str) -> dict[str, Any] | None:
        return self.query_one("SELECT * FROM members WHERE bioguide = ?", (bioguide,))

    def all_members(self) -> list[dict[str, Any]]:
        return self.query("SELECT * FROM members ORDER BY chamber, state, name")

    # -- paper ledger ----------------------------------------------------------------------------
    def create_paper_position(
        self, alert_id: int, *, venue: str, instrument: str, label: str, stake_usd: float, note: str = ""
    ) -> tuple[int, bool]:
        with self.tx() as conn:
            existing = conn.execute(
                "SELECT id FROM paper_positions WHERE alert_id = ?", (alert_id,)
            ).fetchone()
            if existing is not None:
                return int(existing["id"]), False
            cur = conn.execute(
                "INSERT INTO paper_positions(alert_id, venue, instrument, label, stake_usd, note, created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (alert_id, venue, instrument, label, stake_usd, note, _now()),
            )
            return int(cur.lastrowid), True

    def update_paper_position(self, position_id: int, **fields: Any) -> None:
        allowed = {
            "status", "entry_price", "entry_at", "quantity", "last_price", "last_at", "exit_price", "exit_at",
            "benchmark_entry", "benchmark_last", "note",
        }  # fmt: skip
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unknown paper position fields: {sorted(unknown)}")
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.execute(f"UPDATE paper_positions SET {cols} WHERE id = ?", (*fields.values(), position_id))

    def paper_positions(
        self, status: str | Sequence[str] | None = None, limit: int = 500
    ) -> list[dict[str, Any]]:
        where, params = "1=1", []
        if status:
            statuses = [status] if isinstance(status, str) else list(status)
            where = f"p.status IN ({','.join('?' * len(statuses))})"
            params.extend(statuses)
        params.append(int(limit))
        # A position counts from the brief's delivery (the moment a reader had it), not its writing.
        return self.query(
            "SELECT p.*, a.kind, a.subject, a.score, COALESCE(a.delivered_at, a.created_at) AS alerted_at "
            f"FROM paper_positions p JOIN alerts a ON a.id = p.alert_id WHERE {where} "
            "ORDER BY p.id DESC LIMIT ?",
            params,
        )

    # -- the funnel ------------------------------------------------------------------------------
    def funnel(self, since: str | None = None, *, include_backfill: bool = False) -> dict[str, Any]:
        """The terminal's headline numbers, computed from stored records (never estimated).

        ``scanned`` counts official records examined: filings for SEC/House/Senate, fills for the
        whale feed, and the feed rows that could not be read at all (``unreadable_rows``, counted as
        unparsed). ``noise_killed_pct`` is killed / scanned. ``since`` filters on when the record
        was first observed by this installation.
        """
        f_where, w_where, s_where = ["1=1"], ["1=1"], ["1=1"]
        f_params: list[Any] = []
        w_params: list[Any] = []
        s_params: list[Any] = []
        if since:
            f_where.append("observed_at >= ?")
            f_params.append(since)
            w_where.append("observed_at >= ?")
            w_params.append(since)
            s_where.append("created_at >= ?")
            s_params.append(since)
        if not include_backfill:
            f_where.append("is_backfill = 0")
            w_where.append("is_backfill = 0")
            s_where.append("is_backfill = 0")

        by_source: dict[str, dict[str, Any]] = {
            s: {"scanned": 0, KEPT: 0, KILLED: 0, UNPARSED: 0, ERROR: 0, "reasons": {}} for s in SOURCES
        }
        for row in self.conn.execute(
            f"SELECT source, disposition, kill_reason, COUNT(*) AS n FROM filings WHERE {' AND '.join(f_where)} "
            "GROUP BY source, disposition, kill_reason",
            f_params,
        ):
            bucket = by_source.setdefault(
                row["source"], {"scanned": 0, KEPT: 0, KILLED: 0, UNPARSED: 0, ERROR: 0, "reasons": {}}
            )
            bucket["scanned"] += row["n"]
            bucket[row["disposition"]] = bucket.get(row["disposition"], 0) + row["n"]
            if row["disposition"] in (KILLED, UNPARSED) and row["kill_reason"]:
                bucket["reasons"][row["kill_reason"]] = (
                    bucket["reasons"].get(row["kill_reason"], 0) + row["n"]
                )
        pm = by_source[SRC_POLYMARKET]
        for row in self.conn.execute(
            f"SELECT disposition, kill_reason, COUNT(*) AS n FROM whale_trades WHERE {' AND '.join(w_where)} "
            "GROUP BY disposition, kill_reason",
            w_params,
        ):
            pm["scanned"] += row["n"]
            pm[row["disposition"]] = pm.get(row["disposition"], 0) + row["n"]
            if row["disposition"] == KILLED and row["kill_reason"]:
                pm["reasons"][row["kill_reason"]] = pm["reasons"].get(row["kill_reason"], 0) + row["n"]
        for row in self.conn.execute(
            f"SELECT source, kill_reason, COUNT(*) AS n FROM unreadable_rows WHERE {' AND '.join(w_where)} "
            "GROUP BY source, kill_reason",
            w_params,
        ):
            bucket = by_source.setdefault(
                row["source"], {"scanned": 0, KEPT: 0, KILLED: 0, UNPARSED: 0, ERROR: 0, "reasons": {}}
            )
            bucket["scanned"] += row["n"]
            bucket[UNPARSED] += row["n"]
            bucket["reasons"][row["kill_reason"]] = bucket["reasons"].get(row["kill_reason"], 0) + row["n"]

        signals = {status: 0 for status in SIGNAL_STATUSES}
        signal_kinds: dict[str, dict[str, int]] = {}
        for row in self.conn.execute(
            f"SELECT kind, status, COUNT(*) AS n FROM signals WHERE {' AND '.join(s_where)} GROUP BY kind, status",
            s_params,
        ):
            signals[row["status"]] = signals.get(row["status"], 0) + row["n"]
            signal_kinds.setdefault(row["kind"], {})[row["status"]] = row["n"]
        alerts = self.alert_counts(since=since)

        scanned = sum(b["scanned"] for b in by_source.values())
        killed = sum(b[KILLED] for b in by_source.values())
        kept = sum(b[KEPT] for b in by_source.values())
        reasons: dict[str, int] = {}
        for b in by_source.values():
            for code, n in b["reasons"].items():
                reasons[code] = reasons.get(code, 0) + n
        return {
            "since": since,
            "scanned": scanned,
            "killed": killed,
            "kept": kept,
            "unparsed": sum(b[UNPARSED] for b in by_source.values()),
            "errors": sum(b[ERROR] for b in by_source.values()),
            "noise_killed_pct": round(100.0 * killed / scanned, 1) if scanned else None,
            "by_source": by_source,
            "kill_reasons": dict(sorted(reasons.items(), key=lambda kv: -kv[1])),
            "signals": {"total": sum(signals.values()), **signals},
            "signals_by_kind": signal_kinds,
            "alerts": {"total": sum(alerts.values()), **alerts},
        }

    def history_counts(self, since: str | None = None) -> dict[str, Any]:
        """Older records loaded as context (``is_backfill``): stored and shown, but never counted
        in the funnel and never alerted. CONVERGENCE scores their signals only for the record: a
        scored one is killed as stale at first sight.

        ``since`` counts only what was stored since then, by the clocks :meth:`funnel` uses for
        the records and signals it counts: a record from when this installation first observed it,
        a signal from when it was first recorded. ``signals_by_status`` splits ``signals`` by
        status, every status present."""
        observed, created, params = ["is_backfill = 1"], ["is_backfill = 1"], []
        if since:
            observed.append("observed_at >= ?")
            created.append("created_at >= ?")
            params.append(since)
        records, signals = " AND ".join(observed), " AND ".join(created)
        by_source = {s: 0 for s in SOURCES}
        for row in self.conn.execute(
            f"SELECT source, COUNT(*) AS n FROM filings WHERE {records} GROUP BY source", params
        ):
            by_source[row["source"]] = by_source.get(row["source"], 0) + row["n"]
        by_source[SRC_POLYMARKET] += int(
            self.scalar(f"SELECT COUNT(*) FROM whale_trades WHERE {records}", params) or 0
        )
        for row in self.conn.execute(
            f"SELECT source, COUNT(*) AS n FROM unreadable_rows WHERE {records} GROUP BY source", params
        ):
            by_source[row["source"]] = by_source.get(row["source"], 0) + row["n"]
        statuses = {status: 0 for status in SIGNAL_STATUSES}
        for row in self.conn.execute(
            f"SELECT status, COUNT(*) AS n FROM signals WHERE {signals} GROUP BY status", params
        ):
            statuses[row["status"]] = statuses.get(row["status"], 0) + row["n"]
        return {
            "records": sum(by_source.values()),
            "by_source": by_source,
            "signals": sum(statuses.values()),
            "signals_by_status": statuses,
        }

    def lag_stats(
        self, source: str, since: str | None = None, *, limit_days: int | None = None
    ) -> dict[str, Any] | None:
        """Disclosure lag for a source: calendar days from the trade to its official filing.

        The filing day is the source's own filing date when the filing recorded one
        (``payload["filing_date"]``), otherwise the US Eastern calendar day of ``published_at``.
        A row dated after its own report is an error in the source document: it is counted in
        ``negative`` and left out of the distribution. With ``limit_days`` (45 for Congress) the
        number and share of rows disclosed later than the limit are reported too.

        An amendment restates trades that were disclosed before, so its rows count from the date
        of the report it amends when the source gives it (a Senate amendment does), and a trade
        dated after that report from the amendment's own date. A row from an amendment whose
        original date is not on file (a House row marked "Amended", a Form 4/A) is left out and
        counted in ``amended_left_out``. So is a row killed as the repeat of a trade stored from the
        other report of an amendment pair, as that trade counts from the other row; but a row of
        the original report, read after its amendment, counts from its own filing day when the
        amendment's row is left out, so that the trade is counted once, not never.

        ``None`` when the source has no dated row; ``n`` is 0 when it has some but none counts.
        """
        # Only rows whose JSON can hold what is read here have it decoded: not the bulk of Form 4.
        sql = (
            "SELECT t.tx_date, t.kill_reason, f.published_at, f.form_type, f.id, "
            "CASE WHEN instr(f.payload, '\"filing_date\"') OR instr(f.payload, '\"amendment\"') "
            "OR instr(f.payload, '\"source_extra\"') THEN f.payload END, "
            "CASE WHEN instr(t.details, '\"filing_status\"') OR instr(t.details, '\"duplicate_of\"') "
            "THEN t.details END "
            "FROM transactions t JOIN filings f ON f.id = t.filing_id "
            "WHERE t.source = ? AND t.tx_date IS NOT NULL AND f.published_at IS NOT NULL"
        )
        params: list[Any] = [source]
        if since:
            sql += " AND f.published_at >= ?"
            params.append(since)
        dates: dict[str, date | None] = {}
        filing_days: dict[str, date | None] = {}
        payloads: dict[int, dict[str, Any]] = {}

        def day(value: Any) -> date | None:  # parse_date, once per distinct string
            if not isinstance(value, str):  # also a list or object a payload could carry
                return None
            if value not in dates:
                dates[value] = parse_date(value)
            return dates[value]

        def filed_on(payload: dict[str, Any], stamp: str) -> date | None:
            filed = day(payload.get("filing_date"))
            if filed is None:
                key = stamp[:13] if _HOURLY_STAMP.fullmatch(stamp) else stamp
                if key not in filing_days:
                    filing_days[key] = _filing_day(stamp)
                filed = filing_days[key]
            return filed

        lags: list[int] = []
        negative = left_out = 0
        waiting: list[tuple[str, int]] = []  # (the other report, own lag) of repeats read before
        cursor = self.conn.cursor()
        cursor.row_factory = None
        for tx_date, kill_reason, stamp, form_type, filing_id, payload_text, details_text in cursor.execute(
            sql, params
        ):
            if payload_text is None:
                payload = {}
            elif filing_id in payloads:
                payload = payloads[filing_id]
            else:
                payload = payloads[filing_id] = _json_object(payload_text)
            traded = day(tx_date)
            filed = filed_on(payload, stamp)
            if traded is None or filed is None:
                continue
            details = _json_object(details_text)
            amended = _from_amendment(form_type, payload, details)
            if kill_reason in AMENDMENT_REPEATS:
                if amended:
                    left_out += 1
                    continue
                other = details.get("duplicate_of")
                if isinstance(other, str):  # decided below, once that report is looked up
                    waiting.append((other, (filed - traded).days))
                    continue
                # A Form 4 original read after its 4/A, which names no report: the 4/A's row is left
                # out, so this one counts.
            elif amended:
                original = _amended_report_day(payload, filed)
                if original is None:
                    left_out += 1
                    continue
                if traded <= original:
                    filed = original
            lag = (filed - traded).days
            if lag < 0:
                negative += 1
            else:
                lags.append(lag)

        def counted_there(where: str) -> bool:
            """Whether the report ``source:ext_id`` is an amendment whose rows count from the date of
            the report it amends (a repeat of one of its rows is then left out)."""
            other_source, _, ext_id = where.partition(":")
            found = self.conn.execute(
                "SELECT published_at, payload FROM filings WHERE source = ? AND ext_id = ?",
                (other_source, ext_id),
            ).fetchone()
            if found is None or not isinstance(found[0], str):
                return False
            payload = _json_object(found[1])
            filed = filed_on(payload, found[0])
            return filed is not None and _amended_report_day(payload, filed) is not None

        decided: dict[str, bool] = {}
        for other, lag in waiting:
            if other not in decided:
                decided[other] = counted_there(other)
            if decided[other]:
                left_out += 1
            elif lag < 0:
                negative += 1
            else:
                lags.append(lag)
        if not lags:
            if not (negative or left_out):
                return None
            empty: dict[str, Any] = {"n": 0, "negative": negative, "amended_left_out": left_out}
            if limit_days is not None:
                empty["limit_days"] = limit_days
            return empty
        lags.sort()
        n = len(lags)
        out: dict[str, Any] = {
            "n": n,
            "min": lags[0],
            "median": _median(lags),
            "mean": round(sum(lags) / n, 1),
            "p90": _nearest_rank(lags, 0.9),
            "max": lags[-1],
            "negative": negative,
            "amended_left_out": left_out,
        }
        if limit_days is not None:
            over = sum(1 for lag in lags if lag > limit_days)
            out.update(limit_days=limit_days, over_limit=over, over_limit_pct=round(100.0 * over / n, 1))
        return out

    def visibility_stats(self, source: str) -> dict[str, Any] | None:
        """How long after its filing stamp a report became visible to this desk.

        Only a report that was seen to appear between two consecutive polls is measured: its
        ``payload["visible_at"]``, unless ``visible_earliest`` marks it as only the earliest moment
        the report can have appeared during a longer gap. The delay runs from the filing
        stamp (``published_at``) to that first sighting, and is therefore long by up to the gap
        between those polls (at most an hour, or two poll intervals if longer). Reports whose
        stamp is a calendar date rather than a time (``payload["published_precision"] == "date"``)
        are measured in whole days, from the filing day to the US Eastern day of the sighting.
        ``None`` when nothing was measured yet.
        """
        hours: list[float] = []
        days: list[int] = []
        rows = self.query(
            "SELECT published_at, payload FROM filings WHERE source = ? AND published_at IS NOT NULL "
            "AND payload LIKE '%visible_at%'",
            (source,),
        )
        for r in rows:
            payload = r["payload"] if isinstance(r["payload"], dict) else {}
            seen = parse_iso(payload.get("visible_at"))
            stamp = parse_iso(r["published_at"])
            if seen is None or stamp is None or payload.get("visible_earliest"):
                continue
            if payload.get("published_precision") == "date":
                filed = parse_date(payload.get("filing_date")) or _filing_day(r["published_at"])
                if filed is not None:
                    days.append(max(0, (to_eastern(seen).date() - filed).days))
            else:
                hours.append(max(0.0, (seen - stamp).total_seconds() / 3600.0))
        if not hours and not days:
            return None
        hours.sort()
        days.sort()
        out: dict[str, Any] = {"n": len(hours) + len(days)}
        if hours:
            out["timed"] = {
                "n": len(hours),
                "median_hours": round(float(_median(hours)), 1),
                "p90_hours": round(_nearest_rank(hours, 0.9), 1),
                "max_hours": round(hours[-1], 1),
            }
        if days:
            out["dated"] = {
                "n": len(days),
                "median_days": _median(days),
                "p90_days": _nearest_rank(days, 0.9),
                "max_days": days[-1],
            }
        return out

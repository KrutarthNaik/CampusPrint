"""Dual-backend database compatibility layer for CampusPrint (SQLite + PostgreSQL)."""

import os
import re
import sqlite3
import threading
from pathlib import Path

try:
    import psycopg
    from psycopg.pq import TransactionStatus
    from psycopg_pool import ConnectionPool
except ImportError:  # pragma: no cover - optional when postgres driver is not installed
    psycopg = None
    TransactionStatus = None
    ConnectionPool = None


TABLES_WITH_SERIAL_ID = frozenset({
    'users',
    'orders',
    'order_documents',
    'print_queue',
    'queue_priority_audit',
    'notifications',
    'order_audit_logs',
    'account_audit_logs',
    'complaints',
    'shops',
    'printers',
    'announcements',
    'shop_audit_logs',
    'rate_limits',
    'gateway_payments',
    'push_subscriptions',
})

DB_INTEGRITY_ERRORS = (sqlite3.IntegrityError, psycopg.IntegrityError) if psycopg else (sqlite3.IntegrityError,)

_POOL_LOCK = threading.Lock()
_PG_POOLS = {}


def is_production_env():
    """Return True when running in production mode."""
    return (
        os.getenv('CAMPUSPRINT_ENV', '').strip().lower() == 'production'
        or os.getenv('FLASK_ENV', '').strip().lower() == 'production'
        or os.getenv('VERCEL_ENV', '').strip().lower() == 'production'
    )


def resolve_database_url():
    """Return the configured PostgreSQL connection URL, or empty string for local SQLite."""
    for var_name in ('DATABASE_URL', 'POSTGRES_URL', 'NEON_DATABASE_URL'):
        value = (os.getenv(var_name) or '').strip()
        if value:
            return value
    return ''


def is_postgres_url(url):
    """Return True when the connection string targets PostgreSQL."""
    lower = (url or '').strip().lower()
    return lower.startswith('postgres://') or lower.startswith('postgresql://')


def normalize_postgres_url(url):
    """Normalize Heroku/Neon URLs and enforce SSL for non-local PostgreSQL hosts."""
    dsn = (url or '').strip()
    if dsn.startswith('postgres://'):
        dsn = 'postgresql://' + dsn[len('postgres://'):]
    lower = dsn.lower()
    is_local = 'localhost' in lower or '127.0.0.1' in lower
    if not is_local and 'sslmode=' not in lower:
        sep = '&' if '?' in dsn else '?'
        dsn = f'{dsn}{sep}sslmode=require'
    return dsn


def active_database_backend():
    """Return 'postgres' or 'sqlite' and fail closed in production without PostgreSQL."""
    db_url = resolve_database_url()
    if db_url:
        if is_postgres_url(db_url):
            return 'postgres'
        if is_production_env():
            raise RuntimeError('DATABASE_URL must be a PostgreSQL connection URL in production.')
        return 'sqlite'
    if is_production_env():
        raise RuntimeError(
            'Production requires DATABASE_URL pointing to managed PostgreSQL (e.g., Neon). '
            'Silent fallback to local SQLite is disabled in production.'
        )
    return 'sqlite'


def _replace_qmarks_outside_quotes(sql):
    """Replace SQLite `?` bind placeholders with PostgreSQL `%s` outside string literals."""
    out = []
    in_single = False
    i = 0
    length = len(sql)
    while i < length:
        ch = sql[i]
        if ch == "'":
            out.append(ch)
            if in_single and i + 1 < length and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_single = not in_single
        elif ch == '?' and not in_single:
            out.append('%s')
        else:
            out.append(ch)
        i += 1
    return ''.join(out)


def _replace_keyword_outside_quotes(sql, pattern, replacement):
    """Replace a SQL keyword outside single-quoted string literals."""
    parts = re.split(r"('(?:''|[^'])*')", sql)
    for idx in range(0, len(parts), 2):
        parts[idx] = re.sub(pattern, replacement, parts[idx], flags=re.IGNORECASE)
    return ''.join(parts)


def _extract_insert_target(sql):
    """Return inserted table name or None."""
    match = re.match(r'^\s*INSERT\s+INTO\s+([a-zA-Z_][a-zA-Z0-9_]*)', sql, flags=re.IGNORECASE)
    return match.group(1).lower() if match else None


def translate_sql_for_postgres(sql):
    """Translate CampusPrint SQLite-compatible SQL queries into PostgreSQL SQL."""
    raw = (sql or '').strip()
    upper = raw.upper()
    if upper in ('BEGIN IMMEDIATE', 'BEGIN EXCLUSIVE', 'BEGIN DEFERRED'):
        return 'BEGIN', False

    translated = _replace_qmarks_outside_quotes(raw)
    translated = re.sub(r'\bINSERT\s+OR\s+IGNORE\s+INTO\b', 'INSERT INTO', translated, flags=re.IGNORECASE)
    has_insert_or_ignore = bool(re.search(r'\bINSERT\s+OR\s+IGNORE\b', raw, flags=re.IGNORECASE))
    if has_insert_or_ignore and not re.search(r'\bON\s+CONFLICT\b', translated, flags=re.IGNORECASE):
        translated = translated.rstrip(';') + ' ON CONFLICT DO NOTHING'

    translated = _replace_keyword_outside_quotes(
        translated,
        r'\bCURRENT_TIMESTAMP\b',
        "TO_CHAR(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')",
    )

    expects_returning_id = False
    target_table = _extract_insert_target(translated)
    if (
        target_table in TABLES_WITH_SERIAL_ID
        and not has_insert_or_ignore
        and not re.search(r'\bON\s+CONFLICT\b', translated, flags=re.IGNORECASE)
        and not re.search(r'\bRETURNING\b', translated, flags=re.IGNORECASE)
    ):
        translated = translated.rstrip(';') + ' RETURNING id'
        expects_returning_id = True

    return translated, expects_returning_id


class DictRow:
    """sqlite3.Row-compatible mapping and sequence row wrapper."""

    __slots__ = ('_keys', '_values', '_index')

    def __init__(self, keys, values):
        self._keys = tuple(keys)
        self._values = tuple(values)
        self._index = {k: i for i, k in enumerate(self._keys)}

    def keys(self):
        return self._keys

    def __getitem__(self, item):
        if isinstance(item, int):
            return self._values[item]
        if isinstance(item, slice):
            return self._values[item]
        return self._values[self._index[item]]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def __contains__(self, key):
        return key in self._values

    def get(self, key, default=None):
        idx = self._index.get(key)
        return self._values[idx] if idx is not None else default

    def __repr__(self):
        return f'DictRow({dict(zip(self._keys, self._values))!r})'


class PostgresCursorWrapper:
    """Adapter exposing sqlite3.Cursor attributes (`lastrowid`, `rowcount`, `fetchone`, `fetchall`)."""

    def __init__(self, raw_cursor, lastrowid=None):
        self._cur = raw_cursor
        self.lastrowid = lastrowid
        self.rowcount = raw_cursor.rowcount

    def _wrap(self, row):
        if row is None:
            return None
        if isinstance(row, DictRow):
            return row
        cols = [d.name if hasattr(d, 'name') else d[0] for d in (self._cur.description or ())]
        return DictRow(cols, row)

    def fetchone(self):
        return self._wrap(self._cur.fetchone())

    def fetchall(self):
        rows = self._cur.fetchall()
        if not rows:
            return []
        cols = [d.name if hasattr(d, 'name') else d[0] for d in (self._cur.description or ())]
        return [DictRow(cols, r) for r in rows]

    def close(self):
        self._cur.close()


class PostgresConnectionWrapper:
    """Drop-in sqlite3.Connection wrapper backed by psycopg + psycopg_pool."""

    backend = 'postgres'

    def __init__(self, pool, raw_conn):
        self._pool = pool
        self._conn = raw_conn
        self._closed = False

    def execute(self, sql, params=()):
        translated, expects_id = translate_sql_for_postgres(sql)
        if translated == 'BEGIN':
            if TransactionStatus is not None and self._conn.info.transaction_status == TransactionStatus.INTRANS:
                return PostgresCursorWrapper(self._conn.cursor())
            cur = self._conn.execute('BEGIN')
            return PostgresCursorWrapper(cur)
        bound = tuple(params) if params is not None else ()
        cur = self._conn.execute(translated, bound)
        last_id = None
        if expects_id:
            row = cur.fetchone()
            if row:
                last_id = row[0]
        return PostgresCursorWrapper(cur, lastrowid=last_id)

    def executemany(self, sql, seq_of_params):
        translated, _ = translate_sql_for_postgres(sql)
        if translated.endswith(' RETURNING id'):
            translated = translated[:-len(' RETURNING id')]
        with self._conn.cursor() as cur:
            cur.executemany(translated, list(seq_of_params))
            return cur.rowcount

    def executescript(self, script):
        for stmt in script.split(';'):
            clean = stmt.strip()
            if clean:
                self.execute(clean)

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self._conn.rollback()
        except Exception:
            pass
        self._pool.putconn(self._conn)


def _get_pg_pool(dsn):
    if psycopg is None or ConnectionPool is None:
        raise RuntimeError('PostgreSQL driver packages (psycopg, psycopg-pool) are required when DATABASE_URL is set.')
    with _POOL_LOCK:
        pool = _PG_POOLS.get(dsn)
        if pool is None:
            pool = ConnectionPool(
                conninfo=dsn,
                min_size=0,
                max_size=max(1, int(os.getenv('DB_POOL_MAX', '5'))),
                timeout=10,
                max_idle=60,
                kwargs={'connect_timeout': 10, 'options': '-c timezone=UTC'},
            )
            _PG_POOLS[dsn] = pool
        return pool


def open_db_connection(sqlite_root):
    """Open a database connection using PostgreSQL when configured, else local SQLite."""
    backend = active_database_backend()
    if backend == 'postgres':
        dsn = normalize_postgres_url(resolve_database_url())
        pool = _get_pg_pool(dsn)
        return PostgresConnectionWrapper(pool, pool.getconn())

    db_path = Path(sqlite_root) / 'campus.db'
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    conn.execute('PRAGMA busy_timeout=5000')
    if os.getenv('SQLITE_WAL') == '1':
        conn.execute('PRAGMA journal_mode=WAL')
    return conn


def connection_backend(conn):
    """Return 'postgres' or 'sqlite' for an active connection."""
    return getattr(conn, 'backend', 'sqlite')


def table_columns(conn, table_name):
    """Return set of column names for a table across SQLite and PostgreSQL."""
    if connection_backend(conn) == 'postgres':
        rows = conn.execute(
            'SELECT column_name FROM information_schema.columns '
            'WHERE table_schema = current_schema() AND table_name = ?',
            (table_name,),
        ).fetchall()
        return {row['column_name'] for row in rows}
    rows = conn.execute(f'PRAGMA table_info({table_name})').fetchall()
    return {row['name'] for row in rows}


def acquire_tx_lock(conn, namespace_key, entity_id=0):
    """Acquire an advisory transaction lock on PostgreSQL (SQLite uses BEGIN IMMEDIATE)."""
    if connection_backend(conn) != 'postgres':
        return
    ns_int = int(abs(hash(str(namespace_key))) % 2147483647)
    ent_int = int(entity_id or 0) % 2147483647
    conn.execute('SELECT pg_advisory_xact_lock(?, ?)', (ns_int, ent_int))


def close_all_pools():
    """Close cached connection pools cleanly (for tests and graceful shutdown)."""
    with _POOL_LOCK:
        for pool in list(_PG_POOLS.values()):
            try:
                pool.close()
            except Exception:
                pass
        _PG_POOLS.clear()

"""Idempotent, non-destructive SQLite -> PostgreSQL data migration script for CampusPrint."""

import argparse
import os
import sqlite3
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from db_backend import (  # noqa: E402
    TABLES_WITH_SERIAL_ID,
    normalize_postgres_url,
    open_db_connection,
    resolve_database_url,
    table_columns,
)
from migrations import run_migrations  # noqa: E402

TABLE_COPY_ORDER = [
    'users',
    'shops',
    'printers',
    'orders',
    'order_documents',
    'app_settings',
    'shop_settings',
    'print_queue',
    'queue_priority_audit',
    'notifications',
    'order_audit_logs',
    'account_audit_logs',
    'complaints',
    'announcements',
    'shop_audit_logs',
    'gateway_payments',
    'gateway_webhook_events',
    'push_subscriptions',
]


def migrate_sqlite_to_postgres(sqlite_path, postgres_url=None):
    src_path = Path(sqlite_path).expanduser().resolve()
    if not src_path.is_file():
        raise FileNotFoundError(f'SQLite database not found: {src_path}')

    target_url = (postgres_url or resolve_database_url()).strip()
    if not target_url:
        raise RuntimeError('DATABASE_URL environment variable or --target-url is required.')

    os.environ['DATABASE_URL'] = normalize_postgres_url(target_url)

    src = sqlite3.connect(src_path)
    src.row_factory = sqlite3.Row
    dst = open_db_connection(src_path.parent)
    summary = {}
    try:
        run_migrations(dst)
        src_tables = {
            r['name']
            for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        for table in TABLE_COPY_ORDER:
            if table not in src_tables:
                summary[table] = 0
                continue
            dst_cols = table_columns(dst, table)
            src_cols = [r['name'] for r in src.execute(f'PRAGMA table_info({table})').fetchall()]
            shared_cols = [c for c in src_cols if c in dst_cols]
            if not shared_cols:
                summary[table] = 0
                continue
            rows = src.execute(f"SELECT {', '.join(shared_cols)} FROM {table}").fetchall()
            if not rows:
                summary[table] = 0
                continue
            placeholders = ', '.join('?' for _ in shared_cols)
            sql = f"INSERT OR IGNORE INTO {table}({', '.join(shared_cols)}) VALUES({placeholders})"
            inserted = 0
            for row in rows:
                cur = dst.execute(sql, tuple(row[c] for c in shared_cols))
                if cur.rowcount == 1:
                    inserted += 1
            if table in TABLES_WITH_SERIAL_ID:
                dst.execute(
                    f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), COALESCE((SELECT MAX(id) FROM {table}), 1), true)"
                )
            dst.commit()
            summary[table] = inserted
    finally:
        src.close()
        dst.close()
    return {'status': 'ok', 'source': str(src_path), 'copied_rows': summary}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Copy CampusPrint SQLite records into PostgreSQL safely.')
    parser.add_argument('--sqlite-path', default=str(ROOT_DIR / 'instance' / 'campus.db'))
    parser.add_argument('--target-url', default='')
    args = parser.parse_args()
    import json

    print(json.dumps(migrate_sqlite_to_postgres(args.sqlite_path, args.target_url)))

"""
SocialPulse: Automated Supabase-to-Supabase Migration Script
==========================================================
Copies the entire schema and live production data (users, child panels,
providers, services, orders, transactions, tickets, and sequences) from
an old Supabase PostgreSQL database to a new Supabase PostgreSQL database.

Usage:
    .\venv\Scripts\python.exe migrate_to_new_supabase.py

You will be prompted for:
  1. OLD Supabase Connection String (from Render or old Supabase Dashboard -> Connect)
  2. NEW Supabase Connection String (from new Supabase Dashboard -> Connect -> Direct or Session Pooler)
"""

import asyncio
import sys
import asyncpg
from urllib.parse import urlparse

from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy import text

# Ensure all models are registered on Base.metadata
from app.models.base import Base
import app.models.user  # noqa: F401
import app.models.provider  # noqa: F401
import app.models.service  # noqa: F401
import app.models.order  # noqa: F401
import app.models.transaction  # noqa: F401
import app.models.ticket  # noqa: F401
import app.models.child_panel  # noqa: F401
import app.models.child_panel_service  # noqa: F401


def normalize_pg_url(url: str, for_sqlalchemy: bool = False) -> str:
    url = url.strip()
    if for_sqlalchemy:
        if url.startswith("postgres://"):
            return url.replace("postgres://", "postgresql+asyncpg://", 1)
        if url.startswith("postgresql://") and not url.startswith("postgresql+asyncpg://"):
            return url.replace("postgresql://", "postgresql+asyncpg://", 1)
        return url
    else:
        if url.startswith("postgresql+asyncpg://"):
            return url.replace("postgresql+asyncpg://", "postgresql://", 1)
        if url.startswith("postgres://"):
            return url.replace("postgres://", "postgresql://", 1)
        return url


async def init_target_schema(new_url: str) -> None:
    """Create all tables, sequences, and extra columns on the target Supabase DB."""
    print("[1/4] Initializing schema on NEW Supabase database...")
    sa_url = normalize_pg_url(new_url, for_sqlalchemy=True)
    connect_args = {"statement_cache_size": 0} if ":6543" in sa_url or "pooler.supabase.com" in sa_url else {}

    engine = create_async_engine(sa_url, connect_args=connect_args)
    async with engine.begin() as conn:
        await conn.execute(text('CREATE EXTENSION IF NOT EXISTS "uuid-ossp";'))
        await conn.execute(text('CREATE EXTENSION IF NOT EXISTS "pgcrypto";'))
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text("CREATE SEQUENCE IF NOT EXISTS order_number_seq START WITH 29100001;"))
        await conn.execute(text("""
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name='orders' AND column_name='order_number'
                ) THEN
                    ALTER TABLE orders ADD COLUMN order_number INTEGER DEFAULT nextval('order_number_seq');
                END IF;
            END $$;
        """))
        await conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_orders_order_number ON orders (order_number);"))
        await conn.execute(text("ALTER TABLE tickets ADD COLUMN IF NOT EXISTS user_unread BOOLEAN DEFAULT FALSE;"))
        await conn.execute(text("ALTER TABLE tickets ADD COLUMN IF NOT EXISTS admin_unread BOOLEAN DEFAULT FALSE;"))
        await conn.execute(text("ALTER TABLE tickets ADD COLUMN IF NOT EXISTS tenant_id UUID;"))
        await conn.execute(text("ALTER TABLE ticket_messages ADD COLUMN IF NOT EXISTS is_read BOOLEAN DEFAULT FALSE;"))
        await conn.execute(text("ALTER TABLE services ALTER COLUMN platform TYPE VARCHAR(50) USING platform::text;"))
        await conn.execute(text("ALTER TABLE orders ALTER COLUMN service_id DROP NOT NULL;"))
        await conn.execute(text("ALTER TABLE orders ALTER COLUMN provider_id DROP NOT NULL;"))
    await engine.dispose()
    print("      Schema initialized successfully.")


async def copy_table(
    old_conn: asyncpg.Connection,
    new_conn: asyncpg.Connection,
    table: str,
    nullify_cols: list[str] | None = None,
    batch_size: int = 500,
) -> int:
    """Copy all rows from old_conn.table to new_conn.table."""
    nullify_cols = nullify_cols or []

    # Check if table exists in source
    exists = await old_conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name=$1)",
        table,
    )
    if not exists:
        print(f"      Skipping {table} (not found in source DB)")
        return 0

    rows = await old_conn.fetch(f'SELECT * FROM "{table}"')
    if not rows:
        print(f"      {table}: 0 rows")
        return 0

    # Match columns that exist in target table
    target_cols_rows = await new_conn.fetch(
        "SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=$1",
        table,
    )
    target_cols = {r["column_name"] for r in target_cols_rows}

    source_cols = [c for c in rows[0].keys() if c in target_cols]
    col_list = ", ".join(f'"{c}"' for c in source_cols)
    placeholders = ", ".join(f"${i+1}" for i in range(len(source_cols)))
    insert_sql = f'INSERT INTO "{table}" ({col_list}) VALUES ({placeholders}) ON CONFLICT DO NOTHING'

    records = []
    for r in rows:
        vals = []
        for c in source_cols:
            vals.append(None if c in nullify_cols else r[c])
        records.append(tuple(vals))

    for i in range(0, len(records), batch_size):
        await new_conn.executemany(insert_sql, records[i : i + batch_size])

    print(f"      {table}: {len(records)} rows copied")
    return len(records)


async def migrate(old_url: str, new_url: str) -> None:
    await init_target_schema(new_url)

    old_pg = normalize_pg_url(old_url, for_sqlalchemy=False)
    new_pg = normalize_pg_url(new_url, for_sqlalchemy=False)

    print("[2/4] Connecting to OLD and NEW databases...")
    old_conn = await asyncpg.connect(old_pg, statement_cache_size=0, timeout=30)
    new_conn = await asyncpg.connect(new_pg, statement_cache_size=0, timeout=30)

    try:
        print("[3/4] Copying data in dependency order...")
        # Clean target tables in case of a retry
        await new_conn.execute(
            "TRUNCATE TABLE ticket_messages, tickets, transactions, orders, child_panel_service_configs, services, child_panels, users, providers CASCADE;"
        )

        # 1. Providers
        await copy_table(old_conn, new_conn, "providers")

        # 2. Temporarily drop users -> child_panels FK so users can be inserted with their real tenant_id
        await new_conn.execute("ALTER TABLE users DROP CONSTRAINT IF EXISTS users_tenant_id_fkey;")
        await copy_table(old_conn, new_conn, "users")

        # 3. Child Panels
        await copy_table(old_conn, new_conn, "child_panels")

        # 4. Restore users -> child_panels FK
        await new_conn.execute(
            "ALTER TABLE users ADD CONSTRAINT users_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES child_panels(id) ON DELETE SET NULL;"
        )

        # 5. Services (clear fallback_service_id/provider_id if needed, or copy directly)
        await copy_table(old_conn, new_conn, "services")

        # 6. Child Panel Service Configs
        await copy_table(old_conn, new_conn, "child_panel_service_configs")

        # 7. Orders
        await copy_table(old_conn, new_conn, "orders")

        # 8. Transactions
        await copy_table(old_conn, new_conn, "transactions")

        # 9. Tickets & Messages
        await copy_table(old_conn, new_conn, "tickets")
        await copy_table(old_conn, new_conn, "ticket_messages")

        print("[4/4] Syncing sequences and migration locks...")
        max_ord = await new_conn.fetchval("SELECT COALESCE(MAX(order_number), 29100000) FROM orders")
        await new_conn.execute(f"SELECT setval('order_number_seq', {int(max_ord) + 1}, false)")
        await new_conn.execute(
            "CREATE TABLE IF NOT EXISTS _system_migration_lock (id SERIAL PRIMARY KEY, applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);"
        )
        await new_conn.execute(
            "CREATE TABLE IF NOT EXISTS _pricing_calibration_v3_lock (id SERIAL PRIMARY KEY, applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);"
        )
        print(f"      order_number_seq set to {int(max_ord) + 1}")
        print("\n[+] MIGRATION COMPLETE! All data has been safely copied to the new Supabase database.")
    finally:
        await old_conn.close()
        await new_conn.close()


if __name__ == "__main__":
    print("=== SocialPulse Supabase Database Migration ===")
    old_db = input("Enter OLD Supabase DATABASE_URL: ").strip()
    new_db = input("Enter NEW Supabase DATABASE_URL: ").strip()
    if not old_db or not new_db:
        print("Error: Both connection strings are required.")
        sys.exit(1)
    asyncio.run(migrate(old_db, new_db))

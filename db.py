"""PostgreSQL access through an asyncpg connection pool.

`Database.connect()` creates the schema named in the URL, the pgvector extension and both tables
if they are missing, then opens the pool. Concurrent starts against the same database serialize
the bootstrap on a transaction-scoped advisory lock. `query_raw()` takes `$n` placeholders and
returns every row as a dict. JSON and JSONB values are encoded from and decoded to Python
objects; `vector` values travel in their text form (`"[0.1,0.2,...]"`).

`DATABASE_URL` may use Prisma's connection URL parameters: `schema` heads the search path (followed
by `public`, where an existing pgvector extension usually lives),
`connection_limit` the pool size, `connect_timeout` the connect timeout, `pgbouncer=true` and
`statement_cache_size` the statement cache size. `pool_timeout`, `socket_timeout`, `sslaccept`
and `sslidentity` have no asyncpg counterpart and are dropped; every other parameter is passed
to asyncpg unchanged.
"""

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import asyncpg

from config import settings

# Arbitrary 64-bit key shared by every instance of this service.
BOOTSTRAP_LOCK_KEY = 0x6C6974656C6C6D76
PRISMA_DROPPED_PARAMETERS = frozenset({"pool_timeout", "socket_timeout", "sslaccept", "sslidentity"})
PRISMA_TRANSLATED_PARAMETERS = frozenset(
    {"schema", "connection_limit", "connect_timeout", "pgbouncer", "statement_cache_size"}
)


@dataclass
class ConnectionConfig:
    url: str
    schema: Optional[str] = None
    connect_options: Dict[str, Any] = field(default_factory=dict)
    pool_options: Dict[str, Any] = field(default_factory=dict)


def parse_database_url(url: str) -> ConnectionConfig:
    """Split Prisma-style parameters off the URL and map them to asyncpg options."""
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    prisma = {key: value for key, value in query if key in PRISMA_TRANSLATED_PARAMETERS}
    remaining = [
        (key, value)
        for key, value in query
        if key not in PRISMA_TRANSLATED_PARAMETERS and key not in PRISMA_DROPPED_PARAMETERS
    ]
    config = ConnectionConfig(url=urlunsplit(parts._replace(query=urlencode(remaining))))
    config.schema = prisma.get("schema") or None
    if config.schema:
        config.connect_options["server_settings"] = {
            "search_path": f"{quote_identifier(config.schema)}, public"
        }
    if int(prisma.get("connect_timeout") or 0) > 0:
        config.connect_options["timeout"] = float(prisma["connect_timeout"])
    if prisma.get("pgbouncer", "").lower() == "true":
        config.connect_options["statement_cache_size"] = 0
    elif "statement_cache_size" in prisma:
        config.connect_options["statement_cache_size"] = int(prisma["statement_cache_size"])
    if "connection_limit" in prisma:
        limit = int(prisma["connection_limit"])
        config.pool_options = {"min_size": min(limit, 10), "max_size": limit}
    return config


def quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def schema_statements() -> List[str]:
    """DDL for the tables the API uses, named after the configured fields."""
    fields = settings.db_fields
    tables = settings.table_names
    dimensions = int(settings.embedding.dimensions)
    return [
        "CREATE EXTENSION IF NOT EXISTS vector",
        f"""
        CREATE TABLE IF NOT EXISTS {tables["vector_stores"]} (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            file_counts JSONB,
            status TEXT NOT NULL DEFAULT 'completed',
            usage_bytes INTEGER DEFAULT 0,
            created_at TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
            expires_after JSONB,
            expires_at TIMESTAMP(3),
            last_active_at TIMESTAMP(3),
            metadata JSONB
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {tables["embeddings"]} (
            {fields.id_field} TEXT PRIMARY KEY,
            {fields.vector_store_id_field} TEXT NOT NULL
                REFERENCES {tables["vector_stores"]} (id) ON DELETE CASCADE ON UPDATE CASCADE,
            {fields.content_field} TEXT NOT NULL,
            {fields.embedding_field} vector({dimensions}) NOT NULL,
            {fields.metadata_field} JSONB,
            {fields.created_at_field} TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
    ]


async def bootstrap(connection: asyncpg.Connection, schema: Optional[str]) -> None:
    async with connection.transaction():
        await connection.execute("SELECT pg_advisory_xact_lock($1)", BOOTSTRAP_LOCK_KEY)
        # CREATE SCHEMA checks the CREATE privilege on the database even when the schema exists.
        if schema and not await connection.fetchval(
            "SELECT 1 FROM pg_namespace WHERE nspname = $1", schema
        ):
            await connection.execute(f"CREATE SCHEMA {quote_identifier(schema)}")
        for statement in schema_statements():
            await connection.execute(statement)


async def _register_codecs(connection: asyncpg.Connection) -> None:
    for json_type in ("json", "jsonb"):
        await connection.set_type_codec(
            json_type, encoder=json.dumps, decoder=json.loads, schema="pg_catalog"
        )
    vector_schema = await connection.fetchval(
        "SELECT typnamespace::regnamespace::text FROM pg_type WHERE typname = 'vector'"
    )
    await connection.set_type_codec(
        "vector", encoder=str, decoder=str, schema=vector_schema, format="text"
    )


class Database:
    """Connection pool with the `connect` / `disconnect` / `query_raw` interface main.py uses."""

    def __init__(self) -> None:
        self._pool: Optional[asyncpg.Pool] = None

    async def connect(self) -> None:
        config = parse_database_url(settings.database_url)
        connection = await asyncpg.connect(config.url, **config.connect_options)
        try:
            await bootstrap(connection, config.schema)
        finally:
            await connection.close()
        self._pool = await asyncpg.create_pool(
            config.url, init=_register_codecs, **config.connect_options, **config.pool_options
        )

    async def disconnect(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def query_raw(self, query: str, *args: Any) -> List[Dict[str, Any]]:
        if self._pool is None:
            raise RuntimeError("Database is not connected")
        rows = await self._pool.fetch(query, *args)
        return [dict(row) for row in rows]

"""PostgreSQL access through an asyncpg connection pool.

`Database.connect()` creates the pgvector extension and both tables if they are missing, then
opens the pool. `query_raw()` takes `$n` placeholders and returns every row as a dict. JSON and
JSONB values are encoded from and decoded to Python objects; `vector` values travel in their
text form (`"[0.1,0.2,...]"`).
"""

import json
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import asyncpg

from config import settings

# Prisma-style connection URLs carry the schema as a query parameter, which libpq rejects.
SCHEMA_QUERY_PARAMETER = "schema"


def split_database_url(url: str) -> tuple[str, Optional[str]]:
    """Return the URL without a `schema` query parameter, and that schema."""
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    schema = next((value for key, value in query if key == SCHEMA_QUERY_PARAMETER), None)
    remaining = [(key, value) for key, value in query if key != SCHEMA_QUERY_PARAMETER]
    return urlunsplit(parts._replace(query=urlencode(remaining))), schema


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
        url, schema = split_database_url(settings.database_url)
        server_settings = {"search_path": schema} if schema else None
        bootstrap = await asyncpg.connect(url, server_settings=server_settings)
        try:
            for statement in schema_statements():
                await bootstrap.execute(statement)
        finally:
            await bootstrap.close()
        self._pool = await asyncpg.create_pool(
            url, server_settings=server_settings, init=_register_codecs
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

"""Explicit, transactional migrations; the API never creates tables implicitly."""

import hashlib
from importlib.resources import files

import psycopg


def migrate(url: str) -> None:
    script = files("llm_gateway.budgets").joinpath("001_initial.sql").read_text(encoding="utf-8")
    checksum = hashlib.sha256(script.encode()).hexdigest()
    with psycopg.connect(url, connect_timeout=5) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(71857211)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS gateway_schema_migrations "
            "(version integer PRIMARY KEY, checksum text NOT NULL)"
        )
        row = conn.execute(
            "SELECT checksum FROM gateway_schema_migrations WHERE version = 1"
        ).fetchone()
        if row:
            if row[0] != checksum:
                raise RuntimeError(
                    "Applied migration checksum differs; do not edit old migrations."
                )
            return
        conn.execute(script)
        conn.execute(
            "INSERT INTO gateway_schema_migrations(version, checksum) VALUES (1, %s)", (checksum,)
        )

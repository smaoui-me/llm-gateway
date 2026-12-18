"""Explicit, transactional migrations; the API never creates tables implicitly."""

import hashlib
from importlib.resources import files

import psycopg


def migrate(url: str) -> None:
    with psycopg.connect(url, connect_timeout=5) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(71857211)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS gateway_schema_migrations "
            "(version integer PRIMARY KEY, checksum text NOT NULL)"
        )
        for version, name in enumerate(("001_initial.sql", "002_credentials.sql"), start=1):
            script = files("llm_gateway.budgets").joinpath(name).read_text(encoding="utf-8")
            checksum = hashlib.sha256(script.encode()).hexdigest()
            row = conn.execute(
                "SELECT checksum FROM gateway_schema_migrations WHERE version = %s", (version,)
            ).fetchone()
            if row:
                if row[0] != checksum:
                    raise RuntimeError(
                        "Applied migration checksum differs; do not edit old migrations."
                    )
                continue
            conn.execute(script)
            conn.execute(
                "INSERT INTO gateway_schema_migrations(version, checksum) VALUES (%s, %s)",
                (version, checksum),
            )

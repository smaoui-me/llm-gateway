"""Create separate database roles, apply migrations, and grant minimum runtime privileges."""

import os
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from llm_gateway.budgets.migrations import migrate


def bootstrap(directory: Path):
    urls = {
        name: (directory / filename).read_text().strip()
        for name, filename in {
            "admin": "ADMIN_DATABASE_URL",
            "migrator": "MIGRATION_DATABASE_URL",
            "runtime": "GATEWAY_DATABASE_URL",
            "operator": "OPERATOR_DATABASE_URL",
        }.items()
    }
    with psycopg.connect(urls["admin"], connect_timeout=5) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(71857212)")
        conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        conn.execute("REVOKE ALL ON DATABASE gateway FROM PUBLIC")
        for purpose in ("migrator", "runtime", "operator"):
            info = conninfo_to_dict(urls[purpose])
            role = info["user"]
            if role != f"gateway_{purpose}":
                raise ValueError("Unexpected database role in bootstrap configuration.")
            exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,)).fetchone()
            if not exists:
                conn.execute(
                    sql.SQL(
                        "CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB "
                        "NOCREATEROLE NOREPLICATION"
                    ).format(sql.Identifier(role), sql.Literal(info["password"]))
                )
            conn.execute(
                sql.SQL("GRANT CONNECT ON DATABASE gateway TO {}").format(sql.Identifier(role))
            )
            conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(sql.Identifier(role)))
        conn.execute("GRANT CREATE ON SCHEMA public TO gateway_migrator")
    # Existing roles keep their passwords. Mismatched secrets must fail, not rotate implicitly.
    for purpose in ("migrator", "runtime", "operator"):
        with psycopg.connect(urls[purpose], connect_timeout=5):
            pass
    migrate(urls["migrator"])
    with psycopg.connect(urls["migrator"], connect_timeout=5) as conn:
        conn.execute(
            "GRANT SELECT, INSERT, UPDATE ON gateway_budget_accounts, "
            "gateway_budget_reservations TO gateway_runtime"
        )
        conn.execute("GRANT SELECT, INSERT ON gateway_budget_audit TO gateway_runtime")
        conn.execute("GRANT USAGE ON SEQUENCE gateway_budget_audit_id_seq TO gateway_runtime")
        conn.execute("GRANT SELECT ON gateway_api_keys TO gateway_runtime")
        conn.execute("GRANT SELECT, INSERT, UPDATE ON gateway_api_keys TO gateway_operator")
        conn.execute("GRANT SELECT, INSERT ON gateway_key_audit TO gateway_operator")
        conn.execute("GRANT USAGE ON SEQUENCE gateway_key_audit_id_seq TO gateway_operator")
    print("Database roles, schema, and runtime grants verified.")


def main():
    try:
        bootstrap(Path(os.environ["GATEWAY_SECRETS_DIR"]))
    except (psycopg.Error, OSError, ValueError, RuntimeError, KeyError) as exc:
        raise SystemExit(
            f"Bootstrap failed ({type(exc).__name__}); verify secrets and database state."
        ) from None


if __name__ == "__main__":
    main()

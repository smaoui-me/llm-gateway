"""Create a binary PostgreSQL backup; optionally restore it into a disposable verification DB."""

import argparse
import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

TABLES = (
    "gateway_schema_migrations",
    "gateway_api_keys",
    "gateway_key_audit",
    "gateway_budget_accounts",
    "gateway_budget_reservations",
    "gateway_budget_audit",
)


def backup(args):
    compose = [
        "docker",
        "compose",
        "--env-file",
        str(args.env_file),
        "-f",
        "compose.staging.yaml",
        "exec",
        "-T",
        "postgres",
    ]

    def run(*command, **kwargs):
        return subprocess.run(compose + list(command), check=True, stderr=subprocess.PIPE, **kwargs)

    args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = args.output / f"gateway-{stamp}-{uuid4().hex[:8]}.dump"
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as output:
        run(
            "pg_dump",
            "-U",
            "gateway_admin",
            "-d",
            "gateway",
            "--format=custom",
            "--no-owner",
            "--no-acl",
            stdout=output,
        )
    print(f"Backup saved: {target}")
    if not args.verify_restore:
        return
    # Only this uniquely named database is created/dropped. Never restore over gateway.
    temporary = "gateway_restore_" + uuid4().hex
    run("createdb", "-U", "gateway_admin", temporary, stdout=subprocess.PIPE)
    try:
        with target.open("rb") as source:
            run(
                "pg_restore",
                "-U",
                "gateway_admin",
                "-d",
                temporary,
                "--exit-on-error",
                "--no-owner",
                "--no-acl",
                stdin=source,
                stdout=subprocess.PIPE,
            )
        counts = {}
        for table in TABLES:
            result = run(
                "psql",
                "-U",
                "gateway_admin",
                "-d",
                temporary,
                "-At",
                "-v",
                "ON_ERROR_STOP=1",
                "-c",
                f"SELECT count(*) FROM {table}",
                stdout=subprocess.PIPE,
            )
            counts[table] = int(result.stdout.strip())
        print("Restore verified; restored row counts: " + json.dumps(counts, sort_keys=True))
    finally:
        run("dropdb", "-U", "gateway_admin", temporary, stdout=subprocess.PIPE)
    print("Disposable restore database removed. Original database unchanged.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=Path(".secrets/staging/compose.env"))
    parser.add_argument("--output", type=Path, default=Path("backups"))
    parser.add_argument("--verify-restore", action="store_true")
    args = parser.parse_args()
    try:
        backup(args)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"Backup/restore failed ({type(exc).__name__}); inspect local state.\n")


if __name__ == "__main__":
    main()

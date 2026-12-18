"""Prepare local staging secrets without printing credentials or modifying development .env."""

import argparse
import hashlib
import json
import os
import re
import secrets
from pathlib import Path

from dotenv import dotenv_values


def prepare(args):
    if args.domain != "localhost" and not re.fullmatch(
        r"(?=.{1,253}$)(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+"
        r"[a-zA-Z]{2,63}",
        args.domain,
    ):
        raise ValueError(
            "Domain must be localhost or a DNS hostname, without scheme, port, or path."
        )
    if any(not team.strip() or len(team) > 100 for team in args.teams):
        raise ValueError("Team names must contain 1-100 characters.")
    values = dotenv_values(args.from_env)
    for provider in args.providers:
        if not (values.get(provider.upper() + "_API_KEY") or "").strip():
            raise ValueError(f"Configure {provider.upper()}_API_KEY in the source env file first.")
    directory = args.output.resolve()
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    (directory / "exports").mkdir(mode=0o700)

    def write(name, value):
        descriptor = os.open(directory / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as target:
            target.write(value + "\n")
        # Compose file-backed secrets retain host permissions. Container users
        # may read mounted files; the private host directory prevents traversal.
        if name.isupper():
            (directory / name).chmod(0o444)

    for role, filename in {
        "admin": "ADMIN_DATABASE_URL",
        "migrator": "MIGRATION_DATABASE_URL",
        "runtime": "GATEWAY_DATABASE_URL",
        "operator": "OPERATOR_DATABASE_URL",
    }.items():
        password = secrets.token_hex(32)
        write(filename, f"postgresql://gateway_{role}:{password}@postgres:5432/gateway")
        if role == "admin":
            write("POSTGRES_PASSWORD", password)
    for provider in ("groq", "openrouter"):
        name = provider.upper() + "_API_KEY"
        write(name, values.get(name) or "")
    operator_token = "op_" + secrets.token_urlsafe(32)
    write("GATEWAY_OPERATOR_API_KEY_SHA256", hashlib.sha256(operator_token.encode()).hexdigest())
    write("operator-token.json", json.dumps({"api_key": operator_token}))
    write(
        "GATEWAY_TEAMS",
        json.dumps(
            {
                team: {"allowed_providers": args.providers, "budget": {"daily_tokens": 2000}}
                for team in args.teams
            }
        ),
    )
    write(
        "compose.env",
        "\n".join(
            [
                f"STAGING_SECRETS_DIR='{directory.as_posix()}'",
                f"GATEWAY_DOMAIN={args.domain}",
                "GATEWAY_IMAGE=llm-gateway:staging",
                f"STAGING_OPERATOR_UID={getattr(os, 'getuid', lambda: 1000)()}",
                f"STAGING_OPERATOR_GID={getattr(os, 'getgid', lambda: 1000)()}",
                "EDGE_BIND_ADDRESS=127.0.0.1",
                "EDGE_HTTP_PORT=8080",
                "EDGE_HTTPS_PORT=8443",
                f"GROQ_MODEL={values.get('GROQ_MODEL') or 'openai/gpt-oss-20b'}",
                f"OPENROUTER_MODEL={values.get('OPENROUTER_MODEL') or 'openrouter/free'}",
            ]
        ),
    )
    print(
        f"Prepared staging files in {directory}. "
        "No credentials printed; existing files not overwritten."
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path(".secrets/staging"))
    parser.add_argument("--from-env", type=Path, default=Path(".env"))
    parser.add_argument("--domain", default="localhost")
    parser.add_argument("--teams", nargs="+", default=["demo"])
    parser.add_argument(
        "--providers", nargs="+", choices=["groq", "openrouter"], default=["groq", "openrouter"]
    )
    args = parser.parse_args()
    try:
        prepare(args)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Preparation failed ({type(exc).__name__}): {exc}\n")


if __name__ == "__main__":
    main()

"""Operator-only key issuance/revocation. Never expose these operations over the team API."""

import argparse
import asyncio
import json
import os
import secrets
from pathlib import Path
from uuid import UUID, uuid4

from llm_gateway.core.settings import load_settings
from llm_gateway.credentials.store import CredentialStore
from llm_gateway.providers.base import ProviderError


async def operate(args):
    settings = load_settings()
    url_file = os.environ.get("GATEWAY_OPERATOR_DATABASE_URL_FILE")
    if not url_file:
        raise ValueError("Set GATEWAY_OPERATOR_DATABASE_URL_FILE to the operator database secret.")
    store = CredentialStore(Path(url_file).read_text().strip())
    await store.open()
    try:
        if args.command == "list":
            print(json.dumps(await store.list(args.team), default=str, indent=2))
        elif args.command == "revoke":
            changed = await store.revoke(args.id, args.actor, args.reason)
            print("Revoked." if changed else "Already revoked; no additional audit event.")
        else:
            if args.team not in settings.teams:
                raise ValueError("Team must exist in the configured policy before issuing a key.")
            if not 1 <= args.days <= 365:
                raise ValueError("Validity must be 1-365 days.")
            store._identity(args.actor, args.reason)
            if not 1 <= len(args.label.strip()) <= 100:
                raise ValueError("Label must contain 1-100 characters.")
            key_id = uuid4()
            token = "gw_" + secrets.token_urlsafe(32)
            # Never overwrite an existing credential file or print its contents.
            descriptor = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                json.dump({"id": str(key_id), "team": args.team, "api_key": token}, output)
                output.write("\n")
            try:
                row = await store.issue(
                    key_id, args.team, token, args.label, args.days, args.actor, args.reason
                )
            except BaseException:
                print(f"Issuance not confirmed. Inspect key ID {key_id}; credential file retained.")
                raise
            print(
                f"Issued key {key_id}; expires {row['expires_at']}. Secret written to output file."
            )
    finally:
        await store.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    listing = sub.add_parser("list")
    listing.add_argument("--team", required=True)
    issue = sub.add_parser("issue")
    issue.add_argument("--team", required=True)
    issue.add_argument("--label", required=True)
    issue.add_argument("--days", type=int, default=30)
    issue.add_argument("--output", type=Path, required=True)
    revoke = sub.add_parser("revoke")
    revoke.add_argument("--id", type=UUID, required=True)
    for command in (issue, revoke):
        command.add_argument("--actor", required=True)
        command.add_argument("--reason", required=True)
    args = parser.parse_args()
    try:
        asyncio.run(operate(args))
    except ProviderError as exc:
        parser.exit(1, f"{exc.code}: {exc.message}\n")
    except (OSError, ValueError) as exc:
        parser.exit(
            1,
            f"Key operation failed ({type(exc).__name__}); verify configuration and output path.\n",
        )


if __name__ == "__main__":
    main()

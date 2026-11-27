"""Explicit migration and privileged reconciliation commands (not public HTTP)."""

import argparse
import asyncio
import json
import os
from uuid import UUID

import psycopg
from dotenv import load_dotenv

from llm_gateway.budgets.migrations import migrate
from llm_gateway.budgets.store import BudgetStore
from llm_gateway.providers.base import ProviderError


async def operate(args, url):
    store = BudgetStore(url)
    await store.open()
    try:
        if args.command == "pending":
            print(json.dumps(await store.pending(args.team), default=str, indent=2))
        elif args.command == "recover":
            await store.recover(args.id, args.actor, args.evidence)
            print("Marked uncertain; reserved tokens remain held. No refund was issued.")
        else:
            result = await store.settle(
                args.id, args.actual_tokens, actor=args.actor, evidence=args.evidence
            )
            print(json.dumps(result, default=str))
    finally:
        await store.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("migrate")
    pending = sub.add_parser(
        "pending", help="Show the oldest 100 unresolved reservations for a team"
    )
    pending.add_argument("--team", required=True)
    for command in ("recover", "settle"):
        child = sub.add_parser(command)
        child.add_argument("--id", required=True, type=UUID)
        child.add_argument("--actor", required=True)
        child.add_argument("--evidence", required=True)
        if command == "recover":
            child.add_argument("--confirm-worker-stopped", required=True, action="store_true")
        else:
            child.add_argument("--actual-tokens", required=True, type=int)
    args = parser.parse_args()
    load_dotenv()
    url = os.environ.get("GATEWAY_DATABASE_URL", "")
    if not url:
        parser.error("Set GATEWAY_DATABASE_URL to the intended PostgreSQL database.")
    if getattr(args, "actor", None) == "gateway":
        parser.error("Use an operator identity, not the reserved gateway identity.")
    try:
        if args.command == "migrate":
            migrate(url)
            print("Budget schema migration applied/verified.")
        else:
            asyncio.run(operate(args, url))
    except ProviderError as exc:
        parser.exit(1, f"{exc.code}: {exc.message}\n")
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        parser.exit(
            1, f"Command failed ({type(exc).__name__}); check configuration and database access.\n"
        )


if __name__ == "__main__":
    main()

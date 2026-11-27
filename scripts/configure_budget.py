"""Set one existing team's daily token budget without printing or rotating keys."""

import argparse
import json
from pathlib import Path

from dotenv import dotenv_values, set_key

from llm_gateway.core.settings import BudgetPolicy


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--team", default="demo")
    parser.add_argument("--daily-tokens", required=True, type=int)
    args = parser.parse_args()
    if not 1 <= args.daily_tokens <= 1_000_000_000_000:
        parser.error("Daily tokens must be between 1 and 1000000000000.")
    path = Path(__file__).resolve().parents[1] / ".env"
    teams = json.loads(dotenv_values(path).get("GATEWAY_TEAMS") or "{}")
    if args.team not in teams:
        parser.error(
            "Team does not exist. Run scripts/setup_demo_team.py or configure the team first."
        )
    teams[args.team]["budget"] = BudgetPolicy(daily_tokens=args.daily_tokens).model_dump()
    set_key(str(path), "GATEWAY_TEAMS", json.dumps(teams), quote_mode="always")
    print(
        "Updated team budget. Set GATEWAY_DATABASE_URL, apply migrations, then restart the gateway."
    )
    print(
        "Changing today's existing budget limit causes a policy conflict; "
        "use a new team or wait for UTC rollover."
    )


if __name__ == "__main__":
    main()

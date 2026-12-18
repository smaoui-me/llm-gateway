"""Verify private readiness and database privileges through the local Docker operator channel."""

import argparse
import json
import subprocess
from pathlib import Path

PROBE = r"""
import json, sys
import httpx, psycopg
from llm_gateway.core.settings import load_settings

token = json.load(sys.stdin)["api_key"]
with httpx.Client(base_url="http://127.0.0.1:8000") as client:
    for path in ("/readyz", "/metrics/"):
        denied = client.get(path)
        allowed = client.get(path, headers={"Authorization": "Bearer " + token})
        assert denied.status_code == 401, (path, denied.status_code)
        assert allowed.status_code == 200, (path, allowed.status_code)
        print(path + ": unauthenticated=401, operator=200")
    assert client.get("/docs").status_code == 404

with psycopg.connect(load_settings().database_url.get_secret_value()) as conn:
    for table, privilege, expected in (
        ("gateway_api_keys", "SELECT", True),
        ("gateway_api_keys", "INSERT", False),
        ("gateway_api_keys", "UPDATE", False),
        ("gateway_api_keys", "DELETE", False),
        ("gateway_key_audit", "INSERT", False),
        ("gateway_budget_accounts", "UPDATE", True),
        ("gateway_budget_accounts", "DELETE", False),
        ("gateway_budget_audit", "UPDATE", False),
    ):
        actual = conn.execute(
            "SELECT has_table_privilege(current_user, %s, %s)", (table, privilege)
        ).fetchone()[0]
        assert actual == expected, (table, privilege, actual)
    assert not conn.execute(
        "SELECT has_schema_privilege(current_user, 'public', 'CREATE')"
    ).fetchone()[0]
print("Runtime database privilege boundary verified.")
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", default=".secrets/staging/compose.env")
    parser.add_argument(
        "--operator-key-file", type=Path, default=Path(".secrets/staging/operator-token.json")
    )
    args = parser.parse_args()
    try:
        # Send the secret over stdin, never process arguments or console output.
        result = subprocess.run(
            [
                "docker",
                "compose",
                "--env-file",
                args.env_file,
                "-f",
                "compose.staging.yaml",
                "exec",
                "-T",
                "gateway",
                "python",
                "-c",
                PROBE,
            ],
            input=json.dumps(json.loads(args.operator_key_file.read_text())),
            text=True,
            capture_output=True,
            check=True,
        )
        print(result.stdout, end="")
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"Operator check failed ({type(exc).__name__}).\n")


if __name__ == "__main__":
    main()

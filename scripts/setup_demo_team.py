"""Create a local demo team without displaying keys or replacing existing teams."""

import hashlib
import json
import secrets
from pathlib import Path

from dotenv import dotenv_values


def main():
    path = Path(__file__).resolve().parents[1] / ".env"
    values = dotenv_values(path)
    if json.loads(values.get("GATEWAY_TEAMS") or "{}"):
        print("Team configuration already exists; no changes made.")
        return
    key = values.get("GATEWAY_DEMO_API_KEY") or secrets.token_urlsafe(32)
    teams = {
        "demo": {
            "api_key_sha256": hashlib.sha256(key.encode()).hexdigest(),
            "allowed_providers": ["groq", "openrouter"],
            "limits": {
                "requests_per_minute": 60,
                "request_burst": 60,
                "tokens_per_minute": 10000,
                "token_burst": 10000,
            },
        }
    }
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    lines = [
        line
        for line in lines
        if line.partition("=")[0].strip()
        not in {
            "GATEWAY_TEAMS",
            "GATEWAY_DEMO_API_KEY",
        }
    ]
    lines.extend(
        [
            "",
            "# Local demo client key; the server authenticates against its hash below.",
            f"GATEWAY_DEMO_API_KEY={key}",
            "GATEWAY_TEAMS='" + json.dumps(teams) + "'",
        ]
    )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("Configured demo team in .env. Key not displayed. Restart the gateway.")


if __name__ == "__main__":
    main()

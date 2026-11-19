"""Watch live text over HTTP from a running local gateway; Ctrl+C disconnects."""

import argparse
import json

import httpx
from dotenv import dotenv_values


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", choices=["groq", "openrouter"], default="groq")
    parser.add_argument("--prompt", default="Explain streaming responses in three short sentences.")
    args = parser.parse_args()
    key = dotenv_values(".env").get("GATEWAY_DEMO_API_KEY")
    if not key:
        raise SystemExit("Run scripts/setup_demo_team.py first.")
    usage = None
    done = False
    with httpx.stream(
        "POST",
        "http://127.0.0.1:8000/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "provider": args.provider,
            "stream": True,
            "messages": [{"role": "user", "content": args.prompt}],
            "max_completion_tokens": 512,
        },
        timeout=90,
    ) as response:
        if response.status_code != 200:
            response.read()
            raise SystemExit(f"Gateway HTTP {response.status_code}: {response.text}")
        for line in response.iter_lines():
            if not line.startswith("data: "):
                continue
            if line == "data: [DONE]":
                done = True
                break
            event = json.loads(line[6:])
            if "error" in event:
                raise SystemExit(f"\nStream failed: {event['error']['code']}")
            usage = event.get("usage") or usage
            for choice in event["choices"]:
                print(choice["delta"].get("content") or "", end="", flush=True)
    if not done:
        raise SystemExit("\nConnection ended without a completion marker.")
    print(f"\n\nToken usage: {usage if usage is not None else 'unknown'}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nDisconnected.")
    except httpx.RequestError as exc:
        raise SystemExit(f"Gateway connection failed: {type(exc).__name__}") from None

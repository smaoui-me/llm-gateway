"""Check the HTTPS team boundary without calling an LLM unless --send is supplied."""

import argparse
import json
import ssl
from pathlib import Path

import httpx


def check(args):
    credential = json.loads(args.key_file.read_text())
    context = ssl.create_default_context(cafile=str(args.ca_file) if args.ca_file else None)
    with httpx.Client(base_url=args.base_url, verify=context, timeout=100) as client:
        headers = {"Authorization": "Bearer " + credential["api_key"]}

        def expect(label, response, status):
            print(f"{label}: HTTP {response.status_code} (expected {status})")
            if response.status_code != status:
                raise RuntimeError(f"{label} failed; inspect gateway logs using the request ID.")

        for path in ("/healthz", "/readyz", "/metrics/", "/docs", "/openapi.json"):
            expect(f"Public {path}", client.get(path, headers=headers), 404)
        expect("Missing key", client.get("/v1/budget"), 401)
        expect(
            "Invalid key",
            client.get("/v1/budget", headers={"Authorization": "Bearer invalid-test-key"}),
            401,
        )
        expect("Team budget", client.get("/v1/budget", headers=headers), args.expected_status)
        if args.send:
            response = client.post(
                "/v1/chat/completions",
                headers=headers,
                json={
                    "provider": args.provider,
                    "messages": [{"role": "user", "content": "Reply with: staging works"}],
                    "max_completion_tokens": 128,
                    "stream": False,
                },
            )
            print(f"Chat request ID: {response.headers.get('x-request-id', 'unavailable')}")
            expect("Live provider request", response, 200)
        print("Checks passed with certificate verification enabled.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="https://localhost:8443")
    parser.add_argument("--ca-file", type=Path)
    parser.add_argument("--key-file", type=Path, required=True)
    parser.add_argument("--expected-status", type=int, choices=[200, 401], default=200)
    parser.add_argument("--send", action="store_true")
    parser.add_argument("--provider", choices=["groq", "openrouter"], default="groq")
    args = parser.parse_args()
    if not args.base_url.startswith("https://"):
        parser.error("Use HTTPS; credentials must not be sent over plaintext HTTP.")
    if args.send and args.expected_status != 200:
        parser.error("--send requires an active credential.")
    try:
        check(args)
    except (OSError, ValueError, RuntimeError, httpx.HTTPError) as exc:
        parser.exit(1, f"Staging check failed ({type(exc).__name__}). No retry attempted.\n")


if __name__ == "__main__":
    main()

"""Inspect your team budget and optionally make one real provider request."""

import argparse
import json
from uuid import UUID

import httpx
from dotenv import dotenv_values


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=["groq", "openrouter"], default="groq")
    parser.add_argument("--send", action="store_true", help="Make one real provider call")
    parser.add_argument("--stream", action="store_true")
    parser.add_argument("--reservation", type=UUID, help="Inspect a previous reservation ID")
    parser.add_argument("--timeout", type=float, default=120, help="Client timeout in seconds")
    parser.add_argument("--prompt", default="Reply with one short sentence about databases.")
    parser.add_argument("--max-completion-tokens", type=int, default=512)
    args = parser.parse_args()
    key = dotenv_values(".env").get("GATEWAY_DEMO_API_KEY")
    if not key:
        parser.error("Configure GATEWAY_DEMO_API_KEY in .env first.")
    with httpx.Client(
        base_url="http://127.0.0.1:8000",
        headers={"Authorization": f"Bearer {key}"},
        timeout=args.timeout,
    ) as client:

        def show(path):
            reply = client.get(path)
            print(f"GET {path}: {reply.status_code}")
            print(json.dumps(reply.json(), indent=2))
            reply.raise_for_status()

        show("/v1/budget")
        if args.reservation:
            show(f"/v1/budget/reservations/{args.reservation}")
        if not args.send:
            return
        body = {
            "messages": [{"role": "user", "content": args.prompt}],
            "provider": args.provider,
            "max_completion_tokens": args.max_completion_tokens,
            "stream": args.stream,
        }
        with client.stream("POST", "/v1/chat/completions", json=body) as reply:
            failed = reply.status_code != 200
            done = False
            print(f"Chat HTTP {reply.status_code}")
            print(f"Request ID: {reply.headers.get('x-request-id', 'unavailable')}")
            rid = reply.headers.get("x-budget-reservation-id")
            print(f"Reservation: {rid or 'none'}", flush=True)
            if not args.stream or reply.status_code != 200:
                reply.read()
                print(json.dumps(reply.json(), indent=2))
            else:
                for line in reply.iter_lines():
                    if line.startswith("data:"):
                        print(line, flush=True)
                        data = line[5:].strip()
                        if data == "[DONE]":
                            done = True
                        elif "error" in json.loads(data):
                            failed = True
                failed = failed or not done
        if rid:
            show(f"/v1/budget/reservations/{rid}")
        show("/v1/budget")
        if failed:
            raise SystemExit(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nDisconnected. Inspect the printed reservation ID; unknown usage remains held.")
    except httpx.ConnectError:
        raise SystemExit(
            "Cannot connect to the gateway at http://127.0.0.1:8000. "
            "Start Uvicorn and check its startup errors; no provider response was received."
        ) from None
    except httpx.HTTPError as exc:
        raise SystemExit(f"Gateway request failed ({type(exc).__name__}).") from None

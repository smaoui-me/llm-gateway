"""Opt-in authenticated live test; consumes one request at the selected provider."""

import argparse
import asyncio

import httpx
from dotenv import dotenv_values

from llm_gateway.main import create_app


async def main(provider="groq"):
    app = create_app()
    key = dotenv_values(".env").get("GATEWAY_DEMO_API_KEY")
    if not key:
        raise SystemExit("Run scripts/setup_demo_team.py first.")
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://gateway",
            headers={"Authorization": f"Bearer {key}"},
        ) as client:
            response = await client.post(
                "/v1/chat/completions",
                json={
                    "provider": provider,
                    "messages": [{"role": "user", "content": "Reply with only: API works"}],
                    "max_completion_tokens": 256,
                },
            )
    print(f"Gateway HTTP status: {response.status_code}")
    if response.status_code != 200:
        print(response.json())  # Gateway errors are sanitized.
        raise SystemExit(1)
    data = response.json()
    content = data["choices"][0]["message"]["content"]
    print(f"Model: {data['model']}")
    print(f"Usage: {data['usage']}")
    print(f"Non-empty reply: {bool(content and content.strip())}")
    print(f"Finish reason: {data['choices'][0]['finish_reason']}")
    if not content or not content.strip():
        raise SystemExit("Provider returned no visible answer within the token limit.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", choices=["groq", "openrouter"], default="groq")
    asyncio.run(main(parser.parse_args().provider))

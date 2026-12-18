import asyncio
import hashlib
import secrets
from uuid import uuid4

import httpx
import psycopg
import pytest

from llm_gateway.core.settings import Settings
from llm_gateway.credentials.store import CredentialStore
from llm_gateway.main import create_app

pytestmark = pytest.mark.postgres


@pytest.fixture
def credential_teams(database_url):
    teams = ["key-test-" + uuid4().hex for _ in range(2)]
    yield teams
    with psycopg.connect(database_url) as conn:
        conn.execute(
            "DELETE FROM gateway_key_audit WHERE key_id IN "
            "(SELECT id FROM gateway_api_keys WHERE team=ANY(%s))",
            (teams,),
        )
        conn.execute("DELETE FROM gateway_api_keys WHERE team=ANY(%s)", (teams,))
        conn.execute(
            "DELETE FROM gateway_budget_audit WHERE reservation_id IN "
            "(SELECT id FROM gateway_budget_reservations WHERE team=ANY(%s))",
            (teams,),
        )
        conn.execute("DELETE FROM gateway_budget_reservations WHERE team=ANY(%s)", (teams,))
        conn.execute("DELETE FROM gateway_budget_accounts WHERE team=ANY(%s)", (teams,))


def configuration(url, teams):
    return Settings(
        _env_file=None,
        auth_mode="postgres",
        database_url=url,
        groq_api_key="test-provider",
        openrouter_api_key="test-provider-2",
        docs_enabled=False,
        operator_api_key_sha256=hashlib.sha256(b"operator-key").hexdigest(),
        teams={
            team: {"allowed_providers": ["groq"], "budget": {"daily_tokens": 2000}}
            for team in teams
        },
    )


def test_rotation_revocation_expiry_and_team_isolation_across_workers(
    database_url, credential_teams
):
    async def run():
        settings = configuration(database_url, credential_teams)

        def upstream(request):
            pytest.fail("Authentication/permission/budget inspection must not call a provider")

        apps = [create_app(settings, transport=httpx.MockTransport(upstream)) for _ in range(2)]
        async with (
            apps[0].router.lifespan_context(apps[0]),
            apps[1].router.lifespan_context(apps[1]),
        ):
            store = apps[0].state.credential_store
            a, b, replacement = ["gw_" + secrets.token_urlsafe(32) for _ in range(3)]
            ids = [uuid4() for _ in range(3)]
            for key_id, token, team in zip(
                ids,
                [a, b, replacement],
                [credential_teams[0], credential_teams[1], credential_teams[0]],
                strict=True,
            ):
                await store.issue(
                    key_id, team, token, "integration", 30, "test-operator", "test issuance"
                )
            async with (
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=apps[0]), base_url="http://test"
                ) as first,
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=apps[1]), base_url="http://test"
                ) as second,
            ):

                def auth(key):
                    return {"Authorization": f"Bearer {key}"}

                assert (await first.get("/v1/budget", headers=auth(a))).json()[
                    "team"
                ] == credential_teams[0]
                assert (await second.get("/v1/budget", headers=auth(b))).json()[
                    "team"
                ] == credential_teams[1]
                assert (
                    await second.get("/v1/budget", headers=auth(replacement))
                ).status_code == 200
                reservation = await apps[0].state.budget_store.reserve(
                    credential_teams[0], 2000, 50, "groq", "test-model"
                )
                path = f"/v1/budget/reservations/{reservation['id']}"
                assert (await first.get(path, headers=auth(a))).status_code == 200
                assert (await second.get(path, headers=auth(b))).status_code == 404
                denied = await first.post(
                    "/v1/chat/completions",
                    headers=auth(a),
                    json={
                        "provider": "openrouter",
                        "messages": [{"role": "user", "content": "Hi"}],
                    },
                )
                assert denied.status_code == 403
                outcomes = await asyncio.gather(
                    *(store.revoke(ids[0], "test-operator", "rotation") for _ in range(10))
                )
                assert sum(outcomes) == 1
                assert (await second.get("/v1/budget", headers=auth(a))).status_code == 401
                assert (
                    await second.get("/v1/budget", headers=auth(replacement))
                ).status_code == 200
                for path in ("/metrics/", "/readyz"):
                    assert (await first.get(path, headers=auth(replacement))).status_code == 401
                    assert (await first.get(path, headers=auth("operator-key"))).status_code == 200
                assert (
                    await first.get("/v1/budget", headers=auth("operator-key"))
                ).status_code == 401
                for path in ("/docs", "/redoc", "/openapi.json"):
                    assert (await first.get(path)).status_code == 404
                with psycopg.connect(database_url) as conn:
                    conn.execute(
                        "UPDATE gateway_api_keys "
                        "SET created_at=clock_timestamp()-interval '2 days', "
                        "expires_at=clock_timestamp()-interval '1 day' WHERE id=%s",
                        (ids[2],),
                    )
                    assert (
                        conn.execute(
                            "SELECT count(*) FROM gateway_key_audit WHERE key_id=%s", (ids[0],)
                        ).fetchone()[0]
                        == 2
                    )
                    digest = conn.execute(
                        "SELECT digest FROM gateway_api_keys WHERE id=%s", (ids[1],)
                    ).fetchone()[0]
                    assert digest == hashlib.sha256(b.encode()).hexdigest()
                assert (await first.get("/v1/budget", headers=auth(replacement))).status_code == 401
                # Removing a team from policy invalidates its otherwise active keys.
                apps[1].state.settings.teams.pop(credential_teams[1])
                assert (await second.get("/v1/budget", headers=auth(b))).status_code == 401

    asyncio.run(run())


def test_postgres_auth_never_uses_static_auth_when_database_unavailable():
    async def run():
        app = create_app(configuration("postgresql://invalid@127.0.0.1:1/invalid", ["team"]))
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.get(
                    "/v1/budget", headers={"Authorization": "Bearer unknown"}
                )
                assert response.status_code == 503
                assert response.json()["error"]["code"] == "credential_store_unavailable"

    asyncio.run(run())


def test_key_issue_cli_never_overwrites_or_prints_secret(
    database_url, credential_teams, tmp_path, monkeypatch, capsys
):
    from argparse import Namespace

    from llm_gateway.credentials import __main__ as cli

    url = tmp_path / "operator-url"
    url.write_text(database_url)
    monkeypatch.setenv("GATEWAY_OPERATOR_DATABASE_URL_FILE", str(url))
    monkeypatch.setattr(cli, "load_settings", lambda: configuration(database_url, credential_teams))
    output = tmp_path / "credential.json"
    args = Namespace(
        command="issue",
        team=credential_teams[0],
        label="cli-test",
        days=30,
        actor="test-operator",
        reason="manual test",
        output=output,
    )
    asyncio.run(cli.operate(args))
    import json

    credential = json.loads(output.read_text())
    assert credential["api_key"].startswith("gw_")
    assert credential["api_key"] not in capsys.readouterr().out
    before = output.read_bytes()
    with pytest.raises(FileExistsError):
        asyncio.run(cli.operate(args))
    assert output.read_bytes() == before


def test_issue_and_revoke_require_audit_identity(database_url):
    async def run():
        store = CredentialStore(database_url)
        await store.open()
        try:
            with pytest.raises(ValueError):
                await store.issue(uuid4(), "team", "key", "label", 30, "", "reason")
            with pytest.raises(ValueError):
                await store.revoke(uuid4(), "actor", " ")
        finally:
            await store.close()

    asyncio.run(run())

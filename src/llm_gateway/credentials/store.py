import hashlib
from datetime import timedelta
from uuid import UUID

from llm_gateway.providers.base import ProviderError
from llm_gateway.storage.postgres import PostgresStore


class CredentialStore(PostgresStore):
    error_code = "credential_store_unavailable"
    error_message = "Team authentication is temporarily unavailable."

    async def ready(self):
        def check():
            with self._transaction() as conn:
                conn.execute(
                    "SELECT id, digest, expires_at, revoked_at FROM gateway_api_keys LIMIT 0"
                )

        await self._run(check)

    async def authenticate(self, token: str):
        digest = hashlib.sha256(token.encode()).hexdigest()

        def lookup():
            with self._transaction() as conn:
                return conn.execute(
                    "SELECT id, team FROM gateway_api_keys WHERE digest=%s AND revoked_at IS NULL "
                    "AND expires_at > clock_timestamp()",
                    (digest,),
                ).fetchone()

        return await self._run(lookup)

    async def issue(
        self, key_id: UUID, team: str, token: str, label: str, days: int, actor: str, reason: str
    ):
        if not team.strip() or not 1 <= len(label.strip()) <= 100:
            raise ValueError("A team and a label of 1-100 characters are required.")
        if type(days) is not int or not 1 <= days <= 365:
            raise ValueError("Validity must be between 1 and 365 days.")
        self._identity(actor, reason)
        digest = hashlib.sha256(token.encode()).hexdigest()

        def insert():
            with self._transaction() as conn:
                row = conn.execute(
                    "INSERT INTO gateway_api_keys(id, team, label, digest, expires_at) "
                    "VALUES (%s,%s,%s,%s,clock_timestamp()+%s) "
                    "RETURNING id, team, label, created_at, expires_at, revoked_at",
                    (key_id, team, label, digest, timedelta(days=days)),
                ).fetchone()
                conn.execute(
                    "INSERT INTO gateway_key_audit(key_id, action, actor, reason) "
                    "VALUES (%s,'issued',%s,%s)",
                    (key_id, actor, reason),
                )
                return row

        return await self._run(insert)

    @staticmethod
    def _identity(actor, reason):
        if not actor.strip() or not reason.strip():
            raise ValueError("An operator identity and audit reason are required.")

    async def revoke(self, key_id: UUID, actor: str, reason: str):
        self._identity(actor, reason)

        def update():
            with self._transaction() as conn:
                row = conn.execute(
                    "SELECT revoked_at FROM gateway_api_keys WHERE id=%s FOR UPDATE", (key_id,)
                ).fetchone()
                if row is None:
                    raise ProviderError(404, "key_not_found", "Credential does not exist.")
                if row["revoked_at"] is not None:
                    return False
                conn.execute(
                    "UPDATE gateway_api_keys SET revoked_at=clock_timestamp() WHERE id=%s",
                    (key_id,),
                )
                conn.execute(
                    "INSERT INTO gateway_key_audit(key_id, action, actor, reason) "
                    "VALUES (%s,'revoked',%s,%s)",
                    (key_id, actor, reason),
                )
                return True

        return await self._run(update)

    async def list(self, team: str):
        def query():
            with self._transaction() as conn:
                return conn.execute(
                    "SELECT id, team, label, created_at, expires_at, revoked_at "
                    "FROM gateway_api_keys WHERE team=%s ORDER BY created_at DESC LIMIT 100",
                    (team,),
                ).fetchall()

        return await self._run(query)

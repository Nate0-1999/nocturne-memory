"""M3LF / FL-154: versioned Palace policy, using the same selector as other roles."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from spine.ids import mint_ulid
from spine.model_policy import parse_model_policy


def configured_model(model: str, base_url: str) -> str:
    if base_url.rstrip("/") == "https://openrouter.ai/api/v1":
        return (
            model if model.startswith("openrouter:") else "openrouter:" + model.replace(":", "/", 1)
        )
    return "openai:" + model.removeprefix("openai:")


class CuratorPolicy:
    table = "curator_model_policy"

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        default_model: str,
        *,
        base_url: str = "https://openrouter.ai/api/v1",
    ):
        self._sessions = sessions
        self.default = "pinned:" + configured_model(default_model, base_url)

    async def read(self, principal_id: str) -> str:
        async with self._sessions() as session:
            policy = await session.scalar(
                text(
                    f"SELECT policy FROM {self.table} WHERE principal_id = :principal "
                    "ORDER BY changed_at DESC, event_uid DESC LIMIT 1"
                ),
                {"principal": principal_id},
            )
        return policy or self.default

    async def save(self, principal_id: str, policy: str) -> str:
        parse_model_policy(policy)
        async with self._sessions() as session, session.begin():
            await session.execute(
                text(
                    f"INSERT INTO {self.table} (event_uid, principal_id, policy) "
                    "VALUES (:event, :principal, :policy)"
                ),
                {"event": mint_ulid(), "principal": principal_id, "policy": policy},
            )
        return policy


class ExtractorPolicy(CuratorPolicy):
    table = "extractor_model_policy"

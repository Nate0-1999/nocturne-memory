"""M3LF / FL-154: versioned Palace policy, using the same selector as other roles."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from spine.ids import mint_ulid
from spine.model_policy import parse_model_policy


class CuratorPolicy:
    table = "curator_model_policy"
    default_strategy = None

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        default_model: str,
        *,
        base_url: str = "https://openrouter.ai/api/v1",
    ):
        self._sessions = sessions
        if base_url == "https://openrouter.ai/api/v1" and not default_model.startswith(
            "openrouter:"
        ):
            default_model = "openrouter:" + default_model.replace(":", "/", 1)
        self.default = self.default_strategy or f"pinned:{default_model}"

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
    default_strategy = "elbow"

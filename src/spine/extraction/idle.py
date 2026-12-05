"""Pick up abandoned backed-up threads even after their host stops."""

import asyncio
import logging

from sqlalchemy import text

from spine.extraction.contracts import ConversationExtraction

logger = logging.getLogger(__name__)


async def sweep(extractor):
    cutoff = extractor.idle_cutoff()
    if cutoff is None or extractor.provider is None:
        return
    async with extractor.sessions() as session:
        due = (
            await session.execute(
                text("""
            WITH messages AS (
                SELECT DISTINCT ON (principal_id,thread_id) principal_id, thread_id,
                    journal_line::jsonb AS record FROM transcript_record
                WHERE journal_line::jsonb->>'record_type' = 'message'
                ORDER BY principal_id,thread_id,sequence DESC
            )
            SELECT principal_id, thread_id FROM messages m
            WHERE (record->>'captured_at')::timestamptz <= :cutoff
              AND NOT EXISTS (SELECT 1 FROM conversation_extraction j
                WHERE j.principal_id=m.principal_id AND j.host='harness'
                  AND j.thread=m.thread_id::text
                  AND j.scope='thread' AND j.tail=COALESCE(record->>'tail_message_id',
                                      record->'message'->>'message_id')
                  AND j.result IS NOT NULL)
        """),
                {"cutoff": cutoff},
            )
        ).all()
    for principal, thread in due:
        try:
            await extractor.run(
                ConversationExtraction(
                    principal_id=principal, host="harness", thread=str(thread), reason="idle"
                )
            )
        except Exception:
            logger.exception("Idle extraction will retry thread %s", thread)


async def run_idle(extractor):
    while True:
        try:
            await sweep(extractor)
        except Exception:
            logger.exception("Could not read idle conversations")
        await asyncio.sleep(300)

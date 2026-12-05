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
            WITH records AS (
                SELECT principal_id, thread_id, sequence, journal_line::jsonb AS row
                FROM transcript_record
            ), cursors AS (
                SELECT DISTINCT ON (principal_id, thread_id) principal_id, thread_id,
                    CASE WHEN row->>'record_type' = 'message'
                         THEN COALESCE(row->>'tail_message_id', row->'message'->>'message_id')
                         ELSE row->>'tail_message_id' END AS tail
                FROM records
                WHERE row->>'record_type' IN ('message', 'rewind', 'unstarted_run')
                ORDER BY principal_id, thread_id, sequence DESC
            ), messages AS (
                SELECT DISTINCT ON (r.principal_id, r.thread_id) r.principal_id, r.thread_id,
                    c.tail, r.row->>'captured_at' AS captured
                FROM records r JOIN cursors c USING (principal_id, thread_id)
                WHERE r.row->>'record_type' = 'message' AND r.row->'message'->>'message_id' = c.tail
                ORDER BY r.principal_id, r.thread_id, r.sequence DESC
            )
            SELECT principal_id, thread_id FROM messages m
            WHERE captured::timestamptz <= :cutoff
              AND NOT EXISTS (SELECT 1 FROM conversation_extraction j
                WHERE j.principal_id=m.principal_id AND j.host='harness'
                  AND j.thread=m.thread_id::text
                  AND j.scope='thread' AND j.tail=m.tail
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

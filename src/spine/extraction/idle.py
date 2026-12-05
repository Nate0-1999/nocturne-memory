"""Pick up abandoned backed-up threads even after their host stops."""

import asyncio
import logging

from sqlalchemy import text

from spine.extraction.contracts import ConversationExtraction
from spine.ids import conversation_id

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
                    c.tail, r.row->>'captured_at' AS captured,
                    COALESCE(r.row->>'host', 'harness') AS host,
                    COALESCE(r.row->>'session_id', r.thread_id::text) AS session_id
                FROM records r JOIN cursors c USING (principal_id, thread_id)
                WHERE r.row->>'record_type' = 'message' AND r.row->'message'->>'message_id' = c.tail
                ORDER BY r.principal_id, r.thread_id, r.sequence DESC
            ), cuts AS (
                SELECT DISTINCT ON (principal_id, thread_id, row->>'tail_message_id')
                    principal_id, thread_id, row->>'tail_message_id' AS tail,
                    row->>'reason' AS reason
                FROM records WHERE row->>'record_type' = 'host_extraction_boundary'
                ORDER BY principal_id, thread_id, row->>'tail_message_id', sequence
            )
            SELECT principal_id, thread_id, host, session_id, m.tail, COALESCE(c.reason,'idle')
            FROM messages m LEFT JOIN cuts c USING (principal_id, thread_id, tail)
            WHERE captured::timestamptz <= :cutoff
              AND NOT EXISTS (SELECT 1 FROM conversation_extraction j
                WHERE j.principal_id=m.principal_id AND j.host=m.host
                  AND j.thread=m.session_id
                  AND j.scope=CASE c.reason WHEN 'compaction' THEN 'compaction' ELSE 'thread' END
                  AND j.tail=m.tail
                  AND j.result IS NOT NULL)
        """),
                {"cutoff": cutoff},
            )
        ).all()
    for principal, thread, host, session_id, tail, reason in due:
        try:
            if conversation_id(principal, host, session_id) != thread:
                continue
            await extractor.run(
                ConversationExtraction(
                    principal_id=principal, host=host, thread=session_id, reason=reason, tail=tail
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

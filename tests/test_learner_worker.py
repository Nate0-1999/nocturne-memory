"""A-051 work notifications wake one process worker without a clock."""

import ast
import asyncio
from itertools import pairwise
from pathlib import Path
from uuid import UUID

from spine.learner.service import OptimizationTrigger
from spine.learner.worker import LearnerWorker


class _RecordingService:
    def __init__(self) -> None:
        self.calls: asyncio.Queue[OptimizationTrigger | None] = asyncio.Queue()

    async def compact(self, trigger: OptimizationTrigger) -> None:
        await self.calls.put(trigger)

    async def run_pending_jobs(self) -> None:
        pass

    async def retrain_if_due(self) -> None:
        await self.calls.put(None)


async def test_worker_checks_durable_signals_and_keeps_compaction_trigger() -> None:
    """A-051: check persisted work on restart and wake, and honor an explicit compaction."""

    service = _RecordingService()
    worker = LearnerWorker(service)  # type: ignore[arg-type]

    worker.start()
    assert await asyncio.wait_for(service.calls.get(), timeout=1) is None
    worker.notify()
    assert await asyncio.wait_for(service.calls.get(), timeout=1) is None
    trigger = OptimizationTrigger(event_uid="work-event", thread_id=UUID(int=4))
    following = OptimizationTrigger(event_uid="next-cut", thread_id=UUID(int=5))
    worker.notify(trigger)
    worker.notify(trigger)
    worker.notify(following)
    assert await asyncio.wait_for(service.calls.get(), timeout=1.0) == trigger
    assert await asyncio.wait_for(service.calls.get(), timeout=1.0) == following
    await worker.stop()


def test_training_calls_have_only_the_worker_and_manual_router_entrypoints() -> None:
    """SPEC D.2 144 / rules-ledger r4-9: a new caller cannot create a second training trigger."""
    root = Path(__file__).parents[1] / "src/spine"
    callers = set()
    for path in root.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in {"retrain", "retrain_if_due", "compact"}:
                    callers.add(path.relative_to(root).as_posix())
    # Creation is now inside the scorer fit rather than a second service-level retrain.
    assert callers == {"learner/worker.py", "learner/router.py"}


async def test_failed_pending_jobs_back_off_and_keep_the_trigger():
    """A-051 leaves the event loop responsive while durable work is unavailable."""
    service = _RecordingService()
    attempts = []
    loop = asyncio.get_running_loop()

    async def transient():
        attempts.append(loop.time())
        if len(attempts) < 3:
            raise ConnectionError("database offline")

    service.run_pending_jobs = transient
    worker = LearnerWorker(service)
    trigger = OptimizationTrigger(event_uid="retry-cut", thread_id=UUID(int=6))
    worker.notify(trigger)
    worker.start()
    try:
        assert await asyncio.wait_for(service.calls.get(), timeout=4) == trigger
        assert min(b - a for a, b in pairwise(attempts)) >= 0.09
    finally:
        await worker.stop()

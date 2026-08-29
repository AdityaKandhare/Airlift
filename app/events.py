import asyncio
from typing import List, Set, Tuple


class EventBus:
    """Per-run event stream: keeps full history for SSE replay and fans out
    live events to subscribers. emit() is safe to call from worker threads."""

    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.history: List[dict] = []
        self.queues: Set[asyncio.Queue] = set()

    def emit(self, type_: str, **data) -> None:
        event = {"type": type_, **data}
        self.loop.call_soon_threadsafe(self._deliver, event)

    def _deliver(self, event: dict) -> None:
        event["i"] = len(self.history)  # sequence number so clients can dedupe SSE replays
        self.history.append(event)
        for q in list(self.queues):
            q.put_nowait(event)

    def subscribe(self) -> Tuple[List[dict], asyncio.Queue]:
        q: asyncio.Queue = asyncio.Queue()
        self.queues.add(q)
        return list(self.history), q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self.queues.discard(q)

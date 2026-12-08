"""
engine/event_stream.py - Enterprise-Grade Event Bus

REWRITE: Replaced recursive asyncio.gather() with asyncio.Queue-based dispatch.
The old implementation caused deadlocks when agents emitted events inside their
handlers because gather() blocked the caller until ALL callbacks completed,
creating a recursive depth-first call chain.

The new design:
  1. add_event() puts the event on a queue and returns IMMEDIATELY
  2. A dedicated _dispatcher coroutine consumes events one at a time
  3. Callbacks run sequentially per event (no interleaving)
  4. Agents can safely emit new events from within handlers — they just
     go onto the queue and will be processed after the current event finishes
"""
import asyncio
import time
from typing import Callable, Coroutine, Dict, List, TypeVar, Any
from engine.event import Event, EventSource

T = TypeVar("T", bound=Event)


class EventStream:
    """Async event bus for agent-to-agent communication.

    Uses an asyncio.Queue to decouple event emission from dispatch,
    eliminating the recursive deadlock from the old gather()-based design.
    """

    def __init__(self):
        self._subscribers: Dict[str, List[Callable[[Event], Coroutine[Any, Any, None]]]] = {}
        self._history: List[Event] = []
        self._cur_id = 1
        # Global kill-switch for immediate shutdown
        self.cancel_token = asyncio.Event()
        self.last_event_time: float = time.time()
        self.last_event: Event | None = None
        # Queue-based dispatch
        self._queue: asyncio.Queue[tuple[Event, EventSource]] = asyncio.Queue()
        self._dispatcher_task: asyncio.Task | None = None
        self._watchdog_task: asyncio.Task | None = None
        self._last_activity = time.time()
        self._running = False

    def subscribe(self, subscriber_id: str, callback: Callable[[Event], Coroutine[Any, Any, None]]):
        if subscriber_id not in self._subscribers:
            self._subscribers[subscriber_id] = []
        self._subscribers[subscriber_id].append(callback)

    def register(self, agent):
        subscriber_id = agent.__class__.__name__
        self.subscribe(subscriber_id, agent.on_event)

    def register_raw(self, handler):
        self.subscribe("raw_" + str(id(handler)), handler)

    def start(self):
        """Start the background dispatcher. Must be called inside a running event loop."""
        if not self._running:
            self._running = True
            self._last_activity = time.time()
            self._dispatcher_task = asyncio.create_task(self._dispatcher())
            self._watchdog_task = asyncio.create_task(self._watchdog())

    async def stop(self):
        """Drain remaining events and stop the dispatcher gracefully."""
        self._running = False
        if self._watchdog_task:
            self._watchdog_task.cancel()
            self._watchdog_task = None
        if self._dispatcher_task:
            # Put a sentinel to unblock the queue.get()
            await self._queue.put(None)  # type: ignore
            try:
                await asyncio.wait_for(self._dispatcher_task, timeout=30)
            except asyncio.TimeoutError:
                self._dispatcher_task.cancel()
            self._dispatcher_task = None

    async def add_event(self, event: Event, source: EventSource):
        """Queue an event for dispatch. Returns immediately — no blocking."""
        event.id = self._cur_id
        self._cur_id += 1
        event.source = source
        self._history.append(event)
        self.last_event_time = time.time()
        self._last_activity = time.time()
        self.last_event = event

        if self._running:
            await self._queue.put((event, source))
        else:
            # Fallback: if dispatcher not started, dispatch inline (backwards compat)
            await self._dispatch_event(event)

    def heartbeat(self):
        """Reset the watchdog timer to indicate the system is still active."""
        self._last_activity = time.time()

    async def _watchdog(self):
        """Monitor event stream activity and abort on stall."""
        while self._running:
            await asyncio.sleep(60)
            idle_time = time.time() - self._last_activity
            if idle_time >= 600:
                print(f"[ERROR] [EventStream] Watchdog triggered! No activity for {idle_time:.1f}s (>600s threshold). Forcing shutdown.")
                self.cancel_token.set()
                await self.stop()
                break
            elif idle_time >= 300:
                print(f"[WARNING] [EventStream] Watchdog warning: No activity for {idle_time:.1f}s (>300s threshold).")

    async def _dispatcher(self):
        """Background coroutine that consumes events from the queue one at a time."""
        while self._running or not self._queue.empty():
            try:
                item = await asyncio.wait_for(self._queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue

            if item is None:
                # Sentinel — stop signal
                break

            event, _source = item

            if self.cancel_token.is_set():
                continue  # Drain queue but don't dispatch if cancelled

            await self._dispatch_event(event)
            self._queue.task_done()

    async def _dispatch_event(self, event: Event):
        """Dispatch a single event to all subscribers sequentially."""
        all_callbacks = [
            cb
            for callbacks in self._subscribers.values()
            for cb in callbacks
        ]

        for cb in all_callbacks:
            if self.cancel_token.is_set():
                break
            try:
                await cb(event)
            except Exception as exc:
                # Log but don't crash the dispatcher — one bad agent shouldn't kill the pipeline
                agent_name = getattr(cb, '__self__', None).__class__.__name__ if hasattr(cb, '__self__') else 'unknown'
                print(f"[ERROR] [EventStream] dispatch_error | agent={agent_name} | error={exc}")

    def get_history(self) -> List[Event]:
        return self._history


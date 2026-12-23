"""Real-time telemetry EventBus (JSONL + SSE + external CLI watcher) and CycleStore ledger."""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from pathlib import Path
from typing import Any, Optional

from tracedance_flywheel.schema import (
    CycleSnapshot,
    FlywheelEvent,
    FlywheelEventType,
    FlywheelStage,
    TokenUsage,
)


class FlywheelEventBus:
    """Append-only JSONL telemetry stream with in-process SSE pub/sub and CLI file watcher.

    Both Web UI background jobs and standalone CLI runs append `FlywheelEvent` lines to
    `data/flywheel/events.jsonl`. Connected SSE clients receive in-process events immediately
    and externally appended CLI events via the lightweight background file poller.
    """

    def __init__(
        self,
        events_path: Path,
        cycles_path: Optional[Path] = None,
    ) -> None:
        self.events_path = events_path
        self.cycles_path = cycles_path
        self.events_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[tuple[str, dict[str, Any]]]]] = []
        self._seen_event_ids: set[str] = set()
        self._last_events_offset: int = self._current_file_size(self.events_path)
        self._last_cycles_sig: tuple[int, int] = self._current_file_sig(self.cycles_path)

    @staticmethod
    def _current_file_size(path: Optional[Path]) -> int:
        if path is None or not path.is_file():
            return 0
        try:
            return path.stat().st_size
        except OSError:
            return 0

    @staticmethod
    def _current_file_sig(path: Optional[Path]) -> tuple[int, int]:
        if path is None or not path.is_file():
            return (0, 0)
        try:
            st = path.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return (0, 0)

    def emit(
        self,
        *,
        stage: FlywheelStage = "system",
        event_type: FlywheelEventType = "log",
        message: str = "",
        cycle_id: int = 1,
        version: str = "v1_baseline",
        current: Optional[int] = None,
        total: Optional[int] = None,
        usage: Optional[TokenUsage] = None,
        payload: Optional[dict[str, Any]] = None,
        event: Optional[FlywheelEvent] = None,
    ) -> FlywheelEvent:
        """Persist a FlywheelEvent to JSONL and fan out to all live SSE subscribers."""
        ev = event or FlywheelEvent(
            event_id=uuid.uuid4().hex[:12],
            cycle_id=cycle_id,
            version=version,
            stage=stage,
            event_type=event_type,
            message=message,
            current=current,
            total=total,
            usage=usage,
            payload=payload or {},
        )
        line = json.dumps(ev.model_dump(), ensure_ascii=False) + "\n"
        with self._lock:
            self.events_path.parent.mkdir(parents=True, exist_ok=True)
            with self.events_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()
            self._seen_event_ids.add(ev.event_id)
            if len(self._seen_event_ids) > 2000:
                # Bound memory usage while avoiding duplicate replays
                self._seen_event_ids = set(list(self._seen_event_ids)[-1000:])
            self._last_events_offset = self._current_file_size(self.events_path)

        self._broadcast("event", ev.model_dump())
        return ev

    def notify_cycles_updated(self, snapshot: Optional[CycleSnapshot] = None) -> None:
        """Notify all live SSE subscribers that `cycles.jsonl` has a new or updated snapshot."""
        with self._lock:
            self._last_cycles_sig = self._current_file_sig(self.cycles_path)
        data = snapshot.model_dump() if snapshot is not None else {}
        self._broadcast("cycle_recorded", data)

    def read_recent(self, limit: int = 200) -> list[FlywheelEvent]:
        """Read the most recent `limit` FlywheelEvents from `events.jsonl`."""
        if not self.events_path.is_file():
            return []
        events: list[FlywheelEvent] = []
        with self._lock:
            raw_lines = self.events_path.read_text(encoding="utf-8").splitlines()
        for raw in raw_lines[-max(1, limit) :]:
            line = raw.strip()
            if not line:
                continue
            try:
                events.append(FlywheelEvent.model_validate(json.loads(line)))
            except Exception:
                continue
        return events

    def subscribe(self) -> asyncio.Queue[tuple[str, dict[str, Any]]]:
        """Register an async queue for SSE notifications."""
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(maxsize=500)
        with self._lock:
            self._subscribers.append((loop, q))
        return q

    def unsubscribe(self, q: asyncio.Queue[tuple[str, dict[str, Any]]]) -> None:
        """Remove a previously registered SSE subscriber queue."""
        with self._lock:
            self._subscribers = [pair for pair in self._subscribers if pair[1] is not q]

    def _broadcast(self, sse_event_name: str, data: dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subscribers)
        for loop, q in subs:
            if loop.is_closed():
                continue

            def _put(queue: asyncio.Queue[tuple[str, dict[str, Any]]] = q) -> None:
                if queue.full():
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    queue.put_nowait((sse_event_name, data))
                except asyncio.QueueFull:
                    pass

            try:
                loop.call_soon_threadsafe(_put)
            except RuntimeError:
                pass

    def poll_external_changes_once(self) -> int:
        """Scan `events.jsonl` and `cycles.jsonl` for external writes (e.g. from CLI runs).

        Returns the number of external notifications broadcast.
        """
        broadcasts = 0

        # 1. Check events.jsonl for newly appended bytes
        if self.events_path.is_file():
            new_events: list[FlywheelEvent] = []
            with self._lock:
                size = self._current_file_size(self.events_path)
                if size < self._last_events_offset:
                    self._last_events_offset = 0
                if size > self._last_events_offset:
                    with self.events_path.open("rb") as fh:
                        fh.seek(self._last_events_offset)
                        chunk = fh.read()
                        self._last_events_offset = fh.tell()
                    text = chunk.decode("utf-8", errors="replace")
                    for raw in text.splitlines():
                        line = raw.strip()
                        if not line:
                            continue
                        try:
                            ev = FlywheelEvent.model_validate(json.loads(line))
                        except Exception:
                            continue
                        if ev.event_id not in self._seen_event_ids:
                            self._seen_event_ids.add(ev.event_id)
                            new_events.append(ev)
            for ev in new_events:
                self._broadcast("event", ev.model_dump())
                broadcasts += 1

        # 2. Check cycles.jsonl for external cycle appends
        if self.cycles_path is not None and self.cycles_path.is_file():
            latest_cycle_data: Optional[dict[str, Any]] = None
            with self._lock:
                sig = self._current_file_sig(self.cycles_path)
                if sig != self._last_cycles_sig:
                    self._last_cycles_sig = sig
                    lines = [
                        ln.strip()
                        for ln in self.cycles_path.read_text(encoding="utf-8").splitlines()
                        if ln.strip()
                    ]
                    if lines:
                        try:
                            latest_cycle_data = CycleSnapshot.model_validate(
                                json.loads(lines[-1])
                            ).model_dump()
                        except Exception:
                            latest_cycle_data = {}
            if latest_cycle_data is not None:
                self._broadcast("cycle_recorded", latest_cycle_data)
                broadcasts += 1

        return broadcasts

    async def watch_external_updates(self, poll_interval: float = 0.5) -> None:
        """Continuously watch JSONL files so separate CLI runs live-update the Web UI."""
        while True:
            try:
                self.poll_external_changes_once()
            except Exception:
                pass
            await asyncio.sleep(poll_interval)


class CycleStore:
    """Append-only multi-cycle evolution ledger backed by `data/flywheel/cycles.jsonl`."""

    def __init__(self, cycles_path: Path) -> None:
        self.cycles_path = cycles_path
        self.cycles_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def list_cycles(self, *, deduplicate_by_cycle_id: bool = True) -> list[CycleSnapshot]:
        """Load CycleSnapshots ordered by cycle_id.

        When `deduplicate_by_cycle_id=True`, later appended updates for the same `cycle_id`
        supersede earlier partial snapshots (allowing Cycle 1 to be enriched in M3/M4 while
        Cycles 2, 3, ... append new X-axis points cleanly).
        """
        if not self.cycles_path.is_file():
            return []
        with self._lock:
            raw_lines = self.cycles_path.read_text(encoding="utf-8").splitlines()

        snapshots: list[CycleSnapshot] = []
        for raw in raw_lines:
            line = raw.strip()
            if not line:
                continue
            try:
                snapshots.append(CycleSnapshot.model_validate(json.loads(line)))
            except Exception:
                continue

        if not deduplicate_by_cycle_id:
            return snapshots

        by_id: dict[int, CycleSnapshot] = {}
        for snap in snapshots:
            by_id[snap.cycle_id] = snap
        return [by_id[cid] for cid in sorted(by_id.keys())]

    def next_cycle_id(self) -> int:
        """Return the next sequential cycle_id (1 if empty, otherwise max + 1)."""
        cycles = self.list_cycles()
        if not cycles:
            return 1
        return max(c.cycle_id for c in cycles) + 1

    def get_cycle(self, cycle_id: int) -> Optional[CycleSnapshot]:
        """Fetch the latest snapshot for a specific cycle_id."""
        for c in self.list_cycles():
            if c.cycle_id == cycle_id:
                return c
        return None

    def append_cycle(
        self,
        snapshot: CycleSnapshot,
        *,
        event_bus: Optional[FlywheelEventBus] = None,
    ) -> CycleSnapshot:
        """Append a CycleSnapshot to `cycles.jsonl` and optionally broadcast over SSE."""
        line = json.dumps(snapshot.model_dump(), ensure_ascii=False) + "\n"
        with self._lock:
            self.cycles_path.parent.mkdir(parents=True, exist_ok=True)
            with self.cycles_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()

        if event_bus is not None:
            event_bus.notify_cycles_updated(snapshot)
            event_bus.emit(
                stage="system",
                event_type="cycle_recorded",
                cycle_id=snapshot.cycle_id,
                version=snapshot.version,
                message=(
                    f"Recorded Cycle #{snapshot.cycle_id} ({snapshot.version}, "
                    f"mode={snapshot.run_mode}, sessions={snapshot.sessions_collected})"
                ),
                payload={"cycle_id": snapshot.cycle_id, "version": snapshot.version},
            )
        return snapshot

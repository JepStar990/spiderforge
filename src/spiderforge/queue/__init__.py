"""Job queue backends: in-process (default) and Redis/arq (Phase 5)."""

from spiderforge.queue.memory import MemoryQueue

__all__ = ["MemoryQueue"]

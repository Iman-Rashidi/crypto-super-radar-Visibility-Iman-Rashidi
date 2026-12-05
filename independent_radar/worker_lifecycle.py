"""Small, testable lifecycle guard for daemon workers."""
from __future__ import annotations


def start_thread_once(lock, is_started, set_started, thread_factory, target, name):
    """Start one daemon worker under a caller-owned lock; roll back on failure."""
    with lock:
        if is_started():
            return False
        set_started(True)
        try:
            worker = thread_factory(target=target, name=name, daemon=True)
            worker.start()
        except Exception:
            set_started(False)
            raise
        return True

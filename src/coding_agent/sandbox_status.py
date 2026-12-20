"""Report the isolation of live command sandboxes, independently of approvals."""

import asyncio
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal

Status = Literal["pending", "checking", "verified", "blocked"]
_observer: ContextVar[Callable[[object, Status], None] | None] = ContextVar("sandbox_observer", default=None)


@contextmanager
def monitor_sandboxes(emit):
    # All specialist tasks inherit this worker's observer. Updates run on the
    # event loop, outside the threads that probe native isolation.
    sources: dict[object, Status] = {}
    current = "pending"

    def update(owner: object, status: Status):
        nonlocal current
        if owner is None:
            # A shared MicroVM shutdown also retires every child workspace.
            sources.clear()
        elif status == "pending":
            sources.pop(owner, None)
        else:
            sources[owner] = status
        states = sources.values()
        combined = next((value for value in ("blocked", "checking", "verified") if value in states), "pending")
        if combined != current:
            current = combined
            emit({"type": "sandbox_status", "status": current})

    emit({"type": "sandbox_status", "status": current})
    token = _observer.set(update)
    try:
        yield
    finally:
        _observer.reset(token)


def sandbox_status(owner: object, status: Status):
    if observer := _observer.get():
        observer(owner, status)


@contextmanager
def checking_sandbox(owner: object):
    sandbox_status(owner, "checking")
    try:
        yield
    except asyncio.CancelledError:
        sandbox_status(owner, "pending")
        raise
    except Exception:
        sandbox_status(owner, "blocked")
        raise
    else:
        sandbox_status(owner, "verified")

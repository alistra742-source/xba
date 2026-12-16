"""Shared state for the running browser: one asyncio loop for the test runner and the web panel."""
import asyncio
import contextlib
import os
import threading

_LOCK = threading.Lock()
_STATE = {"loop": None, "page": None, "task": None, "stop": None}


def loop():
    """The event loop the browser lives on (the web panel binds to this same loop)."""
    s = _STATE
    if s["loop"] is None:
        with _LOCK:
            if s["loop"] is None:
                s["loop"] = asyncio.get_running_loop()
    return s["loop"]


def set_page(page):
    _STATE["page"] = page


def set_task(task):
    _STATE["task"] = task


def set_stop(stop):
    _STATE["stop"] = stop


def status():
    loop_ = _STATE["loop"]
    task = _STATE["task"]
    page = _STATE["page"]
    running = bool(loop_ is not None and not loop_.is_closed())
    return {
        "running": running and task is not None and not task.done(),
        "page": (getattr(page, "url", None) or "") if page is not None else None,
        "has_page": page is not None,
    }


def start_test(loop_=None):
    """Start the configured test run on the browser loop. Returns (started, message)."""
    from shortcuts import step1

    loop_ = loop_ or loop()
    with _LOCK:
        if _STATE["task"] is not None and not _STATE["task"].done():
            return False, "already running"
        stop = asyncio.Event()
        _STATE["stop"] = stop
        coro = step1.run_test(stop=stop)
        if asyncio.iscoroutine(coro):
            _STATE["task"] = asyncio.run_coroutine_threadsafe(coro, loop_)
        else:  # test stub returning a task/future
            _STATE["task"] = coro
        return True, "started"


def stop_test():
    task = _STATE["task"]
    stop = _STATE["stop"]
    if task is None or task.done():
        return False, "not running"
    stop.set()
    task.cancel()
    return True, "stop requested"


def page():
    return _STATE["page"]


@contextlib.contextmanager
def quiet_cancel():
    with contextlib.suppress(BaseException):
        yield

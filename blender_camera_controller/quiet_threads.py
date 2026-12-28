###############################################################################
# Camera Controller - Quiet background threads
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
"""Hold the streaming threads still while Blender runs an operator under ``temp_override``.

Blender builds with Python 3.11 (4.2 to 5.0) release the GIL inside ``bpy.ops`` and then read
the ``temp_override`` members through the Python API. They take the GIL back only when no
thread has it, so if another Python thread is running at that moment both use Python at once
and Blender closes with an access violation. Newer Blender versions are not affected.

The UDP receiver has no thread at all, and the update check runs in its own process. Streaming
needs threads: each one is a ``worker()`` that calls ``checkpoint()`` often, and ``quiet()``
waits until all of them are held there. Only that lock keeps a thread still: a thread in a long
``sleep()``, ``select()`` or pipe read wakes by itself and takes the GIL in the middle of an
operator, so a worker waits only in ``sleep()`` and ``serve()`` of this module, which ``quiet()``
interrupts. Fewer wake-ups also mean less risk, so nothing here polls quickly. No ``bpy`` here.
"""

from __future__ import annotations

from contextlib import contextmanager
import select
import socket
import sys
import threading
import time

NEEDED = sys.version_info < (3, 12)
PATIENCE_S = 0.25  # how long an operator waits for a worker that does not park
MAX_HOLD_S = 5.0  # a parked thread goes on after this, so that nothing can wait forever

_state = threading.Lock()  # guards what follows
_sleepers = threading.Condition()
_gate = threading.Lock()  # held while the threads must stay parked
_workers: dict = {}  # thread id -> patience
_parked: set = set()
_wakers: list = []
_requested = False
_owner = None  # the thread inside quiet()
_depth = 0


@contextmanager
def worker(wake=None, patience=PATIENCE_S):
    """Register the calling thread; ``wake`` gets it out of a wait so it can park."""
    me = threading.get_ident()
    with _state:
        nested = me in _workers
        if not nested:
            _workers[me] = patience
        if wake is not None:
            _wakers.append(wake)
    try:
        checkpoint()
        yield
    finally:
        with _state:
            if not nested:
                del _workers[me]
            if wake is not None:
                _wakers.remove(wake)


def requested() -> bool:
    return _requested


def checkpoint() -> None:
    """Call often, holding no lock: the thread stays here while an operator runs."""
    if not _requested:
        return
    me = threading.get_ident()
    if me == _owner:
        return
    with _state:
        _parked.add(me)
    while True:
        released = _gate.acquire(timeout=MAX_HOLD_S)
        if released:
            _gate.release()
        with _state:
            if not released or not _requested:
                _parked.discard(me)
                return


def sleep(seconds: float) -> None:
    """``time.sleep`` for a worker."""
    if not NEEDED:
        time.sleep(seconds)
        return
    end = time.monotonic() + seconds
    while True:
        checkpoint()
        with _sleepers:
            left = end - time.monotonic()
            if left <= 0:
                return
            if not _requested or threading.get_ident() == _owner:
                _sleepers.wait(left)


def serve(server) -> None:
    """``serve_forever`` of a Werkzeug server, as a worker that wakes only for a connection."""
    if not NEEDED:
        server.serve_forever()
        return
    wake_in, wake_out = socket.socketpair()
    stopping, stopped = threading.Event(), threading.Event()

    def wake():
        try:
            wake_out.send(b"x")
        except OSError:
            pass

    def shutdown():
        stopping.set()
        wake()
        stopped.wait(10.0)

    server.shutdown = shutdown  # the original waits for the loop of serve_forever
    try:
        with worker(wake):
            while not stopping.is_set():
                ready = select.select([server.socket, wake_in], [], [])[0]
                checkpoint()
                if wake_in in ready:
                    wake_in.recv(4096)
                if server.socket in ready and not stopping.is_set():
                    server._handle_request_noblock()
    finally:
        stopped.set()
        wake_in.close()
        wake_out.close()


def guard_wsgi(app):
    """Make every request handler of a web app a worker."""
    def guarded(environ, start_response):
        with worker():
            return app(environ, start_response)
    return guarded


@contextmanager
def quiet():
    """Main thread: the registered threads run no Python inside this block."""
    global _requested, _owner, _depth
    if not NEEDED or (not _workers and not _depth):
        yield
        return
    _depth += 1
    try:
        if _depth == 1:
            _gate.acquire()
            with _state:
                _requested = True
                _owner = threading.get_ident()
                wakers = list(_wakers)
            for wake in wakers:
                wake()
            with _sleepers:
                _sleepers.notify_all()
            started = time.monotonic()
            while True:
                with _state:
                    running = [limit for thread, limit in _workers.items() if thread not in _parked]
                if not running or time.monotonic() - started >= max(running):
                    break
                time.sleep(0.001)
            # Parked threads still have to reach the lock itself, which waits without the GIL.
            time.sleep(0.001)
        yield
    finally:
        _depth -= 1
        if _depth == 0:
            with _state:
                _requested = False
                _owner = None
            _gate.release()

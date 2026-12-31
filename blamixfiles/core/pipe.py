"""A bounded in-memory pipe: one thread writes a download into it, another uploads from it."""
from __future__ import annotations

import threading

from .vfs import Cancelled

LIMIT = 4 * 1024 * 1024


class PipeClosed(Exception):
    """The reading side gave up: stop downloading."""


class Pipe:
    def __init__(self, should_stop=lambda: False, limit: int = LIMIT):
        self.should_stop, self.limit = should_stop, limit
        self.error: BaseException | None = None      # why the writing side failed
        self._buf = bytearray()
        self._done = self._closed = False
        self._cv = threading.Condition()

    def _wait(self) -> None:
        if self.should_stop():
            raise Cancelled()
        self._cv.wait(0.1)

    def write(self, data) -> int:
        with self._cv:
            while len(self._buf) >= self.limit and not self._closed:
                self._wait()
            if self._closed:
                raise PipeClosed()
            self._buf += data
            self._cv.notify_all()
        return len(data)

    def read(self, n: int = -1) -> bytes:
        """Like a file: exactly n bytes unless the data ends first (uploads rely on that)."""
        out = bytearray()
        with self._cv:
            while n < 0 or len(out) < n:
                if self.error is not None:          # never let a failed download look finished
                    raise self.error
                if self._buf:
                    take = len(self._buf) if n < 0 else min(n - len(out), len(self._buf))
                    out += self._buf[:take]
                    del self._buf[:take]
                    self._cv.notify_all()
                elif self._done:
                    break
                else:
                    self._wait()
        return bytes(out)

    def finish(self, error: BaseException | None = None) -> None:
        with self._cv:
            if not self._closed:
                self.error = error
            self._done = True
            self._cv.notify_all()

    def close(self) -> None:
        with self._cv:
            self._closed = True
            self._buf.clear()
            self._cv.notify_all()

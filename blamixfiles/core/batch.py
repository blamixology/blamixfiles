"""Which transfers belong to one "batch": everything from the first one queued until the queue is
empty again. The app uses it to say, once, how a batch went, and how far it is."""
from __future__ import annotations

from dataclasses import dataclass

from . import engine as E

PENDING = (E.QUEUED, E.RUNNING)


@dataclass
class Summary:
    done: int = 0
    failed: int = 0
    first_failed: str = ""            # its name and why
    error: str = ""
    quiet: bool = False               # only unattended work (the folder watch): success goes unsaid

    @property
    def worth_saying(self) -> bool:
        return bool(self.failed or (self.done and not self.quiet))


class Batch:
    def __init__(self):
        self._jobs: dict[int, object] = {}
        self._reported: set[int] = set()     # finished ones an earlier batch already counted

    def saw(self, job) -> None:
        if job.status in PENDING:
            self._reported.discard(job.id)   # (a retry)
        if job.id not in self._reported:
            self._jobs[job.id] = job

    def __bool__(self) -> bool:
        return bool(self._jobs)

    def progress(self) -> tuple[float, bool]:
        """(fraction done by size, anything failed)."""
        files = [j for j in self._jobs.values() if not j.is_dir]
        total = sum(max(j.size, 1) for j in files)
        done = sum(max(j.size, 1) if j.status not in PENDING else min(j.done, j.size) for j in files)
        return (done / total if total else 0.0), any(j.status == E.FAILED for j in files)

    def failures(self) -> list:
        return [j for j in self._jobs.values() if j.status == E.FAILED]

    def finish(self) -> Summary | None:
        """The summary, once nothing is waiting or running; None before that."""
        jobs = list(self._jobs.values())
        if not jobs or any(j.status in PENDING for j in jobs):
            return None
        failed = [j for j in jobs if j.status == E.FAILED]
        out = Summary(done=sum(1 for j in jobs if j.status == E.DONE and not j.is_dir), failed=len(failed),
                      quiet=all(j.quiet for j in jobs))
        if failed:
            out.first_failed, out.error = failed[0].name, failed[0].error
        self._reported.update(self._jobs)
        self._jobs = {}
        return out

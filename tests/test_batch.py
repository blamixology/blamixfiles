"""One summary per batch of transfers."""
from __future__ import annotations

from blamixfiles.core import engine as E
from blamixfiles.core.batch import Batch, Summary


def job(name, size=100, **kw):
    return E.Job("upload", None, f"/x/{name}", f"/y/{name}", size=size, **kw)


def test_summary_only_when_the_queue_is_empty_and_only_once():
    b = Batch()
    one, two = job("one", 300), job("two", 100)
    for j in (one, two):
        b.saw(j)
    one.status = E.DONE
    b.saw(one)
    two.status, two.done = E.RUNNING, 50
    assert b.finish() is None and b.progress() == (350 / 400, False)
    two.status = E.DONE
    assert b.finish() == Summary(done=2) and b.finish() is None and not b
    b.saw(one)                                  # a late event about a counted job starts nothing
    assert not b


def test_failures_retries_and_quiet_work():
    b = Batch()
    bad = job("bad")
    bad.status, bad.error = E.FAILED, "disk full"
    b.saw(bad)
    assert b.progress() == (1.0, True)
    s = b.finish()
    assert (s.failed, s.first_failed, s.error, s.worth_saying) == (1, "bad", "disk full", True)

    bad.status = E.QUEUED                       # retried: counts again
    b.saw(bad)
    bad.status = E.DONE
    assert b.finish().done == 1

    watched = job("saved", quiet=True)
    watched.status = E.DONE
    b.saw(watched)
    assert not b.finish().worth_saying
    for status, worth in ((E.CANCELLED, False), (E.SKIPPED, False)):
        j = job(status)
        j.status = status
        b.saw(j)
        assert b.finish().worth_saying is worth


def test_watch_uploads_are_quiet(tmp_path):
    from blamixfiles.core import watch

    class Engine:
        jobs: list = []

        def __init__(self):
            import threading
            self._cv = threading.Condition()

        def add(self, jobs):
            pass
    (tmp_path / "f").write_text("x")
    assert [j.quiet for j in watch.queue_uploads(Engine(), None, str(tmp_path), "/srv", ["f"])] == [True]

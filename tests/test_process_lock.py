import os
import subprocess
import sys
import threading

import pytest

from process_lock import ProcessLock, AlreadyRunningError


def _dead_pid() -> int:
    """A PID guaranteed to no longer be running (a short-lived subprocess,
    waited on to completion) -- avoids guessing a magic 'probably free' PID."""
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    pid = p.pid
    p.wait()
    return pid


def test_acquire_succeeds_when_no_lock_exists(tmp_path):
    lock = ProcessLock(str(tmp_path / "main.lock"))
    lock.acquire()
    assert os.path.exists(lock._path)
    with open(lock._path) as f:
        assert int(f.read().strip()) == os.getpid()


def test_acquire_raises_when_another_live_process_holds_the_lock(tmp_path):
    lock_path = str(tmp_path / "main.lock")
    with open(lock_path, "w") as f:
        f.write(str(os.getpid()))   # our own pid is guaranteed alive

    lock = ProcessLock(lock_path)
    with pytest.raises(AlreadyRunningError):
        lock.acquire()


def test_acquire_recovers_from_a_stale_lock(tmp_path):
    lock_path = str(tmp_path / "main.lock")
    with open(lock_path, "w") as f:
        f.write(str(_dead_pid()))

    lock = ProcessLock(lock_path)
    lock.acquire()   # must not raise -- stale lock is recovered from
    with open(lock_path) as f:
        assert int(f.read().strip()) == os.getpid()


def test_release_removes_lock_file(tmp_path):
    lock = ProcessLock(str(tmp_path / "main.lock"))
    lock.acquire()
    lock.release()
    assert not os.path.exists(lock._path)


def test_release_before_acquire_is_a_noop(tmp_path):
    lock = ProcessLock(str(tmp_path / "main.lock"))
    lock.release()   # must not raise


def test_release_never_deletes_a_newer_instances_lock(tmp_path):
    """If this process's lock was superseded (e.g. it died and another
    instance's stale-recovery overwrote the file with a different pid),
    release() must not delete that newer lock out from under it."""
    lock_path = str(tmp_path / "main.lock")
    lock = ProcessLock(lock_path)
    lock.acquire()

    # Simulate another process having recovered the lock in the meantime.
    with open(lock_path, "w") as f:
        f.write(str(_dead_pid()))

    lock.release()
    assert os.path.exists(lock_path)   # not deleted


def test_concurrent_acquire_exactly_one_winner(tmp_path):
    """Regression guard for two distinct real races found during audit,
    both reproduced directly (not hypothesized) before their fixes:

    1. The original acquire() read-then-wrote in separate steps (and
       _write_pid used a fixed, shared temp filename), so two callers
       racing on an empty lock path could both pass the staleness check
       before either had written, or collide on the shared temp file and
       crash with an unhandled FileNotFoundError. Fixed with
       O_CREAT|O_EXCL as the sole atomic claim.

    2. That fix alone was still incomplete: O_CREAT|O_EXCL atomically
       creates the lock path, but its PID content was written in a
       separate step afterward -- leaving a window where a concurrent
       caller could hit FileExistsError while the file existed but was
       still empty, read back an unparseable PID via _read_pid()
       returning None, treat that as a stale lock, delete it, and
       successfully recreate it -- letting two callers both legitimately
       finish acquire(). Reproduced directly (results=['acquired',
       'acquired']) despite 50+ prior clean standalone runs, since the
       window is microseconds wide and needs real scheduling variance to
       hit. Fixed by writing the PID to a fully-formed temp file *before*
       it is ever linked into the lock path (os.link()), so the lock path
       is never visible in a partially-written state.

    Runs many trials since a race is inherently probabilistic -- a single
    pass proves nothing, as bug #2 above demonstrated."""
    lock_path = str(tmp_path / "main.lock")

    for _ in range(50):
        if os.path.exists(lock_path):
            os.remove(lock_path)

        results = []
        errors = []
        barrier = threading.Barrier(2)

        def attempt():
            lock = ProcessLock(lock_path)
            barrier.wait()
            try:
                lock.acquire()
                results.append("acquired")
            except AlreadyRunningError:
                results.append("rejected")
            except Exception as exc:   # any other exception is itself a bug
                errors.append(exc)

        threads = [threading.Thread(target=attempt) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == [], f"unexpected exception(s) during concurrent acquire: {errors}"
        assert results.count("acquired") == 1, f"expected exactly 1 winner, got {results}"
        assert results.count("rejected") == 1, f"expected exactly 1 rejection, got {results}"

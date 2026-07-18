from __future__ import annotations
import logging
import os
import tempfile

logger = logging.getLogger(__name__)


class AlreadyRunningError(Exception):
    """Raised when another live instance already holds the lock."""


class ProcessLock:
    """PID-file lock guaranteeing only one trading process runs at a time.

    A stale lock (PID file present but that process no longer alive) is
    detected and recovered from automatically -- this is the intended
    recovery path for an ungraceful exit (SIGKILL, OOM, power loss), not a
    failure mode. `os.kill(pid, 0)` sends no signal; it only probes whether
    the PID is a live process this user can see.
    """

    _MAX_RECOVERY_ATTEMPTS = 5

    def __init__(self, path: str) -> None:
        self._path = path
        self._acquired = False

    def acquire(self) -> None:
        # Write our PID to a uniquely-named temp file FIRST -- fully written,
        # flushed, and closed -- then atomically "claim" the lock path via
        # os.link() (fails with FileExistsError if the target already
        # exists, same atomicity class as O_CREAT|O_EXCL). This guarantees
        # the lock path is never visible to a concurrent reader in a
        # partially-written state.
        #
        # An earlier version created the lock path directly via
        # O_CREAT|O_EXCL and wrote its content afterward as a separate step.
        # That left a real, verified-reproducible race: a concurrent caller
        # could hit FileExistsError while the file existed but was still
        # empty (content not yet written), read back an unparseable PID,
        # treat that as a stale lock, delete it, and successfully recreate
        # it -- letting two concurrent callers both legitimately finish
        # acquire() successfully. Writing content before the path exists at
        # all eliminates that window structurally rather than papering over
        # it with a retry/backoff.
        lock_dir = os.path.dirname(self._path) or "."
        for _ in range(self._MAX_RECOVERY_ATTEMPTS):
            fd, tmp_path = tempfile.mkstemp(dir=lock_dir)
            try:
                with os.fdopen(fd, "w") as f:
                    f.write(str(os.getpid()))
                try:
                    os.link(tmp_path, self._path)
                except FileExistsError:
                    existing_pid = self._read_pid()
                    if existing_pid is not None and self._is_alive(existing_pid):
                        raise AlreadyRunningError(
                            f"Another instance is already running (pid={existing_pid}, "
                            f"lock={self._path}). Refusing to start a second instance."
                        )
                    if existing_pid is not None:
                        logger.warning(
                            "Stale lock found (pid=%d no longer running) — recovering.",
                            existing_pid,
                        )
                    try:
                        os.remove(self._path)
                    except FileNotFoundError:
                        pass   # a concurrent recoverer already removed it -- retry
                    continue
                else:
                    self._acquired = True
                    return
            finally:
                try:
                    os.remove(tmp_path)
                except FileNotFoundError:
                    pass
        raise AlreadyRunningError(
            f"Could not acquire lock {self._path} after "
            f"{self._MAX_RECOVERY_ATTEMPTS} attempts (persistent contention)."
        )

    def release(self) -> None:
        if not self._acquired:
            return
        # Only remove the lock if it still names OUR pid -- never delete a
        # newer instance's lock (e.g. this process was itself killed and
        # replaced, and release() runs late via atexit).
        if self._read_pid() == os.getpid():
            try:
                os.remove(self._path)
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.warning("Failed to remove lock file %s: %s", self._path, exc)
        self._acquired = False

    def _read_pid(self) -> int | None:
        try:
            with open(self._path) as f:
                return int(f.read().strip())
        except (FileNotFoundError, ValueError):
            return None

    @staticmethod
    def _is_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True   # exists, owned by another user -- treat as alive
        return True

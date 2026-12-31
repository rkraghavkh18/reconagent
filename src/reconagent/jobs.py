"""Where reconciliation jobs live on disk.

Each job is a folder holding job.duckdb (the data and the mismatch table) and job.json
(the mapping, the findings and the reviews). Keeping state on disk means a job survives
a restart, and a person can open the files and see exactly what the agent saw.
"""

from __future__ import annotations

import os
import re
import secrets
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import IO

from .models import JobMeta

_JOB_ID = re.compile(r"^[a-z0-9][a-z0-9-]{3,63}$")
WORKSPACE_GITIGNORE = (
    "# Created by ReconAgent. Job folders hold full copies of the data you reconciled,\n"
    "# so nothing in here should be committed.\n*\n"
)


def write_text(path: Path, text: str) -> None:
    """Write a new file and move it into place. A crash never leaves half a file, two writers
    never share one, and a link planted at path is replaced instead of followed."""
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        with tmp.open("x", encoding="utf-8") as fh:
            fh.write(text)
        if path.is_file() and not path.is_symlink():
            tmp.chmod(path.stat().st_mode & 0o777)  # a file made private stays private
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def workspace() -> Path:
    """Root folder for jobs: $RECONAGENT_HOME, or .reconagent in the working directory."""
    root = os.environ.get("RECONAGENT_HOME")
    path = Path(root) if root else Path.cwd() / ".reconagent"
    path.mkdir(parents=True, exist_ok=True)
    ignore = path / ".gitignore"
    lines = ignore.read_text("utf-8").splitlines() if ignore.exists() else []
    if "*" not in (line.strip() for line in lines):
        write_text(ignore, WORKSPACE_GITIGNORE)
    return path


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _lock_file(path: Path) -> IO[bytes]:
    fh = path.open("a+b")
    try:
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)  # retries for about 10 seconds
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    except OSError as exc:
        fh.close()
        raise ValueError("This job is busy in another ReconAgent session. Try again.") from exc
    return fh


def _unlock_file(fh: IO[bytes]) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


class JobLock:
    """Re-entrant lock for one job, held across threads and processes.

    Threads: the MCP server can run tool calls in parallel (two investigators submitting at
    once); without a lock both could load job.json and the second save would drop the
    first finding. Processes: two Claude Code sessions in the same project share the folder.
    """

    def __init__(self, directory: Path) -> None:
        self._dir = directory
        self._rlock = threading.RLock()
        self._depth = 0
        self._fh: IO[bytes] | None = None

    def __enter__(self) -> JobLock:
        self._rlock.acquire()
        if self._depth == 0:
            try:
                self._fh = _lock_file(self._dir / ".lock")
            except BaseException:
                self._rlock.release()
                raise
        self._depth += 1
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._depth -= 1
        if self._depth == 0 and self._fh is not None:
            _unlock_file(self._fh)
            self._fh = None
        self._rlock.release()


_LOCKS: dict[str, JobLock] = {}
_LOCKS_GUARD = threading.Lock()


class Job:
    def __init__(self, job_id: str, root: Path | None = None) -> None:
        # The id arrives from the model, so it is validated before it touches a path.
        if not _JOB_ID.match(job_id):
            raise ValueError(f"Invalid job id {job_id!r}.")
        self.job_id = job_id
        self.dir = (root or workspace()) / job_id

    @classmethod
    def create(cls, name: str, root: Path | None = None) -> Job:
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:30] or "recon"
        job = cls(f"{slug}-{secrets.token_hex(3)}", root)
        job.dir.mkdir(parents=True, exist_ok=False)
        return job

    @property
    def lock(self) -> JobLock:
        key = str(self.dir.resolve())
        with _LOCKS_GUARD:
            if key not in _LOCKS:
                _LOCKS[key] = JobLock(self.dir)
            return _LOCKS[key]

    @property
    def db_path(self) -> Path:
        return self.dir / "job.duckdb"

    @property
    def meta_path(self) -> Path:
        return self.dir / "job.json"

    def load(self) -> JobMeta:
        if not self.meta_path.exists():
            raise FileNotFoundError(f"No job {self.job_id!r}. Start one with start_recon.")
        return JobMeta.model_validate_json(self.meta_path.read_text("utf-8"))

    def save(self, meta: JobMeta) -> None:
        write_text(self.meta_path, meta.model_dump_json(indent=2))

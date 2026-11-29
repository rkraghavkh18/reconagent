"""Where reconciliation jobs live on disk.

Each job is a folder holding job.duckdb (the data and the mismatch table) and job.json
(the mapping, the findings and the reviews). Keeping state on disk means a job survives
a restart, and a person can open the files and see exactly what the agent saw.
"""

from __future__ import annotations

import os
import re
import secrets
import threading
from datetime import UTC, datetime
from pathlib import Path

from .models import JobMeta

_JOB_ID = re.compile(r"^[a-z0-9][a-z0-9-]{3,63}$")

# One lock per job folder. The MCP server may run tool calls in parallel (for example two
# investigator subagents submitting findings at once). Without this, both could load
# job.json, each append a finding, and the second save would silently drop the first.
_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def workspace() -> Path:
    """Root folder for jobs: $RECONAGENT_HOME, or .reconagent in the working directory."""
    root = os.environ.get("RECONAGENT_HOME")
    path = Path(root) if root else Path.cwd() / ".reconagent"
    path.mkdir(parents=True, exist_ok=True)
    return path


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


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
    def lock(self) -> threading.RLock:
        key = str(self.dir.resolve())
        with _LOCKS_GUARD:
            return _LOCKS.setdefault(key, threading.RLock())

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
        # Write to a temp file first so a crash never leaves half a job.json behind.
        tmp = self.meta_path.with_suffix(".tmp")
        tmp.write_text(meta.model_dump_json(indent=2), "utf-8")
        tmp.replace(self.meta_path)

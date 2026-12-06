"""The job worker: one process, one job at a time.

launchd keeps this alive. It polls the jobs table, takes the oldest queued job and holds
a lock while it runs, so pipeline runs, re-scans and setup jobs can never overlap and
never corrupt each other's data.

The 7:00 scheduled call queues `run_now` and waits for it, so a scheduled run and a
manual one take exactly the same path.
"""

from __future__ import annotations

import logging
import os
import signal
import time
from pathlib import Path
from typing import Any

from . import jobs
from .config import load_config, paths
from .jobs import JobResult, JobRun
from .store import Store, open_store

log = logging.getLogger(__name__)

# One worker per database. The lock file holds the pid so a stale one is recognisable.
LOCK_NAME = "worker.lock"


class StoreJobContext:
    """What a running job can do: log, check for cancellation, write artifacts."""

    def __init__(self, store: Store, job_id: str, on_progress=None):
        self.store = store
        self.job_id = job_id
        # Set when a terminal is watching this job, so run_now can draw a progress bar.
        self.on_progress = on_progress

    def log(self, message: str, level: str = "info") -> None:
        log.info("[%s] %s", self.job_id, message)
        self.store.log_job(self.job_id, level, message)

    def cancelled(self) -> bool:
        return self.store.cancel_requested(self.job_id)

    def artifact_dir(self) -> Path:
        directory = paths().jobs / self.job_id
        directory.mkdir(parents=True, exist_ok=True)
        return directory


def _lock_path() -> Path:
    directory = paths().data
    directory.mkdir(parents=True, exist_ok=True)
    return directory / LOCK_NAME


def acquire_lock() -> Path | None:
    """Take the single-worker lock, or return None if another worker holds it."""
    path = _lock_path()
    try:
        handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        try:
            pid = int(path.read_text().strip() or 0)
        except (OSError, ValueError):
            pid = 0
        if pid and _alive(pid):
            return None
        # The previous worker died without cleaning up.
        log.warning("removing a stale worker lock from pid %s", pid or "unknown")
        path.unlink(missing_ok=True)
        try:
            handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return None

    with os.fdopen(handle, "w") as fh:
        fh.write(str(os.getpid()))
    return path


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def release_lock(path: Path | None) -> None:
    if path is not None:
        path.unlink(missing_ok=True)


def run_job(job: JobRun, store: Store, fake: bool = False, on_progress=None) -> JobResult:
    """Run one job to completion. Never raises: a failure becomes a failed result."""
    jobs.ensure_registered()
    context = StoreJobContext(store, job.job_id, on_progress=on_progress)

    if fake:
        context.log("fake worker: completing without doing any work")
        return JobResult(summary="completed by the fake worker")

    spec = jobs.JOBS.get(job.name)
    if spec is None:
        context.log(f"no such job {job.name!r}", "error")
        return JobResult(status="failed", summary=f"unknown job {job.name!r}")

    try:
        params = spec.params_model.model_validate(job.params or {})
    except Exception as exc:  # noqa: BLE001
        context.log(f"bad parameters: {exc}", "error")
        return JobResult(status="failed", summary=f"bad parameters: {exc}")

    context.log(f"starting {spec.title}")
    try:
        result = spec.run(params, context)
    except Exception as exc:  # noqa: BLE001 - a job that raises ends failed, log kept
        log.exception("job %s (%s) raised", job.job_id, job.name)
        context.log(f"{type(exc).__name__}: {exc}", "error")
        return JobResult(status="failed", summary=f"{type(exc).__name__}: {exc}")

    if context.cancelled() and result.status == "succeeded":
        context.log("cancelled")
        return JobResult(status="cancelled", summary="cancelled")

    context.log(f"finished: {result.summary or result.status}")
    return result


def serve(
    poll_seconds: float | None = None,
    fake: bool = False,
    once: bool = False,
    max_jobs: int | None = None,
    on_progress=None,
) -> int:
    """Poll for queued jobs and run them. Returns the number of jobs run.

    `once` drains whatever is queued and returns, which is what the tests and the
    scheduled run use; without it, this loops until interrupted.
    """
    poll = poll_seconds or load_config().admin.job_poll_seconds
    lock = acquire_lock()
    if lock is None:
        log.error("another worker is already running; refusing to start a second")
        return -1

    stopping = False

    def stop(_signum: int, _frame: Any) -> None:
        nonlocal stopping
        log.info("shutting down after the current job")
        stopping = True

    previous = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            previous[sig] = signal.signal(sig, stop)
        except ValueError:
            pass  # not on the main thread (tests)

    done = 0
    try:
        with open_store() as store:
            orphaned = store.fail_orphaned_jobs()
            if orphaned:
                log.warning("marked %d interrupted job(s) as failed", orphaned)

            while not stopping:
                job = store.claim_next_job()
                if job is None:
                    if once:
                        break
                    time.sleep(poll)
                    continue

                result = run_job(job, store, fake=fake, on_progress=on_progress)
                store.finish_job(
                    job.job_id,
                    result.status,
                    summary=result.summary,
                    artifacts=result.artifacts,
                    error=result.summary if result.status == "failed" else None,
                )
                done += 1
                if max_jobs is not None and done >= max_jobs:
                    break
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        release_lock(lock)
    return done


def run_now_and_wait(timeout_s: float = 3600.0, on_progress=None) -> int:
    """Queue `run_now` and run it here. What the 7:00 launchd call invokes.

    Going through the jobs table means a scheduled run and a manual one take the same
    path and can never overlap.
    """
    with open_store() as store:
        job = store.queue_job("run_now", {})
        log.info("queued run_now as %s", job.job_id)

    # If a worker is already running it will pick the job up; wait for it rather than
    # running a second copy.
    lock = acquire_lock()
    if lock is None:
        release_lock(None)
        log.info("a worker is already running; waiting for it to take the job")
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            with open_store(readonly=True) as store:
                current = store.get_job(job.job_id)
            if current and current.status not in ("queued", "running"):
                return 0 if current.status == "succeeded" else 1
            time.sleep(2)
        return 1

    release_lock(lock)
    serve(once=True, max_jobs=1, on_progress=on_progress)
    with open_store(readonly=True) as store:
        current = store.get_job(job.job_id)
    return 0 if current and current.status == "succeeded" else 1

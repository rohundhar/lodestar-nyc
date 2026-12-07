"""The job worker: one process, one job at a time.

launchd keeps this alive. It polls the jobs table, takes the oldest queued job and holds
a lock while it runs, so pipeline runs, re-scans and setup jobs can never overlap and
never corrupt each other's data.

The 7:00 scheduled call queues `run_now` and waits for it, so a scheduled run and a
manual one take exactly the same path.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from . import jobs
from .config import load_config, paths
from .jobs import JobResult, JobRun
from .store import Store, open_store

log = logging.getLogger(__name__)

# One worker per database. The lock file holds the pid so a stale one is recognisable.
LOCK_NAME = "worker.lock"
# Where a job's latest progress is published, inside data/jobs/<job_id>/.
PROGRESS_FILE = "progress.json"


class ProgressFile:
    """Publish a job's progress where a terminal in another process can read it.

    A worker has no terminal of its own, so without this a `rentsearch run` that hands
    its job to an already-running worker could only wait in silence. A small file
    replaced atomically, rather than a jobs column: only a watching terminal reads it,
    and it needs no schema change. It is left behind when the job ends, as a record of
    how far the job got.
    """

    def __init__(self, job_id: str):
        self.path = paths().jobs / job_id / PROGRESS_FILE

    def __call__(self, progress: Any) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            staging = self.path.with_suffix(".tmp")
            staging.write_text(json.dumps(asdict(progress)))
            os.replace(staging, self.path)
        except OSError as exc:  # progress is a courtesy; it must never fail the job
            log.debug("could not publish progress to %s: %s", self.path, exc)


def read_progress(job_id: str) -> Any | None:
    """The latest progress a worker published for `job_id`, if any."""
    from .orchestrator import Progress

    try:
        return Progress(**json.loads((paths().jobs / job_id / PROGRESS_FILE).read_text()))
    except (OSError, ValueError, TypeError):
        return None


class StoreJobContext:
    """What a running job can do: log, check for cancellation, write artifacts."""

    def __init__(self, store: Store, job_id: str, on_progress=None):
        self.store = store
        self.job_id = job_id
        # A terminal in this process draws the progress itself; otherwise it is
        # published for `run_now_and_wait` to relay from another process.
        self.on_progress = on_progress or ProgressFile(job_id)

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


def run_now_and_wait(
    timeout_s: float = 3600.0,
    on_progress: Callable[[Any], None] | None = None,
    on_message: Callable[[str], None] | None = None,
    poll_s: float = 0.5,
) -> int:
    """Queue `run_now` and see it through. What the 7:00 launchd call invokes.

    Going through the jobs table means a scheduled run and a manual one take the same
    path and can never overlap. With no worker running, the job runs here. With one
    running, it runs there and this relays its progress, so the terminal shows the same
    thing either way. `on_message` receives the lines a person watching needs to read.
    """
    say = on_message or log.info
    with open_store() as store:
        job = store.queue_job("run_now", {})
        log.info("queued run_now as %s", job.job_id)

    lock = acquire_lock()
    if lock is None:
        # A worker is already running: it will take the job. Never run a second copy.
        pid = _lock_holder()
        say(
            f"A worker{f' (pid {pid})' if pid else ''} is already running, so it will "
            "run this; showing its progress here. Ctrl-C stops watching, not the run."
        )
        current = _watch(job.job_id, timeout_s, poll_s, on_progress, say)
    else:
        release_lock(lock)
        serve(once=True, max_jobs=1, on_progress=on_progress)
        with open_store(readonly=True) as store:
            current = store.get_job(job.job_id)

    if current is not None and current.status == "failed":
        say(f"The run failed: {current.error or current.summary or 'no reason recorded'}")
    return 0 if current is not None and current.status == "succeeded" else 1


def _lock_holder() -> int | None:
    try:
        return int(_lock_path().read_text().strip()) or None
    except (OSError, ValueError):
        return None


def _watch(
    job_id: str,
    timeout_s: float,
    poll_s: float,
    on_progress: Callable[[Any], None] | None,
    say: Callable[[str], None],
) -> JobRun | None:
    """Follow a job another process is running until it ends. None if it never does."""
    deadline = time.monotonic() + timeout_s
    said_busy = False
    try:
        with open_store(readonly=True) as store:
            while time.monotonic() < deadline:
                current = store.get_job(job_id)
                if current is None:
                    return None
                if current.status not in ("queued", "running"):
                    return current
                if current.status == "queued" and not said_busy:
                    busy = [j for j in store.jobs(limit=20) if j.status == "running"]
                    if busy:
                        say(f"The worker is busy with {busy[0].name!r}; this run starts after it.")
                        said_busy = True
                progress = read_progress(job_id)
                if on_progress is not None and progress is not None:
                    # Re-sent each poll even if unchanged, so the elapsed time keeps moving.
                    on_progress(progress)
                time.sleep(poll_s)
    except KeyboardInterrupt:
        say(f"Stopped watching. The worker is still running job {job_id}.")
        return None
    say(f"Gave up watching after {int(timeout_s // 60)} minutes; job {job_id} may still finish.")
    return None

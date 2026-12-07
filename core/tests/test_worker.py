"""Jobs and the worker: one at a time, errors kept, a restart cleans up after itself."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
from pydantic import BaseModel

from rentsearch import api, config, jobs, worker
from rentsearch.jobs import JobContext, JobResult, JobSpec, NoParams
from rentsearch.store import Store, open_store
from rentsearch.worker import StoreJobContext, run_job, serve


@pytest.fixture(autouse=True)
def _own_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A real root, so the worker lock and artifact directories have somewhere to live."""
    root = tmp_path / "root"
    (root / "data").mkdir(parents=True)
    (root / "config.yaml").write_text((config.repo_root() / "config.yaml").read_text())
    monkeypatch.setenv("RENTSEARCH_ROOT", str(root))
    monkeypatch.setenv("RENTSEARCH_DB", str(root / "data" / "test.db"))
    config.paths.cache_clear()
    config.load_config.cache_clear()
    # Start from a clean registry each test, then restore the real one.
    saved = dict(jobs.JOBS)
    jobs.JOBS.clear()
    yield root
    jobs.JOBS.clear()
    jobs.JOBS.update(saved)
    config.paths.cache_clear()
    config.load_config.cache_clear()


class CountParams(BaseModel):
    times: int = 1


def fake_jobs(calls: list[str]) -> None:
    """A registry of jobs that succeed, fail, hang on cancellation, and write artifacts."""

    def ok(_params: NoParams, ctx: JobContext) -> JobResult:
        calls.append("ok")
        ctx.log("doing the thing")
        return JobResult(summary="all good")

    def boom(_params: NoParams, ctx: JobContext) -> JobResult:
        calls.append("boom")
        ctx.log("about to fail", "warn")
        raise RuntimeError("the thing broke")

    def cancellable(_params: NoParams, ctx: JobContext) -> JobResult:
        calls.append("cancellable")
        for step in range(5):
            if ctx.cancelled():
                ctx.log(f"stopping at step {step}")
                return JobResult(status="cancelled", summary=f"stopped at step {step}")
            ctx.log(f"step {step}")
        return JobResult(summary="finished all steps")

    def with_artifact(_params: NoParams, ctx: JobContext) -> JobResult:
        path = ctx.artifact_dir() / "report.csv"
        path.write_text("a,b\n1,2\n")
        return JobResult(summary="wrote a file", artifacts=[path.name])

    def counts(params: CountParams, ctx: JobContext) -> JobResult:
        calls.append(f"counts:{params.times}")
        return JobResult(summary=f"counted to {params.times}")

    for name, run, model in (
        ("ok", ok, NoParams),
        ("boom", boom, NoParams),
        ("cancellable", cancellable, NoParams),
        ("with_artifact", with_artifact, NoParams),
        ("counts", counts, CountParams),
    ):
        jobs.register(JobSpec(
            name=name, title=name.title(), description=f"the {name} job",
            params_model=model, run=run,
        ))


@pytest.fixture
def calls() -> list[str]:
    found: list[str] = []
    fake_jobs(found)
    return found


@pytest.fixture
def store() -> Store:
    with open_store() as s:
        yield s


# ---------- the queue ----------


def test_a_job_moves_from_queued_to_running_to_succeeded(store: Store, calls: list[str]):
    job = store.queue_job("ok", {})
    assert store.get_job(job.job_id).status == "queued"

    assert serve(once=True) == 1
    finished = store.get_job(job.job_id)
    assert finished.status == "succeeded"
    assert finished.summary == "all good"
    assert finished.started_at and finished.finished_at
    assert calls == ["ok"]


def test_the_log_is_kept(store: Store, calls: list[str]):
    job = store.queue_job("ok", {})
    serve(once=True)
    lines = store.job_log(job.job_id)
    assert [line.message for line in lines][:2] == ["starting Ok", "doing the thing"]
    assert lines[0].seq == 1


def test_a_job_that_raises_ends_failed_with_its_error_and_log(store: Store, calls: list[str]):
    """# SPEC: "a job that raises ends failed, with the error and full log kept"."""
    job = store.queue_job("boom", {})
    serve(once=True)

    finished = store.get_job(job.job_id)
    assert finished.status == "failed"
    assert "the thing broke" in finished.error
    messages = [line.message for line in store.job_log(job.job_id)]
    assert "about to fail" in messages
    assert any("RuntimeError" in m for m in messages)


def test_an_unknown_job_name_fails_cleanly(store: Store, calls: list[str]):
    job = store.queue_job("not_a_job", {})
    serve(once=True)
    assert store.get_job(job.job_id).status == "failed"


def test_bad_parameters_fail_the_job_rather_than_the_worker(store: Store, calls: list[str]):
    job = store.queue_job("counts", {"times": "not a number"})
    assert serve(once=True) == 1
    finished = store.get_job(job.job_id)
    assert finished.status == "failed"
    assert "parameters" in finished.summary


def test_parameters_reach_the_job(store: Store, calls: list[str]):
    store.queue_job("counts", {"times": 7})
    serve(once=True)
    assert calls == ["counts:7"]


# ---------- one at a time, oldest first ----------


def test_two_queued_jobs_run_in_order_one_at_a_time(store: Store, calls: list[str]):
    first = store.queue_job("ok", {})
    second = store.queue_job("counts", {"times": 2})

    assert serve(once=True) == 2
    assert calls == ["ok", "counts:2"]
    assert store.get_job(first.job_id).status == "succeeded"
    assert store.get_job(second.job_id).status == "succeeded"


def test_a_job_queued_during_a_run_waits_its_turn(store: Store):
    """# SPEC: "a manual job queued during run_now" -- it must not run concurrently."""
    observed: list[str] = []

    def slow(_params: NoParams, ctx: JobContext) -> JobResult:
        # Queue another job from inside this one, then prove it has not started.
        with open_store() as inner:
            queued = inner.queue_job("quick", {})
            observed.append(f"queued {inner.get_job(queued.job_id).status}")
        return JobResult(summary="slow finished")

    def quick(_params: NoParams, ctx: JobContext) -> JobResult:
        observed.append("quick ran")
        return JobResult(summary="quick finished")

    jobs.register(JobSpec(name="slow", title="Slow", description="x",
                          params_model=NoParams, run=slow))
    jobs.register(JobSpec(name="quick", title="Quick", description="x",
                          params_model=NoParams, run=quick))

    store.queue_job("slow", {})
    serve(once=True)
    assert observed == ["queued queued", "quick ran"], "strictly one after the other"


def test_only_one_worker_can_run_at_a_time(store: Store, calls: list[str]):
    """The lock is what stops two workers touching the data at once."""
    held = worker.acquire_lock()
    assert held is not None
    try:
        store.queue_job("ok", {})
        assert serve(once=True) == -1, "a second worker must refuse to start"
        assert store.get_job(store.jobs()[0].job_id).status == "queued"
    finally:
        worker.release_lock(held)

    assert serve(once=True) == 1, "and run once the lock is free"


def test_a_stale_lock_from_a_dead_process_is_reclaimed(store: Store, calls: list[str]):
    lock = worker._lock_path()
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("999999")  # a pid that is not running

    store.queue_job("ok", {})
    assert serve(once=True) == 1


# ---------- cancellation ----------


def test_cancelling_a_queued_job_never_runs_it(store: Store, calls: list[str]):
    job = store.queue_job("ok", {})
    store.request_cancel(job.job_id)
    assert store.get_job(job.job_id).status == "cancelled"

    assert serve(once=True) == 0
    assert calls == []


def test_a_running_job_sees_the_cancel_request(store: Store, calls: list[str]):
    """# SPEC: "cancelling sets cancel_requested, which the job checks between steps".

    Claimed first, so the job is already `running` when the cancel arrives -- a cancel
    on a still-queued job is handled by the test above, which stops it ever starting.
    """
    store.queue_job("cancellable", {})
    claimed = store.claim_next_job()
    assert claimed.status == "running"

    store.request_cancel(claimed.job_id)
    result = run_job(claimed, store)

    assert result.status == "cancelled"
    assert "stopped at step 0" in result.summary
    assert calls == ["cancellable"], "it did start, then stopped itself"


def test_a_job_that_finishes_before_the_cancel_lands_is_still_cancelled(
    store: Store, calls: list[str]
):
    """A cancel requested mid-flight must not be reported as a success."""
    store.queue_job("ok", {})
    claimed = store.claim_next_job()
    store.request_cancel(claimed.job_id)

    result = run_job(claimed, store)
    assert result.status == "cancelled"


# ---------- restart ----------


def test_a_restart_marks_an_interrupted_job_failed(store: Store, calls: list[str]):
    """# SPEC: "a worker restart marks any job left running as failed"."""
    job = store.queue_job("ok", {})
    store.claim_next_job()             # now 'running', then the process dies
    assert store.get_job(job.job_id).status == "running"

    serve(once=True)
    finished = store.get_job(job.job_id)
    assert finished.status == "failed"
    assert finished.error == "worker restarted"
    assert calls == [], "the interrupted job is not silently re-run"


# ---------- artifacts ----------


def test_artifacts_are_recorded_and_readable_through_the_api(store: Store, calls: list[str]):
    job = store.queue_job("with_artifact", {})
    serve(once=True)

    finished = store.get_job(job.job_id)
    assert finished.artifacts == ["report.csv"]
    assert api.read_artifact(job.job_id, "report.csv") == b"a,b\n1,2\n"


# ---------- progress, seen from the terminal that asked ----------


def _progress_run_now(fail: bool = False) -> None:
    """A stand-in run_now that reports two steps, pausing so a watcher can see them."""
    from rentsearch.orchestrator import Progress

    def run_now(_params: NoParams, ctx: JobContext) -> JobResult:
        ctx.on_progress(Progress(phase="Researching listings", done=1, total=2))
        time.sleep(0.3)
        if fail:
            raise RuntimeError("the pipeline broke")
        ctx.on_progress(Progress(phase="Researching listings", done=2, total=2))
        time.sleep(0.3)
        return JobResult(summary="ok: 2 scanned")

    jobs.register(JobSpec(name="run_now", title="Run now", description="x",
                          params_model=NoParams, run=run_now))


def _other_worker() -> threading.Thread:
    """What the long-running worker does: claim the queued job and run it, no terminal."""

    def work() -> None:
        with open_store() as store:
            deadline = time.monotonic() + 5
            while (job := store.claim_next_job()) is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert job is not None
            result = run_job(job, store)
            store.finish_job(job.job_id, result.status, summary=result.summary,
                             error=result.summary if result.status == "failed" else None)

    thread = threading.Thread(target=work)
    thread.start()
    return thread


def test_a_job_the_worker_runs_publishes_its_progress(store: Store):
    _progress_run_now()
    job = store.queue_job("run_now", {})
    serve(once=True)

    latest = worker.read_progress(job.job_id)
    assert latest is not None
    assert (latest.phase, latest.done, latest.total) == ("Researching listings", 2, 2)


def test_run_now_relays_progress_from_a_worker_already_running(store: Store):
    """The real complaint: `rentsearch run` handed its job to a worker and went silent."""
    _progress_run_now()
    seen: list[tuple[str, int]] = []
    messages: list[str] = []

    held = worker.acquire_lock()  # the other worker's lock
    try:
        thread = _other_worker()
        code = worker.run_now_and_wait(
            on_progress=lambda p: seen.append((p.phase, p.done)),
            on_message=messages.append,
            poll_s=0.05,
        )
        thread.join()
    finally:
        worker.release_lock(held)

    assert code == 0
    assert "already running" in messages[0]
    assert ("Researching listings", 1) in seen and ("Researching listings", 2) in seen


def test_run_now_says_why_the_workers_run_failed(store: Store):
    _progress_run_now(fail=True)
    messages: list[str] = []

    held = worker.acquire_lock()
    try:
        thread = _other_worker()
        code = worker.run_now_and_wait(on_message=messages.append, poll_s=0.05)
        thread.join()
    finally:
        worker.release_lock(held)

    assert code == 1
    assert any("The run failed: RuntimeError: the pipeline broke" in m for m in messages)


# ---------- the fake worker, for UI work ----------


def test_the_fake_worker_completes_without_doing_the_work(store: Store, calls: list[str]):
    """# SPEC: "rentsearch worker --fake completes queued jobs instantly"."""
    job = store.queue_job("boom", {})       # would raise for real
    assert serve(once=True, fake=True) == 1

    assert store.get_job(job.job_id).status == "succeeded"
    assert calls == [], "no job body ran"


# ---------- the real registry ----------


def test_every_registered_job_has_a_usable_form(store: Store):
    jobs.JOBS.clear()
    jobs.ensure_registered()
    for spec in api.job_specs():
        assert spec.title and spec.description
        schema = spec.params_schema
        assert isinstance(schema, dict) and schema.get("type") == "object"


def test_the_destructive_jobs_are_marked(store: Store):
    jobs.JOBS.clear()
    jobs.ensure_registered()
    destructive = {s.name for s in api.job_specs() if s.destructive}
    assert "clear_cache" in destructive, "it deletes cached results"


def test_validate_static_reports_the_missing_datasets(store: Store):
    jobs.JOBS.clear()
    jobs.ensure_registered()
    job = store.queue_job("validate_static", {})
    serve(once=True)

    finished = store.get_job(job.job_id)
    assert finished.status == "failed", "nothing is built yet in this root"
    assert "6" in finished.summary
    assert any("missing" in line.message for line in store.job_log(job.job_id))


def test_a_placeholder_job_says_so_rather_than_pretending(store: Store):
    """The datasets still to come are registered as placeholders that say so.

    Which jobs those are changes as phase 2 progresses, so the placeholder is found
    rather than named -- naming one would turn into a real downloader the moment it was
    implemented, exactly as happened twice before.
    """
    jobs.JOBS.clear()
    jobs.ensure_registered()

    placeholders = [
        spec.name for spec in jobs.JOBS.values() if "NOT BUILT YET" in spec.description
    ]
    if not placeholders:
        pytest.skip("every dataset builder is implemented")

    job = store.queue_job(placeholders[0], {})
    serve(once=True)

    finished = store.get_job(job.job_id)
    assert finished.status == "failed"
    assert "phase 2" in finished.summary


def test_no_offline_test_can_trigger_a_real_download():
    """A structural guard, after two regressions of exactly this kind.

    Implementing a dataset builder turns its job from a harmless placeholder into
    something that downloads tens of megabytes. Any test that queues one by name starts
    doing that silently inside `make check`. So: no test may name a dataset job.
    """
    from pathlib import Path

    from rentsearch import config

    jobs.JOBS.clear()
    jobs.ensure_registered()
    downloaders = {
        name for name in jobs.JOBS
        if name.startswith(("setup_", "capture_"))
    }
    assert downloaders, "the dataset jobs exist"

    offenders = []
    for path in sorted((config.repo_root() / "core" / "tests").glob("test_*.py")):
        text = path.read_text()
        for name in downloaders:
            for pattern in (f'queue_job("{name}"', f'start_job("{name}"'):
                if pattern in text:
                    offenders.append(f"{path.name}: {pattern})")

    assert not offenders, (
        "these tests queue a real dataset download, which makes the offline suite hit "
        "the internet:\n  " + "\n  ".join(offenders)
        + "\n\nFind the placeholder dynamically instead (see the test above)."
    )


def test_the_export_job_writes_a_downloadable_artifact(store: Store):
    jobs.JOBS.clear()
    jobs.ensure_registered()
    job = store.queue_job("export", {"name": "listings"})
    serve(once=True)

    finished = store.get_job(job.job_id)
    assert finished.status == "succeeded"
    assert finished.artifacts == ["listings.csv"]
    assert api.read_artifact(job.job_id, "listings.csv").startswith(b"listing_id,")
